"""Run a joint Immich ML check on an isolated local Docker network only."""
import argparse
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CLIP = ROOT.parent/'immich-clip-local'
FACE = ROOT.parent/'immich-face-local'
SERVER = ROOT.parents[1]/'m2s-mcp-server'
sys.path[:0] = [str(CLIP), str(FACE), str(SERVER)]

from clip_runtime import digest
from face_checks import check_faces
from smoke import multipart
import local_hybrid_judge as local
from local_hybrid_judge import docker, read, require, strict_json, write

ROLES = ('clip', 'face', 'retain')
ACCESS = re.compile(r'"([A-Z]+) ([^ ]+) HTTP/[0-9.]+"\s+(\d{3})\b')


def checked(path, expected):
    require(digest(path) == expected, 'Changed input: ' + str(path))
    return read(path)


def accepted(ws, role):
    """Bind the two image IDs, requests and original responses to accepted model runs."""
    result = read(ws/f'verification/{role}_team_result.json')
    require(result.get('status') == 'LOCAL_PASS' and result.get('real_agent_run') is True,
            'Expected a completed model run for ' + role)
    name = 'clip_team_validation' if role == 'clip' else 'face_validation'
    validation = checked(ws/f'verification/{name}.json', result['validation_sha256'])
    if role == 'clip':
        require(result['implementation_mode'] == 'generate' and validation['state'] == 'ACCEPTED',
                'Expected the generated CLIP entry')
        token = validation['binding']['token']
        require(re.fullmatch('[0-9a-f]{32}', token), 'Invalid CLIP run')
        folder = ws/'verification/clip-runs'/token
        verdict = checked(folder/'summary.json', validation['summary_sha256'])
        hashes = checked(folder/'inputs.json', verdict['evidence']['inputs.json'])
        inputs = {k: hashes[str((ws/k).resolve())] for k in (local.CONFIG, local.CASES)}
        build = ws/'storage/image_build.json'
        inputs[local.SCOPE] = checked(build, hashes[str(build.resolve())])['inputs']['scope']
        raw = 'responses.json'
        example = CLIP
    else:
        require(validation['status'] == 'ACCEPTED' and validation['face']['status'] == 'PASS',
                'Expected an accepted face entry')
        verdict = checked(ws/local.VERDICT, validation['verdict_sha256'][local.VERDICT])
        token = verdict['hybrid_contract']['run_token']
        require(re.fullmatch('[0-9a-f]{32}', token), 'Invalid face run')
        folder = ws/'verification/local-hybrid'/token
        inputs = verdict['inputs']
        raw = 'responses/raw.json'
        example = FACE
    require(verdict['status'] == 'PASS', 'Local comparison failed')
    evidence = verdict['evidence']
    image = checked(folder/'image.inspect.json', evidence['image.inspect.json'])[0]['Id']
    cfg = checked(ws/local.CONFIG, inputs[local.CONFIG])
    require(image == cfg['image_id'] and re.fullmatch('sha256:[0-9a-f]{64}', image), 'Image ID mismatch')
    require(checked(ws/local.SCOPE, inputs[local.SCOPE]) == read(example/'migration_scope.json'),
            'Scope changed')
    cases = checked(ws/local.CASES, inputs[local.CASES])
    require(inputs[local.CASES] == cfg['cases_sha256'], 'Cases changed')
    originals = checked(folder/raw, evidence[raw])
    require([c['id'] for c in cases] == [c['id'] for c in originals]
            and len({c['id'] for c in cases}) == len(cases), 'Missing or duplicate cases')
    return image, {c['id']: (c, row['original']) for c, row in zip(cases, originals, strict=True)}


def verify_routes(route, request, response, events, logs, down=False):
    """Each unique query must have one matching decision and exactly one recipient, or none on outage."""
    method, path, status = request['method'], request['path'], response['status']
    if down:
        require(status == 502, 'A stopped target must return 502')
    actual = [event for event in events if event.get('path') == path]
    require(actual == [{'m2s_route': route, 'method': method, 'path': path, 'status': status,
                        'request_sha256': local.sha(local.decode(request['body_b64'])),
                        'response_sha256': local.sha(local.decode(response['body_b64']))}],
            'Gateway receipt mismatch: ' + path)
    for role in ROLES:
        hits = [(verb, code) for verb, target, code in ACCESS.findall(logs[role]) if target == path]
        expected = [(method, str(status))] if role == route and not down else []
        require(hits == expected, f'Unexpected {role} access for {path}: {hits}')


def compare_mixed(mixed, clip, face):
    """Check the original service's combined answer against independent split requests."""
    dims = {'imageHeight', 'imageWidth'}
    require(set(mixed) == dims | {'clip', 'facial-recognition'} and set(clip) == dims | {'clip'},
            'Incomplete combined output')
    require(all(mixed[k] == clip[k] for k in dims), 'CLIP image size differs')
    require(all(isinstance(v['clip'], str) for v in (mixed, clip)), 'Invalid CLIP encoding')
    a, b = (local.numeric_vector(strict_json(v['clip']), 512) for v in (mixed, clip))
    diff = max(abs(x-y) for x, y in zip(a, b, strict=True))
    require(diff <= 1e-6, 'Combined CLIP vector differs')
    scores = check_faces({k: v for k, v in mixed.items() if k != 'clip'}, face, 1, .7)
    return {'clip_max_abs_diff': diff, **scores}


def phases(items):
    batches = {}
    for phase in ('normal', 'clip', 'face'):
        rows = []
        order = ['image', 'person', 'mixed']
        if phase == 'normal':
            order.extend(name for name in items if name not in ('image', 'person', 'mixed'))
        for name in order:
            route, req = items[name]
            path = req['path']
            path += ('&' if '?' in path else '?') + 'joint=' + phase + '-' + name
            rows.append({'id': name, 'route': route, 'down': route == phase,
                         'request': {**req, 'path': path}})
        batches[phase] = rows
    return batches


def samples(clip, face, inputs):
    """Use a small intersection of frozen fixtures and one new real combined request."""
    baseline = {
        'image': clip['coffee-image'], 'person': face['positive'],
        'text': clip['unicode-text'], 'no-face': face['no-face'],
        'clip-error': clip['clip-invalid-options'], 'face-error': face['bad-options'],
        'ocr-error': face['bad-ocr'], 'malformed': face['invalid-json'], 'health': face['health'],
    }
    items = {name: (route, baseline[name][0]['request']) for route, keys in [
        ('clip', ['image', 'text', 'clip-error']), ('face', ['person', 'no-face', 'face-error']),
        ('retain', ['ocr-error', 'malformed', 'health'])] for name in keys}
    astronaut = inputs/'astronaut.png'
    pins = read(FACE/'pins.json')
    require(digest(astronaut) == pins['samples']['astronaut.png'], 'Unexpected face sample')
    visual = strict_json(local.fields_of(items['image'][1])['entries'])
    pair = strict_json(local.fields_of(items['person'][1])['entries'])
    for name, route, entries in [('astronaut', 'clip', visual), ('mixed', 'retain', {**visual, **pair})]:
        body, mime = multipart({'entries': json.dumps(entries)}, astronaut)
        items[name] = (route, {'method': 'POST', 'path': '/predict',
                              'headers': {'Content-Type': mime}, 'body_b64': base64.b64encode(body).decode()})
    return phases(items), baseline


def evaluate(batches, baseline, results, logs):
    events = local.events_from(logs['gateway'])
    evidence = []
    for phase, rows in batches.items():
        require(len(results[phase]) == len(rows), 'Incomplete batch')
        for row, response in zip(rows, results[phase], strict=True):
            name, route = row['id'], row['route']
            request = row['request']
            verify_routes(route, request, response, events, logs, row['down'])
            check = {'phase': phase, 'id': name, 'route': route, 'status': response['status'],
                     'request_sha256': local.sha(local.decode(request['body_b64'])),
                     'response_sha256': local.sha(local.decode(response['body_b64']))}
            if not row['down']:
                if name in baseline:
                    case, original = baseline[name]
                    diff = local.compare_response(case, response, original)
                    if 'vector' in case['expect']:
                        check['clip_max_abs_diff'] = diff
                    if name in ('person', 'no-face'):
                        check.update(check_faces(payload(response), payload(original), int(name == 'person'), .7))
                else:
                    require(response['status'] == 200 and response['headers']['content-type'] == 'application/json',
                            'New image request failed: ' + name)
            evidence.append(check)
    normal = {row['id']: payload(result) for row, result in zip(batches['normal'], results['normal'], strict=True)
              if row['id'] in ('person', 'astronaut')}
    for phase, rows in batches.items():
        for row, response in zip(rows, results[phase], strict=True):
            if row['id'] == 'mixed':
                measured = compare_mixed(payload(response), normal['astronaut'], normal['person'])
                next(e for e in evidence if e['phase'] == phase and e['id'] == 'mixed').update(measured)
    return evidence


def payload(response):
    return strict_json(local.decode(response['body_b64']))


def prepare_files(root, batches, inputs):
    # Keep reference answers outside the network. Only the original ML service needs both bundles.
    gateway, retain = root/'gateway', root/'retain'
    gateway.mkdir()
    retain.mkdir()
    for target in (gateway, retain):
        shutil.copyfile(ROOT/'joint_gateway.py', target/'joint_gateway.py')
    shutil.copyfile(CLIP/'migration_scope.json', gateway/'clip-scope.json')
    shutil.copyfile(CLIP/'pins.json', gateway/'clip-pins.json')
    shutil.copyfile(FACE/'pins.json', retain/'face-pins.json')
    shutil.copyfile(SERVER/'local_hybrid_judge.py', gateway/'local_hybrid_judge.py')
    for phase, rows in batches.items():
        write(gateway/(phase+'.json'), [row['request'] for row in rows])
    for model in read(FACE/'pins.json')['files']:
        relative = Path(model['path'])
        require(relative.as_posix() in ('detection/model.onnx', 'recognition/model.onnx'), 'Invalid face model')
        target = retain/'face-model'/relative
        target.parent.mkdir(parents=True)
        shutil.copyfile(inputs/(relative.parent.name+'.onnx'), target)
        require(digest(target) == model['sha256'], 'Changed face weights')


# Execute inside the gateway. First two normal requests hit different workers concurrently.
CLIENT = """
import sys, json, concurrent.futures
sys.path.insert(0, '/joint')
import local_hybrid_judge as local
requests = local.read('/joint/' + sys.argv[1] + '.json')
def call(req):
    return local.http_call('127.0.0.1', 3004, req)
with concurrent.futures.ThreadPoolExecutor(2) as pool:
    responses = list(pool.map(call, requests[:2]))
responses.extend(map(call, requests[2:]))
print(json.dumps(responses))
"""


def wait_ready(container):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        state = strict_json(docker('inspect', '--format', '{{json .State}}', container))
        if state['Health']['Status'] == 'healthy':
            return
        require(state['Running'], 'Container exited before readiness: ' + container[:12])
        time.sleep(.75)
    raise RuntimeError('Readiness timed out: ' + container[:12])


def execute(images, files, out):
    require(not os.environ.get('DOCKER_HOST') and strict_json(docker('context', 'inspect'))[0]
            ['Endpoints']['docker']['Host'].startswith(('npipe://', 'unix://')), 'Local Docker required')
    for image in images.values():
        require(docker('image', 'inspect', '--format', '{{.Id}}', image) == image, 'Missing local image')
    containers, logs, results = {}, {}, {}
    run_id = 'm2s-joint-' + uuid.uuid4().hex[:12]
    with ExitStack() as cleanup:
        network = docker('network', 'create', '--internal', run_id)
        cleanup.callback(docker, 'network', 'rm', network)
        require(docker('network', 'inspect', '--format', '{{.Internal}}', network) == 'true',
                'Expected isolated Docker network')
        try:
            for role in (*ROLES, 'gateway'):
                front = role == 'gateway'
                port = 3004 if front else 3003
                target = 'face' if front else ('clip' if role == 'retain' else role)
                probe = ('python -c "import urllib.request; assert urllib.request.urlopen('
                         f"'http://127.0.0.1:{port}/ping', timeout=3).status == 200" + '"')
                args = ['create', '--pull=never', '--name', run_id+'-'+role, '--network', network,
                        '--network-alias', role, '--read-only', '--cpus=1' if front else '--cpus=2',
                        '--memory=512m' if front else '--memory=6g', '--tmpfs',
                        '/tmp:rw,nosuid,mode=1777,size=' + ('256m' if front else '2g'),
                        '--health-cmd', probe, '--health-interval=3s', '--health-retries=24']
                command = []
                if role in ('gateway', 'retain'):
                    args.extend(['--mount', f'type=bind,source={(files/role).resolve()},target=/joint,readonly'])
                    factory = 'gateway' if front else 'retained'
                    command = ['python', '-m', 'uvicorn', '--app-dir', '/joint', 'joint_gateway:'+factory,
                               '--factory', '--host', '0.0.0.0', '--port', str(port), '--workers', '1']
                cid = docker(*args, images[target], *command)
                containers[role] = cid
                cleanup.callback(docker, 'rm', '--force', cid)
                docker('start', cid)
            for cid in containers.values():
                wait_ready(cid)
            for phase in ('normal', 'clip', 'face'):
                if phase != 'normal':
                    docker('stop', '--time', '5', containers[phase])
                response = docker('exec', containers['gateway'], 'python', '-c', CLIENT, phase, timeout=600)
                results[phase] = strict_json(response)
                print(phase, [r['status'] for r in results[phase]], flush=True)
                if phase == 'clip':
                    docker('start', containers[phase])
                    wait_ready(containers[phase])
        finally:
            for role, cid in containers.items():
                logs[role] = docker('logs', cid)
                (out/(role+'.log')).write_text(logs[role], encoding='utf-8')
    return run_id, results, logs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('clip', 'face', 'inputs', 'out'):
        parser.add_argument('--'+name, type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    require(not any(out.is_relative_to(p.resolve()) for p in (args.clip, args.face, args.inputs, ROOT)),
            'Use a separate new results directory')
    clip_id, clip = accepted(args.clip, 'clip')
    face_id, face = accepted(args.face, 'face')
    images = {'clip': clip_id, 'face': face_id}
    require(clip_id != face_id, 'Expected two distinct images')
    batches, baseline = samples(clip, face, args.inputs)
    sources = {name: digest(ROOT/name) for name in ('joint_gateway.py', 'run_joint.py', 'test_joint.py')}
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory(dir=out) as root:
        prepare_files(Path(root), batches, args.inputs)
        run_id, results, logs = execute(images, Path(root), out)
    checks = evaluate(batches, baseline, results, logs)
    write(out/'summary.json', {'status': 'LOCAL_PASS', 'scope': 'joint_immich_ml_http',
          'aws_validated': False, 'full_immich_verified': False, 'images': images,
          'run': run_id, 'cleanup': True, 'sources': sources, 'checks': checks})
    print('LOCAL_PASS', len(checks), 'joint requests, including both outages')


if __name__ == '__main__':
    main()
