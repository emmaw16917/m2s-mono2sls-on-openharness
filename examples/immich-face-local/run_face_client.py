"""Check the official Immich ML client through the local router and Lambda emulator."""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import uuid

from run_face import ROOT, SHARED, PINS, REPORT, artifacts, check, local, rie
from run_handoff import json_lines, new_output, verify_no_ports

NODE = 'public.ecr.aws/lambda/nodejs:22-x86_64'
READY = """
import socket, time, urllib.request
deadline = time.monotonic() + 120
for host, port in [('lambda',8080), ('bridge',8081), ('gateway',3004), ('retain',3003)]:
    while True:
        try:
            with socket.create_connection((host, port), timeout=2):
                break
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.5)
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://gateway:3004/ping',timeout=10) as r:
    assert r.status == 200
"""


def verify_routes(data, gateway, bridge, runtime):
    routes = json_lines(gateway, 'm2s_route')
    forwarded = [r for r in routes if r['path'] == '/predict']
    invocations = json_lines(bridge, 'm2s_lambda_bridge')
    requests = [r for r in data['requests'] if r['host'] == 'gateway']
    local.require(len(requests) == len(forwarded) == len(invocations) == len(data['results']) == 3
                  and len(data['requests']) == 6, 'Unexpected official client call count')
    for row, route, invocation in zip(requests, forwarded, invocations, strict=True):
        local.require(route['m2s_route'] == 'migrate' and row['status'] == 200 and
                      all(row[k] == route[k] == invocation[k]
                          for k in ('path', 'method', 'status', 'request_sha256', 'response_sha256')),
                      'Client, gateway and Lambda receipts disagree')
    local.require(runtime.count('INVOKE RTDONE(status: success') == 3, 'Lambda invocation count differs')
    for name, dest, status in [('only-detection', 'retain', 400), ('only-recognition', 'retain', 400),
                               ('other-model', 'retain', 400), ('outage', 'migrate', 502),
                               ('retained-inference', 'retain', 200)]:
        hits = [r for r in routes if r['path'] == '/predict?check=' + name]
        local.require(len(hits) == 1 and hits[0]['m2s_route'] == dest and hits[0]['status'] == status,
                      'Unexpected routing for ' + name)


def run(ws, source, inputs, runtime, output):
    report = check(ws)
    local.require(report == local.read(ws / REPORT), 'Face summary changed')
    cfg = local.read(ws / local.CONFIG)
    recipe = artifacts.read_recipe(ws)
    binary = runtime / 'aws-lambda-rie'
    rie._rie(binary, rie.RIE_SHA256)
    endpoint = local.strict_json(local.docker('context', 'inspect'))[0]['Endpoints']['docker']['Host']
    local.require(not os.environ.get('DOCKER_HOST') and endpoint.startswith(('npipe://', 'unix://')),
                  'Local Docker engine required')
    image = local.strict_json(local.docker('image', 'inspect', cfg['image_id']))[0]
    node = local.strict_json(local.docker('image', 'inspect', NODE))[0]['Id']
    out = new_output(output)
    fixtures = out / 'fixtures'
    fixtures.mkdir()
    for name, digest in PINS['samples'].items():
        shutil.copyfile(inputs / name, fixtures / name)
        local.require(artifacts.digest(fixtures / name) == digest, 'Sample differs')
    shutil.copyfile(source / 'server/src/repositories/machine-learning.repository.ts',
                    fixtures / 'official-repository.ts')
    shutil.copyfile(SHARED / 'lambda_bridge.py', fixtures / 'lambda_bridge.py')
    shutil.copyfile(ROOT / 'official_face.cjs', fixtures / 'official_face.cjs')
    local.require(',' not in str(fixtures) + str(binary), 'Unsupported comma in bind mount path')
    run_id = uuid.uuid4().hex
    with ExitStack() as stack:
        net = local.docker('network', 'create', '--internal', 'm2s-face-' + run_id)
        stack.callback(local.docker, 'network', 'rm', net)
        local.require(local.strict_json(local.docker('network', 'inspect', net))[0]['Internal'],
                      'Network must be internal')

        def create(role, command, extra=(), image_id=None, memory='512m'):
            cid = local.docker('create', '--pull=never', '--network', net, '--network-alias', role,
                               '--read-only', '--user', recipe['runtime']['user'], '--no-healthcheck',
                               '--tmpfs', '/tmp:rw,nosuid,mode=1777,size=2048m', '--cap-drop=ALL',
                               '--security-opt=no-new-privileges', '--cpus=2', '--memory=' + memory,
                               '--memory-swap=' + memory, '--pids-limit=256', '--label', 'm2s.face=' + run_id,
                               *extra, image_id or cfg['image_id'], *command)
            stack.callback(local.docker, 'rm', '--force', cid)
            verify_no_ports(local.strict_json(local.docker('inspect', cid)))
            if image_id is None:
                local.docker('start', cid)
            return cid

        mount = ['--mount', f'type=bind,source={fixtures},target=/checks,readonly']
        target = create('lambda', rie.runtime_command(image, recipe), [
            '--mount', f'type=bind,source={binary},target={rie.RIE_TARGET},readonly',
            '--env', 'AWS_LAMBDA_FUNCTION_TIMEOUT=120', '--env', 'AWS_LAMBDA_FUNCTION_MEMORY_SIZE=6144',
            '--entrypoint', rie.RIE_TARGET], memory='6g')
        create('retain', cfg['commands']['retain'], memory='6g')
        bridge = create('bridge', ['python', '/checks/lambda_bridge.py'], mount)
        gateway = create('gateway', cfg['commands']['gateway'], [
            '--env', 'M2S_FACE_URL=http://bridge:8081', '--env', 'M2S_RETAINED_URL=http://retain:3003'])
        local.docker('exec', gateway, 'python', '-c', READY, timeout=145)

        def client(mode):
            cid = create(mode, ['/checks/official_face.cjs', mode],
                         [*mount, '--entrypoint', '/var/lang/bin/node'], image_id=node)
            data = local.strict_json(local.docker('start', '--attach', cid, timeout=500))
            state = local.strict_json(local.docker('inspect', cid))[0]['State']
            local.require(state['ExitCode'] == 0 and not state['Running'], 'Client did not finish cleanly')
            local.write(out / (mode + '.json'), data)
            return data

        print('Checking official detectFaces()', flush=True)
        data = client('normal')
        print('Checking retained backend during Lambda outage', flush=True)
        local.docker('stop', '--time', '2', target)
        local.require(not local.strict_json(local.docker('inspect', target))[0]['State']['Running'],
                      'Local Lambda still running')
        outage = client('outage')
        logs = []
        for role, cid in [('gateway', gateway), ('bridge', bridge), ('lambda', target)]:
            logs.append(local.docker('logs', cid))
            (out / (role + '.log')).write_text(logs[-1], encoding='utf-8')
        verify_routes(data, *logs)
    result = {'status': 'PASS', 'scope': 'official_detectFaces_local', 'full_immich_server_verified': False,
              'cloud_ready': False, 'image_id': image['Id'], 'node_image_id': node, 'run_id': run_id,
              'cases': data['results'], 'boundary': data['probes'], 'outage': outage['probes'],
              'evidence': {p.relative_to(out).as_posix(): artifacts.digest(p)
                           for p in out.rglob('*') if p.is_file()}}
    local.write(out / 'summary.json', result)
    print('Official client and failure isolation PASS', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('workspace', 'source', 'inputs', 'runtime', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    run(args.workspace.absolute(), args.source.absolute(), args.inputs.absolute(),
        args.runtime.absolute(), args.output.absolute())
