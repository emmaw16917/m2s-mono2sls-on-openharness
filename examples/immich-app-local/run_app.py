"""Use an accepted Immich joint gateway in a disposable, private application stack."""
import argparse
from contextlib import ExitStack
from collections import Counter
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT.parents[1]/'m2s-mcp-server')]
import app_client
from joint_team import agent_runner, contract
from local_hybrid_judge import docker, require, read, write, events_from, strict_json
from image_artifacts import digest

joint = contract.joint
IMAGES = {
    'app': 'ghcr.io/immich-app/immich-server:v3.4.2',
    'database': 'ghcr.io/immich-app/postgres:14-vectorchord0.4.3-pgvectors0.2.0@sha256:bcf63357191b76a916ae5eb93464d65c07511da41e3bf7a8416db519b40b1c23',
    'redis': 'docker.io/valkey/valkey:9@sha256:418652cfb58ef879d4978c33553735d7147016032d5aefaa14c828e611eb9dfd',
}
SERVER_ID = 'sha256:fc880c1bf665b4aab1e74c15e56ab871225989cd546536e6b77e771869af06bd'
SQL = """
SELECT json_build_object(
 'assets', (SELECT count(*) FROM asset),
 'clip', (SELECT count(*) FROM smart_search WHERE vector_dims(embedding) = 512),
 'faces', (SELECT count(*) FROM asset_face),
 'embeddings', (SELECT count(*) FROM face_search WHERE vector_dims(embedding) = 512),
 'thumbs', (SELECT count(DISTINCT "assetId") FROM asset_file WHERE type='thumbnail'),
 'previews', (SELECT count(DISTINCT "assetId") FROM asset_file WHERE type='preview')
)
"""


def check_database(result):
    require(result == {'assets': 3, 'clip': 3, 'faces': 1, 'embeddings': 1, 'thumbs': 3, 'previews': 3},
            'Unexpected persisted records: ' + str(result))


def receipts(logs, entry, routes):
    contract.check_boot(logs['gateway'], entry, routes)
    decisions = [row for row in events_from(logs['gateway']) if row['path'].split('?')[0] == '/predict']
    expected = {'clip': 6, 'face': 3, 'retain': 0}
    require(all(row['method'] == 'POST' and row['status'] == 200 for row in decisions), 'ML request failed')
    require(Counter(row['m2s_route'] for row in decisions) == Counter(expected),
            'Wrong prediction distribution: ' + str(Counter(row['m2s_route'] for row in decisions)))
    require(len({row['request_sha256'] for row in decisions}) == 9, 'Repeated ML request')
    for role, count in expected.items():
        hits = [status for method, path, status in joint.ACCESS.findall(logs[role])
                if path.split('?')[0] == '/predict' and method == 'POST']
        require(hits == ['200'] * count, 'Backend receipts differ: ' + role)
    return expected


def media():
    clip = read(joint.CLIP/'pins.json')['baseline_config']
    face = read(joint.FACE/'pins.json')
    return {**{sample['file']: sample['sha256'] for sample in clip['images']},
            'astronaut.png': face['samples']['astronaut.png']}


def server_config():
    return {'machineLearning': {
        'enabled': True, 'urls': ['http://gateway:3004'],
        'clip': {'enabled': True, 'modelName': 'ViT-B-32__openai'},
        'facialRecognition': {'enabled': True, 'modelName': 'buffalo_s', 'minScore': .7, 'minFaces': 1},
        'ocr': {'enabled': False}},
        'job': {'faceDetection': {'concurrency': 1}, 'smartSearch': {'concurrency': 1}},
        'newVersionCheck': {'enabled': False}, 'reverseGeocoding': {'enabled': False}, 'map': {'enabled': False}}


def prepare(ws, root):
    report = agent_runner.check(ws)
    candidate = ws/'candidate'
    cfg = contract.config(candidate)
    inputs = Path(cfg['inputs'])
    clip_assets = Path(read(Path(cfg['workspaces']['clip'])/'storage/clip_team_inputs.json')['baseline'])/'assets'
    joint.prepare_files(root, {}, inputs)
    for item in (contract.ROUTES, contract.ENTRY):
        file = root/'gateway'/Path(item).name
        shutil.copyfile(candidate/item, file)
        require(digest(file) == report['binding'][item], 'Staged gateway differs from accepted model result')
    client = root/'client'
    client.mkdir()
    shutil.copyfile(ROOT/'app_client.py', client/'app_client.py')
    for name in app_client.FILES.values():
        source = inputs if name == 'astronaut.png' else clip_assets
        shutil.copyfile(source/name, client/name)
        require(digest(client/name) == media()[name], 'Unverified public fixture: ' + name)
    write(root/'server.json', server_config())
    return {'entry': report['binding'][contract.ENTRY], 'routes': report['binding'][contract.ROUTES],
            'accepted_run': report['run'], 'images': cfg['images']}


def local_images(binding):
    endpoint = strict_json(docker('context', 'inspect'))[0]['Endpoints']['docker']['Host']
    require(not os.environ.get('DOCKER_HOST') and endpoint.startswith(('npipe://', 'unix://')),
            'Only local Docker is supported')
    ids = {}
    for role, ref in {**IMAGES, **binding['images']}.items():
        ids[role] = docker('image', 'inspect', '--format', '{{.Id}}', ref)
        expected = SERVER_ID if role == 'app' else ref.split('@')[-1]
        require(ids[role] == expected, 'Unexpected local image ID: ' + role)
    return ids


def mount(source, target):
    return ['--mount', f'type=bind,source={source.resolve()},target={target},readonly']


def execute(root, out, binding):
    ids = local_images(binding)
    run = 'm2s-app-' + uuid.uuid4().hex[:12]
    containers = {}
    password = secrets.token_hex(24)
    write(out/'run.json', {'name': run, 'images': ids, 'binding': binding})
    print('Starting private application run', run, flush=True)
    with ExitStack() as cleanup:
        def network(suffix):
            net = docker('network', 'create', '--internal', run+'-'+suffix)
            cleanup.callback(docker, 'network', 'rm', net)
            require(docker('network', 'inspect', '--format', '{{.Internal}}', net) == 'true', 'Network is not private')
            return net

        application, ml = network('app'), network('ml')

        def start(role, image, options, cmd=(), *, on_ml=False, probe=None):
            args = ['create', '--pull=never', '--name', run+'-'+role,
                    '--network', ml if on_ml else application, '--network-alias', role]
            if probe:
                args += ['--health-cmd', probe, '--health-interval=3s', '--health-retries=40', '--health-timeout=6s']
            cid = docker(*args, *options, ids[image], *cmd)
            cleanup.callback(docker, 'rm', '--force', '--volumes', cid)
            containers[role] = cid
            docker('start', cid)
            return cid

        try:
            start('database', 'database', ['--shm-size=128m', '--tmpfs',
                  '/var/lib/postgresql/data:rw,nosuid,size=1g', '-e', 'POSTGRES_USER=postgres',
                  '-e', 'POSTGRES_DB=immich', '-e', 'POSTGRES_PASSWORD='+password,
                  '-e', 'POSTGRES_INITDB_ARGS=--data-checksums'],
                  probe='pg_isready -h 127.0.0.1 -U postgres -d immich')
            start('redis', 'redis', ['--tmpfs', '/data:rw,nosuid,size=128m'],
                  probe='valkey-cli ping | grep -q PONG')
            for role in ('clip', 'face', 'retain', 'gateway'):
                front = role == 'gateway'
                image = 'face' if front else ('clip' if role == 'retain' else role)
                port = 3004 if front else 3003
                probe = ('python -c "import urllib.request; assert urllib.request.urlopen('
                         f"'http://127.0.0.1:{port}/ping',timeout=3).status==200" + '"')
                options = ['--read-only', '--cpus=2', '--tmpfs', '/tmp:rw,nosuid,mode=1777,size=2g']
                command = []
                if role in ('retain', 'gateway'):
                    factory = 'gateway' if front else 'retained'
                    options += mount(root/role, '/joint')
                    command = ['python', '-m', 'uvicorn', '--app-dir', '/joint', 'joint_gateway:'+factory,
                               '--factory', '--host', '0.0.0.0', '--port', str(port), '--workers', '1']
                cid = start(role, image, options, command, on_ml=True, probe=probe)
                if front:
                    docker('network', 'connect', '--alias', 'gateway', application, cid)
            for role, cid in containers.items():
                print('Waiting for', role, flush=True)
                joint.wait_ready(cid)
            app = start('app', 'app', ['--tmpfs', '/data:rw,nosuid,mode=1777,size=512m',
                        *mount(root/'server.json', '/local-config.json'), '-e', 'IMMICH_CONFIG_FILE=/local-config.json',
                        '-e', 'DB_HOSTNAME=database', '-e', 'DB_USERNAME=postgres', '-e', 'DB_DATABASE_NAME=immich',
                        '-e', 'DB_PASSWORD='+password, '-e', 'DB_VECTOR_EXTENSION=vectorchord',
                        '-e', 'REDIS_HOSTNAME=redis', '-e', 'IMMICH_ALLOW_SETUP=true',
                        '-e', 'IMMICH_MACHINE_LEARNING_URL=http://gateway:3004', '-e', 'NO_COLOR=true'],
                        probe='immich-healthcheck')
            print('Waiting for the server and background workers', flush=True)
            joint.wait_ready(app)
            client = start('client', 'clip', ['--no-healthcheck', '--read-only', '--tmpfs',
                           '/tmp:rw,nosuid,mode=1777,size=64m', *mount(root/'client', '/client'),
                           '--entrypoint', 'python'], ['-B', '-u', '/client/app_client.py'])
            code = docker('wait', client, timeout=540)
            lines = docker('logs', client).splitlines()
            for line in lines:
                if not line.startswith('APP_RESULT '):
                    print(line[:220], flush=True)
            require(code == '0', 'Application client failed')
            report, = [strict_json(line[11:]) for line in lines if line.startswith('APP_RESULT ')]
            write(out/'api.json', report)
            database = strict_json(docker('exec', containers['database'], 'psql', '-X', '-At', '-U', 'postgres',
                                          '-d', 'immich', '-v', 'ON_ERROR_STOP=1', '-c', SQL))
            write(out/'database.json', database)
        finally:
            for role, cid in containers.items():
                if role in ('gateway', 'clip', 'face', 'retain'):
                    text = docker('logs', cid)
                    # Keep only route hashes and HTTP receipt lines, never vectors or media.
                    lines = [s for s in text.splitlines() if s.startswith(('{"joint_entry":', '{"m2s_route":'))
                             or joint.ACCESS.search(s)]
                    (out/(role+'.log')).write_text('\n'.join(lines)+'\n', encoding='utf8')
                elif role in ('app', 'database', 'redis') and not (out/'api.json').exists():
                    tail = docker('logs', '--tail', '50', cid).replace(password, '[redacted]')
                    (out/(role+'-diagnostic.log')).write_text(tail, encoding='utf8')
    require(not docker('ps', '-aq', '--filter', 'name='+run) and
            not docker('network', 'ls', '-q', '--filter', 'name='+run), 'Temporary Docker resources still present')
    write(out/'cleanup.json', {'removed': True, 'run': run})


def summary(out):
    run = read(out/'run.json')
    proof = run['binding']
    report = read(out/'api.json')
    app_client.validate(report)
    for name, item in report['assets'].items():
        require(item['input_sha256'] == media()[app_client.FILES[name]], 'Unexpected uploaded asset')
    database = read(out/'database.json')
    check_database(database)
    require(read(out/'cleanup.json') == {'removed': True, 'run': run['name']}, 'Missing cleanup confirmation')
    logs = {k: (out/(k+'.log')).read_text(encoding='utf8') for k in ('gateway', 'clip', 'face', 'retain')}
    counts = receipts(logs, proof['entry'], proof['routes'])
    evidence = ['run.json', 'cleanup.json', 'api.json', 'database.json', *(k+'.log' for k in logs)]
    return {'status': 'LOCAL_PASS', 'scope': 'immich_server_api_jobs_and_ml', 'version': report['version'],
            'run': run['name'], 'gateway_run': proof['accepted_run'], 'predictions': counts,
            'database': database, 'correct_top_results': len(report['search']), 'cleanup': True,
            'aws_validated': False, 'performance_verified': False, 'paid_model_calls': 0,
            'sources': {n: digest(ROOT/n) for n in ('app_client.py', 'run_app.py')},
            'evidence': {n: digest(out/n) for n in evidence}}


def check(out):
    result = summary(out)
    require(result == read(out/'summary.json'), 'Application evidence changed')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, help='Accepted joint model workspace. Omit for an offline check.')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    require(os.environ.get('M2S_AWS', '0').lower() in ('0', 'false', 'no'), 'Disable AWS first')
    out = args.out.resolve()
    if args.workspace:
        ws = args.workspace.resolve()
        require(not out.is_relative_to(ws) and not out.is_relative_to(contract.ROOT), 'Use a separate output folder')
        out.mkdir(parents=True)
        with tempfile.TemporaryDirectory(dir=out) as tmp:
            binding = prepare(ws, Path(tmp))
            execute(Path(tmp), out, binding)
        write(out/'summary.json', summary(out))
    print(json.dumps(check(out), indent=2))


if __name__ == '__main__':
    main()
