"""Official RIE protocol verification of migrated cases only, never AWS acceptance.

RIE is an externally mounted, hash-pinned executable. It starts the image's
original app command and discovers /opt/extensions/lambda-adapter itself.
The client sends only v2 events to RIE's invocation endpoint on port 8080.
No Runtime API is implemented here and no direct app HTTP response substitutes
for a Lambda envelope. IAM, AWS orchestration and retained routing are untested.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import uuid
from urllib.parse import urlsplit

VERDICT = 'verification/verdict_lambda_local.json'
RUN = 'verification/lambda_local_run.json'
ROOT = 'verification/lambda-local'
RIE_SHA256 = '5ccd1df155e92aa3eb055e60fba492afdebf424626a7983b13a39aa5c2b71616'
RIE_TARGET = '/m2s-rie/aws-lambda-rie'
INVOKE = '/2015-03-31/functions/function/invocations'
MAX_BODY = 6 * 1024 * 1024
LABEL = 'm2s.lambda-local-run'
LIMITS = {'scope': 'migrated_lambda_rie_only', 'cloud_ready': False,
          'aws_validated': False, 'pipeline_gate_released': False, 'retained_tested': 0}
ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, AttributeError,
          OverflowError, RecursionError, UnicodeError, subprocess.SubprocessError)
EVIDENCE = ('binding.json', 'fixtures/events.json', 'fixtures/lambda_local_judge.py', 'responses/raw.json',
            'container.log', 'container.inspect.json', 'network.inspect.json', 'image.inspect.json',
            'image-inputs.json', 'cleanup.json')


class PayloadTooLarge(ValueError):
    pass


def wire(event):
    return json.dumps(event, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def events(cases, token, started_ns):
    result = []
    for case in cases:
        if case['destination'] != 'migrate':
            continue
        request = case['request']; path = urlsplit(request['path'])
        headers = {k.lower(): v for k, v in request['headers'].items()}
        headers['host'] = 'local.invalid'
        event = {'version': '2.0', 'routeKey': '$default', 'rawPath': path.path,
                 'rawQueryString': path.query, 'headers': headers,
                 'requestContext': {'accountId': 'local', 'apiId': 'local', 'domainName': 'local.invalid',
                                    'domainPrefix': 'local', 'http': {'method': request['method'], 'path': path.path,
                                    'protocol': 'HTTP/1.1', 'sourceIp': '127.0.0.1', 'userAgent': 'm2s-rie'},
                                    'requestId': token + '-' + case['id'], 'routeKey': '$default',
                                    'stage': '$default', 'timeEpoch': started_ns // 1000000},
                 'body': request['body_b64'], 'isBase64Encoded': True}
        if len(wire(event)) > MAX_BODY:
            raise PayloadTooLarge('serialized Lambda event exceeds 6 MiB including base64 and envelope')
        result.append({'id': case['id'], 'event': event})
    return result


def _response(record):
    import local_hybrid_judge as local
    transport = record['transport']
    local.require(type(transport['status']) is int and transport['status'] == 200, 'RIE transport status differs')
    headers = transport['headers']
    local.require(isinstance(headers, list) and all(isinstance(p, list) and len(p) == 2
                  and all(isinstance(v, str) for v in p) for p in headers), 'invalid RIE transport headers')
    local.require(not any(k.lower() in ('lambda-runtime-function-error-type', 'x-amz-function-error') for k, v in headers),
                  'RIE reported a function error')
    blob = local.decode(transport['body_b64'])
    if len(blob) > MAX_BODY:
        raise PayloadTooLarge('buffered Lambda response envelope exceeds 6 MiB')
    value = local.strict_json(blob)
    local.require(isinstance(value, dict) and {'statusCode', 'headers', 'body', 'isBase64Encoded'} <= set(value)
                  and set(value) <= {'statusCode', 'headers', 'body', 'isBase64Encoded', 'multiValueHeaders', 'cookies'},
                  'invalid Lambda response envelope')
    local.require(type(value['statusCode']) is int and 100 <= value['statusCode'] <= 599
                  and type(value['isBase64Encoded']) is bool and isinstance(value['body'], str), 'invalid Lambda response types')
    local.require(value.get('multiValueHeaders', {}) == {} and value.get('cookies', []) == [],
                  'unsupported or malformed multi-value response headers/cookies')
    hdr = value['headers']
    local.require(isinstance(hdr, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in hdr.items()),
                  'invalid Lambda response headers')
    normalized = {k.lower(): v for k, v in hdr.items()}
    local.require(len(normalized) == len(hdr), 'duplicate Lambda response header')
    body = local.decode(value['body']) if value['isBase64Encoded'] else value['body'].encode('utf-8')
    local.require(len(body) <= MAX_BODY, 'business response too large')
    return {'status': value['statusCode'], 'headers': {'content-type': normalized.get('content-type')},
            'body_b64': base64.b64encode(body).decode()}


def compare(cases, originals, records, envelopes):
    """Compare actual Lambda responses; routing evidence is deliberately separate."""
    import local_hybrid_judge as local
    failures, maximum = [], 0.0
    ids = [c['id'] for c in cases]
    if (not isinstance(records, list) or len(originals) != len(cases) or len(records) != len(cases)
            or not all(isinstance(r, dict) for r in records) or [r.get('id') for r in records] != ids
            or [e['id'] for e in envelopes] != ids or not all(c['destination'] == 'migrate' for c in cases)):
        return {'status': 'FAIL', **LIMITS, 'failures': ['missing, extra, reordered or non-migrated cases']}
    for case, original, record, event in zip(cases, originals, records, envelopes):
        try:
            local.require(record['event_sha256'] == local.sha(wire(event['event'])), 'event does not belong to this run')
            actual = _response(record); exp = case['expect']
            local.require(actual['status'] == exp['status'] == original['status'], 'business HTTP status differs')
            local.require(actual['headers'] == original['headers'], 'business response headers differ')
            blob, baseline = local.decode(actual['body_b64']), local.decode(original['body_b64'])
            if 'fields' in exp:
                for data in (blob, baseline):
                    fields = local.strict_json(data)
                    local.require(isinstance(fields, dict) and all(k in fields and
                                  json.dumps(fields[k], sort_keys=True) == json.dumps(v, sort_keys=True)
                                  for k, v in exp['fields'].items()), 'declared fields differ')
            if 'vector' in exp:
                vector = exp['vector']; payload, oracle = local.strict_json(blob), local.strict_json(baseline)
                local.require(isinstance(payload, dict) and isinstance(oracle, dict), 'response must be a JSON object')
                local.require(isinstance(payload.get(vector['field']), str) and isinstance(oracle.get(vector['field']), str),
                              'vector wire field must remain a JSON string')
                values = local.numeric_vector(local.strict_json(payload.pop(vector['field'])), vector['dimension'])
                old = local.numeric_vector(local.strict_json(oracle.pop(vector['field'])), vector['dimension'])
                fixed = local.numeric_vector(vector['values'], vector['dimension'])
                local.require(json.dumps(payload, sort_keys=True) == json.dumps(oracle, sort_keys=True), 'non-vector fields differ')
                diff = max(max(abs(a-b), abs(a-e), abs(b-e)) for a, b, e in zip(values, old, fixed))
                local.require(diff <= vector['atol'], 'vector exceeds frozen tolerance')
                maximum = max(maximum, diff)
            else:
                local.require(blob == baseline, 'response bytes differ from frozen original')
        except PayloadTooLarge as exc:
            return {'status': 'ERROR', **LIMITS, 'error': str(exc)}
        except ERRORS as exc:
            failures.append({'case': case['id'], 'error': str(exc)})
    return {'status': 'FAIL' if failures else 'PASS', **LIMITS, 'cases_run': len(cases),
            'max_abs_diff': maximum, 'failures': failures}


def _safe(ws):
    import image_artifacts as artifacts
    import lambda_image
    import hybrid_contract
    lambda_image._safe(ws)
    hybrid_contract._safe(ws)
    for name in (VERDICT, RUN, ROOT):
        artifacts.owned(ws, ws / name)


def _rie(path, pinned):
    import image_artifacts as artifacts
    import local_hybrid_judge as local
    local.require(pinned == RIE_SHA256, 'unsupported official RIE v1.38 SHA256')
    path = Path(path)
    local.require(path.is_absolute() and path.is_file() and not any(artifacts.linked(p) for p in (path, *path.parents)),
                  'RIE must be an absolute unlinked local executable')
    local.require(isinstance(pinned, str) and re.fullmatch(r'[a-f0-9]{64}', pinned)
                  and artifacts.digest(path) == pinned, 'RIE SHA256 differs')
    with path.open('rb') as stream:
        header = stream.read(64)
    local.require(len(header) == 64 and header[:7] == b'\x7fELF\x02\x01\x01'
                  and struct.unpack_from('<H', header, 16)[0] in (2, 3)
                  and struct.unpack_from('<H', header, 18)[0] == 62, 'RIE must be an x86_64 ELF executable')
    return {'source': str(path.absolute()), 'sha256': pinned}


def _ready(ws):
    """Caller holds the shared lock; use the existing lock-free verification cores."""
    import image_artifacts as artifacts
    import local_hybrid_judge as local
    import lambda_image
    import hybrid_contract
    candidate = lambda_image._check_locked(ws)
    accepted = hybrid_contract._verify_run(ws)
    local.require(accepted == local.read(ws / hybrid_contract.VERDICT), 'no fresh accepted hybrid candidate')
    manifest = local.read(ws / hybrid_contract.MANIFEST)
    baseline = ws / manifest['baseline']['run_dir'] / 'responses/raw.json'
    artifacts.owned(ws, baseline)
    cases = local.read(ws / local.CASES)
    raw = local.read(baseline)
    local.require(isinstance(raw, list) and all(isinstance(r, dict) for r in raw)
                  and [r.get('id') for r in raw] == [c['id'] for c in cases], 'frozen original response set differs')
    migrated = [c for c in cases if c['destination'] == 'migrate']
    originals = [r['original'] for c, r in zip(cases, raw) if c['destination'] == 'migrate']
    local.require(migrated, 'no declared migrated cases')
    snapshot = {'lambda': candidate, 'hybrid': accepted, 'baseline_source': baseline.relative_to(ws).as_posix(),
                'baseline_sha256': artifacts.digest(baseline), 'framework_sha256': artifacts.digest(__file__)}
    return snapshot, migrated, originals, local.read(ws / artifacts.RECIPE)


def _save(path, data):
    """Standard-library writer also used by the isolated container client."""
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    temp.replace(path)


def client(root, out):
    """Send v2 payloads only to official RIE; record unmodified outer responses."""
    records = []
    items = json.loads((root / 'events.json').read_text(encoding='utf-8'))
    deadline = time.monotonic() + 45
    while True:
        try:
            with socket.create_connection(('127.0.0.1', 8080), timeout=1):
                break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(.2)
    for item in items:
        body = wire(item['event'])
        if len(body) > MAX_BODY:
            raise PayloadTooLarge('serialized Lambda event exceeds 6 MiB')
        started = time.monotonic()
        connection = http.client.HTTPConnection('127.0.0.1', 8080, timeout=150)
        try:
            connection.request('POST', INVOKE, body=body, headers={'Content-Type': 'application/json'})
            response = connection.getresponse()
            blob = response.read(MAX_BODY + 1)
            record = {'id': item['id'], 'event_sha256': hashlib.sha256(body).hexdigest(),
                      'elapsed_ms': (time.monotonic() - started) * 1000,
                      'transport': {'status': response.status, 'headers': [list(p) for p in response.getheaders()],
                                    'body_b64': base64.b64encode(blob).decode()}}
            records.append(record); _save(out / 'raw.json', records)
            if len(blob) > MAX_BODY:
                raise PayloadTooLarge('buffered Lambda response envelope exceeds 6 MiB')
        finally:
            connection.close()


def runtime_command(image, recipe):
    import local_hybrid_judge as local
    entry = image['Config'].get('Entrypoint') or []
    cmd = image['Config']['Cmd']
    local.require(isinstance(entry, list) and all(isinstance(v, str) and v for v in entry)
                  and cmd == recipe['runtime']['command'], 'pinned image startup command differs')
    return entry + cmd


def execute(ws, binding, out):
    import local_hybrid_judge as local
    import image_artifacts as artifacts
    image_id = binding['inputs']['lambda']['inputs']['local_image_id']
    recipe = local.read(ws / artifacts.RECIPE)
    endpoint = local.strict_json(local.docker('context', 'inspect'))[0]['Endpoints']['docker']['Host']
    local.require(not os.environ.get('DOCKER_HOST') and endpoint.startswith(('npipe://', 'unix://')), 'local Docker socket required')
    image = local.strict_json(local.docker('image', 'inspect', image_id))
    local.require(image[0]['Id'] == image_id, 'local image identity differs')
    _save(out / 'image.inspect.json', image)
    network = container = None
    cleanup = {'container_removed': None, 'network_removed': None, 'errors': []}
    try:
        network = local.docker('network', 'create', '--internal', '--label', LABEL + '=' + binding['run_token'],
                               'm2s-rie-' + binding['run_token'][:12])
        args = ['create', '--pull=never', '--network', network, '--read-only', '--user', recipe['runtime']['user'],
                '--cpus=2', '--memory=6g', '--memory-swap=6g', '--pids-limit=256', '--cap-drop=ALL',
                '--security-opt=no-new-privileges', '--no-healthcheck', '--label', LABEL + '=' + binding['run_token'],
                '--tmpfs', '/tmp:rw,nosuid,mode=1777,size=2g', '--env', 'AWS_LAMBDA_FUNCTION_TIMEOUT=120',
                '--env', 'AWS_LAMBDA_FUNCTION_MEMORY_SIZE=6144']
        for source, target, readonly in ((binding['rie']['source'], RIE_TARGET, True),
                                         (out / 'fixtures', '/m2s-rie/fixtures', True),
                                         (out / 'responses', '/m2s-rie/results', False)):
            local.require(',' not in str(source), 'Docker bind source cannot contain comma')
            args += ['--mount', f'type=bind,source={source},target={target}' + (',readonly' if readonly else '')]
        args += ['--entrypoint', RIE_TARGET, image_id, *runtime_command(image[0], recipe)]
        container = local.docker(*args)
        local.docker('start', container)
        script = ("import hashlib,json,os,pathlib; a=pathlib.Path('/opt/extensions/lambda-adapter');"
                  "r=pathlib.Path('/m2s-rie/aws-lambda-rie');"
                  "print(json.dumps({'adapter_sha256':hashlib.sha256(a.read_bytes()).hexdigest(),"
                  "'adapter_mode':a.stat().st_mode & 511,'rie_sha256':hashlib.sha256(r.read_bytes()).hexdigest(),'uid':os.getuid()}))")
        _save(out / 'image-inputs.json', local.strict_json(local.docker('exec', container, 'python', '-c', script)))
        local.docker('exec', container, 'python', '/m2s-rie/fixtures/lambda_local_judge.py', '--client',
                     timeout=180 * len(local.read(out / 'fixtures/events.json')) + 60)
    finally:
        if container:
            try:
                (out / 'container.log').write_text(local.docker('logs', container), encoding='utf-8')
            except Exception as exc: cleanup['errors'].append('logs: ' + str(exc))
            try: _save(out / 'container.inspect.json', local.strict_json(local.docker('inspect', container)))
            except Exception as exc: cleanup['errors'].append('container inspect: ' + str(exc))
            try:
                local.docker('rm', '--force', container); cleanup['container_removed'] = container
            except Exception as exc: cleanup['errors'].append('container cleanup: ' + str(exc))
        if network:
            try: _save(out / 'network.inspect.json', local.strict_json(local.docker('network', 'inspect', network)))
            except Exception as exc: cleanup['errors'].append('network inspect: ' + str(exc))
            try:
                local.docker('network', 'rm', network); cleanup['network_removed'] = network
            except Exception as exc: cleanup['errors'].append('network cleanup: ' + str(exc))
        _save(out / 'cleanup.json', cleanup)
        local.require(not cleanup['errors'], 'RIE capture/cleanup failed: ' + '; '.join(cleanup['errors']))


def _runtime(ws, binding, out, recipe, cases):
    import local_hybrid_judge as local
    image = local.read(out / 'image.inspect.json')[0]
    info = local.read(out / 'container.inspect.json')[0]
    network = local.read(out / 'network.inspect.json')[0]
    cfg, host = info['Config'], info['HostConfig']
    local.require(image['Id'] == info['Image'] == binding['inputs']['lambda']['inputs']['local_image_id'], 'runtime image differs')
    local.require(network['Internal'] is True and network['Labels'][LABEL] == binding['run_token']
                  and cfg['Labels'][LABEL] == binding['run_token'], 'network/run identity differs')
    local.require(info['State']['Running'] and not info['State']['OOMKilled'], 'runtime stopped or OOM')
    networks = info['NetworkSettings']['Networks']
    local.require(len(networks) == 1 and next(iter(networks.values()))['NetworkID'] == network['Id'], 'runtime network differs')
    local.require(host['ReadonlyRootfs'] is True and not host.get('PortBindings') and not host.get('PublishAllPorts')
                  and host['Privileged'] is False, 'runtime isolation differs')
    local.require(host['Memory'] == host['MemorySwap'] == 6 * 1024**3 and host['NanoCpus'] == 2000000000
                  and host['PidsLimit'] == 256 and host['CapDrop'] == ['ALL'] and host['SecurityOpt'] == ['no-new-privileges']
                  and host['Tmpfs'] == {'/tmp': 'rw,nosuid,mode=1777,size=2g'}, 'runtime resource limits differ')
    local.require(cfg['User'] == recipe['runtime']['user'] and cfg['Cmd'] == runtime_command(image, recipe)
                  and cfg['Entrypoint'] == [RIE_TARGET] and cfg['WorkingDir'] == recipe['runtime']['workdir'], 'runtime command/user differs')
    expected_env = dict(v.split('=', 1) for v in image['Config']['Env'])
    expected_env.update(AWS_LAMBDA_FUNCTION_TIMEOUT='120', AWS_LAMBDA_FUNCTION_MEMORY_SIZE='6144')
    actual_env = dict(v.split('=', 1) for v in cfg['Env'])
    local.require(actual_env == expected_env and len(actual_env) == len(cfg['Env']), 'runtime environment differs')
    expected_mounts = {RIE_TARGET: (Path(binding['rie']['source']), False),
                       '/m2s-rie/fixtures': (out / 'fixtures', False), '/m2s-rie/results': (out / 'responses', True)}
    mounts = info['Mounts']
    local.require(len(mounts) == 3 and {m['Destination'] for m in mounts} == set(expected_mounts), 'unexpected runtime mounts')
    for mount in mounts:
        path, writable = expected_mounts[mount['Destination']]
        local.require(mount['Type'] == 'bind' and mount['RW'] is writable
                      and Path(mount['Source']).resolve() == path.resolve(), 'runtime mount source/permission differs')
    adapter = local.read(ws / 'storage/lambda_config.json')['adapter']
    local.require(local.read(out / 'image-inputs.json') == {'adapter_sha256': adapter['sha256'], 'adapter_mode': 493,
                  'rie_sha256': binding['rie']['sha256'], 'uid': int(recipe['runtime']['user'].split(':')[0])},
                  'runtime adapter/RIE hash, permissions or uid differ')
    cleanup = local.read(out / 'cleanup.json')
    local.require(cleanup == {'container_removed': info['Id'], 'network_removed': network['Id'], 'errors': []},
                  'runtime resources were not successfully cleaned')
    log = (out / 'container.log').read_text(encoding='utf-8')
    local.require(re.search(r'External agent lambda-adapter \([^\n]+\) registered', log), 'official adapter registration missing')
    local.require(log.count('INVOKE RTDONE(status: success') == len(cases), 'RIE invocation completion count differs')
    requests = [m.groups() for m in re.finditer(r'"([A-Z]+) ([^ ]+) HTTP/[0-9.]+"\s+(\d{3})\b', log)]
    for case in cases:
        wanted = (case['request']['method'], case['request']['path'], str(case['expect']['status']))
        local.require([r for r in requests if r[:2] == wanted[:2]] == [wanted], 'app receipt differs: ' + case['id'])


def _verify(ws, binding, ready):
    import local_hybrid_judge as local
    import image_artifacts as artifacts
    snapshot, cases, originals, recipe = ready
    local.require(local.read(ws / RUN) in ({'state': 'RUNNING', 'binding': binding},
                                         {'state': 'ACCEPTED', 'binding': binding}), 'old or replayed RIE run')
    local.require(binding['inputs'] == snapshot, 'candidate/contract/framework changed during or after RIE run')
    local.require(binding['rie'] == _rie(binding['rie']['source'], binding['rie']['sha256']), 'RIE identity changed')
    local.require(re.fullmatch(r'[a-f0-9]{32}', binding['run_token']) and type(binding['started_ns']) is int
                  and binding['run_dir'] == ROOT + '/' + binding['run_token'], 'invalid RIE run identity')
    out = ws / binding['run_dir']
    artifacts.owned(ws, out)
    hashes = artifacts.inventory(out)
    local.require(set(hashes) == set(EVIDENCE), 'incomplete or unexpected RIE evidence')
    for name in EVIDENCE:
        artifacts.owned(ws, out / name)
        local.require((out / name).stat().st_mtime_ns >= binding['started_ns'], 'RIE evidence predates run: ' + name)
    local.require(local.read(out / 'binding.json') == binding, 'pre-run RIE binding differs')
    expected = events(cases, binding['run_token'], binding['started_ns'])
    local.require(local.read(out / 'fixtures/events.json') == expected, 'RIE events differ from frozen requests')
    local.require(hashes['fixtures/lambda_local_judge.py'] == artifacts.digest(__file__), 'RIE client differs')
    _runtime(ws, binding, out, recipe, cases)
    result = compare(cases, originals, local.read(out / 'responses/raw.json'), expected)
    return {**result, 'binding': binding, 'run_dir': binding['run_dir'], 'evidence': hashes}


def run(ws, rie_path, rie_sha256):
    import local_hybrid_judge as local
    ws = Path(ws).absolute()
    error = {'status': 'ERROR', **LIMITS}
    try:
        _safe(ws)
        with local.workspace_lock(ws):
            _save(ws / VERDICT, {**error, 'error': 'RIE run started; prior result invalidated'})
            _save(ws / RUN, {'state': 'INVALIDATED'})
            try:
                rie = _rie(rie_path, rie_sha256)
                ready = _ready(ws)
                token, started = uuid.uuid4().hex, time.time_ns()
                binding = {'run_token': token, 'started_ns': started, 'run_dir': ROOT + '/' + token,
                           'rie': rie, 'inputs': ready[0]}
                _save(ws / RUN, {'state': 'RUNNING', 'binding': binding})
                out = ws / binding['run_dir']; out.mkdir(parents=True, exist_ok=False)
                error['run_dir'] = binding['run_dir']
                _save(out / 'binding.json', binding)
                _save(out / 'fixtures/events.json', events(ready[1], token, started))
                shutil.copyfile(__file__, out / 'fixtures/lambda_local_judge.py')
                local.container_output(out / 'responses')
                execute(ws, binding, out)
                result = _verify(ws, binding, _ready(ws))
            except ERRORS as exc:
                result = {**error, 'error': str(exc)}
            _save(ws / RUN, {'state': 'ACCEPTED', 'binding': binding} if result['status'] == 'PASS' else {'state': 'FAILED'})
            _save(ws / VERDICT, result)
            return result
    except ERRORS as exc:
        return {**error, 'error': str(exc)}


def check(ws):
    import local_hybrid_judge as local
    ws = Path(ws).absolute()
    try:
        _safe(ws)
        with local.workspace_lock(ws):
            saved = local.read(ws / VERDICT)
            local.require(saved.get('status') == 'PASS', 'no passing RIE verdict')
            local.require(local.read(ws / RUN) == {'state': 'ACCEPTED', 'binding': saved['binding']}, 'RIE run is not the current accepted attempt')
            current = _verify(ws, saved['binding'], _ready(ws))
            local.require(current == saved, 'RIE verdict differs from current raw evidence')
            return current
    except ERRORS as exc:
        return {'status': 'ERROR', **LIMITS, 'error': str(exc)}


if __name__ == '__main__':
    if sys.argv[1:] != ['--client']:
        raise SystemExit('Use run(workspace, rie_path, rie_sha256) on the host')
    client(Path('/m2s-rie/fixtures'), Path('/m2s-rie/results'))
