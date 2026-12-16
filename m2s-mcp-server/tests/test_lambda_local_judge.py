"""Offline protocol/evidence tests; only the Docker execution boundary is replaced."""
import base64
import copy
import importlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_hybrid_judge as local
import image_artifacts as artifacts


def api():
    assert importlib.util.find_spec('lambda_local_judge'), 'RIE local verifier is not implemented'
    return importlib.import_module('lambda_local_judge')


def protocol():
    body = b'--boundary\r\nContent-Disposition: form-data; name="image"; filename="x"\r\n\r\n\x00\xff\r\n--boundary--\r\n'
    case = {'id': 'binary', 'destination': 'migrate',
            'request': {'method': 'POST', 'path': '/predict?case=binary&q=a%2Bb&q=x+y&empty=',
                        'headers': {'Content-Type': 'multipart/form-data; boundary=boundary'},
                        'body_b64': base64.b64encode(body).decode()},
            'expect': {'status': 200, 'vector': {'field': 'clip', 'dimension': 2,
                                              'values': [1., 0.], 'atol': 1e-6}, 'fields': {'width': 2}}}
    payload = {'clip': '[1.0,0.0]', 'width': 2}
    original = {'status': 200, 'headers': {'content-type': 'application/json'},
                'body_b64': base64.b64encode(json.dumps(payload).encode()).decode()}
    return case, original, payload


def observations(case, payload):
    events = api().events([case], 'a' * 32, 123000000000)
    envelope = {'statusCode': 200, 'headers': {'Content-Type': 'application/json'},
                'multiValueHeaders': {}, 'cookies': [], 'body': json.dumps(payload), 'isBase64Encoded': False}
    records = [{'id': case['id'], 'event_sha256': local.sha(api().wire(events[0]['event'])),
                'transport': {'status': 200, 'headers': [['Content-Type', 'text/plain; charset=utf-8']],
                              'body_b64': base64.b64encode(json.dumps(envelope).encode()).decode()}, 'elapsed_ms': 1.0}]
    return events, envelope, records


def test_v2_event_preserves_raw_multipart_query_and_run_identity():
    case, _, _ = protocol()
    retained = copy.deepcopy(case); retained['id'] = 'retained'; retained['destination'] = 'retain'
    events = api().events([case, retained], 'a' * 32, 123000000000)
    assert len(events) == 1 and events[0]['id'] == 'binary'
    event = events[0]['event']
    assert event['version'] == '2.0' and event['rawPath'] == '/predict'
    assert event['rawQueryString'] == 'case=binary&q=a%2Bb&q=x+y&empty='
    assert event['body'] == case['request']['body_b64'] and event['isBase64Encoded'] is True
    assert event['headers']['content-type'] == case['request']['headers']['Content-Type']
    assert event['requestContext']['http']['method'] == 'POST'
    assert event['requestContext']['requestId'] == 'a' * 32 + '-binary'


def test_real_lambda_envelope_is_compared_to_original_and_fixed_vector():
    case, original, payload = protocol()
    events, _, records = observations(case, payload)
    result = api().compare([case], [original], records, events)
    assert result['status'] == 'PASS' and result['cases_run'] == 1
    assert result['max_abs_diff'] == 0 and result['retained_tested'] == 0


@pytest.mark.parametrize('change', ['transport', 'function-error', 'status', 'headers', 'vector', 'wire-type',
                                    'nan', 'field', 'extra-field', 'bool-field', 'encoding', 'duplicate-header',
                                    'replay', 'extra-record', 'original', 'fixed-vector'])
def test_protocol_or_business_response_mismatch_fails(change):
    case, original, payload = protocol()
    events, envelope, records = observations(case, payload)
    if change == 'transport': records[0]['transport']['status'] = 500
    elif change == 'function-error': records[0]['transport']['headers'].append(['Lambda-Runtime-Function-Error-Type', 'Unhandled'])
    elif change == 'status': envelope['statusCode'] = 422
    elif change == 'headers': envelope['headers']['Content-Type'] = 'text/plain'
    elif change == 'vector': payload['clip'] = '[0.8,0.2]'
    elif change == 'wire-type': payload['clip'] = [1, 0]
    elif change == 'nan': payload['clip'] = '[NaN,0]'
    elif change == 'field': payload['width'] = 3
    elif change == 'extra-field': payload['extra'] = True
    elif change == 'bool-field': payload['width'] = True
    elif change == 'encoding': envelope['isBase64Encoded'] = 'false'
    elif change == 'duplicate-header': envelope['headers']['content-type'] = 'application/json'
    elif change == 'replay': records[0]['event_sha256'] = '0' * 64
    elif change == 'extra-record': records.append(copy.deepcopy(records[0]))
    elif change == 'original': original['body_b64'] = base64.b64encode(b'{"clip":"[0.5,0.5]","width":2}').decode()
    else: case['expect']['vector']['values'] = [0.5, 0.5]
    envelope['body'] = json.dumps(payload)
    records[0]['transport']['body_b64'] = base64.b64encode(json.dumps(envelope).encode()).decode()
    assert api().compare([case], [original], records, events)['status'] == 'FAIL'


def test_nonvector_response_requires_identical_original_bytes():
    case, original, payload = protocol()
    case['expect'].pop('vector')
    events, envelope, records = observations(case, payload)
    envelope['body'] = json.dumps(payload, separators=(',', ':'))
    records[0]['transport']['body_b64'] = base64.b64encode(json.dumps(envelope).encode()).decode()
    assert api().compare([case], [original], records, events)['status'] == 'FAIL'


def test_base64_encoded_lambda_response_keeps_business_bytes():
    case, original, payload = protocol()
    events, envelope, records = observations(case, payload)
    envelope['body'] = original['body_b64']; envelope['isBase64Encoded'] = True
    records[0]['transport']['body_b64'] = base64.b64encode(json.dumps(envelope).encode()).decode()
    assert api().compare([case], [original], records, events)['status'] == 'PASS'


def test_serialized_event_limit_includes_base64_and_envelope_overhead():
    case, _, _ = protocol()
    case['request']['body_b64'] = base64.b64encode(b'x' * (4500 * 1024)).decode()
    assert len(api().wire(api().events([case], 'a' * 32, 1)[0]['event'])) < 6 * 1024 * 1024
    case['request']['body_b64'] = base64.b64encode(b'x' * (4608 * 1024)).decode()
    with pytest.raises(ValueError, match='6 MiB'):
        api().events([case], 'a' * 32, 1)


def test_oversized_buffered_response_is_an_error_not_a_cloud_compatibility_pass():
    case, original, payload = protocol()
    events, envelope, records = observations(case, payload)
    envelope['body'] = 'x' * (6 * 1024 * 1024)
    records[0]['transport']['body_b64'] = base64.b64encode(json.dumps(envelope).encode()).decode()
    result = api().compare([case], [original], records, events)
    assert result['status'] == 'ERROR'
    assert '6 MiB' in result['error']


def ready(tmp_path, monkeypatch):
    from test_lambda_image import built
    from test_hybrid_contract import receipt, accept_fresh
    import lambda_image
    import hybrid_contract
    ws, binary = built(tmp_path, monkeypatch)
    cases = local.read(ws / local.CASES)
    local.write(ws / 'storage/analysis_report.json', {'entry_points': [{'method': 'POST', 'path': '/predict'}]})
    assert lambda_image.write_template(ws)['status'] == 'PASS'
    receipt(ws, cases)
    assert hybrid_contract.freeze(ws)['status'] == 'PASS'
    accept_fresh(ws, cases)
    rie = tmp_path / 'aws-lambda-rie'; rie.write_bytes(binary.read_bytes())
    monkeypatch.setattr(api(), 'RIE_SHA256', artifacts.digest(rie))  # synthetic unit fixture only
    return ws, rie


def fake_execute(ws, binding, out):
    """Synthetic Docker boundary evidence; never represented as actual execution."""
    image_build = local.read(ws / artifacts.RECEIPT)
    image = local.read(ws / image_build['run_dir'] / 'image.json')
    recipe = local.read(ws / artifacts.RECIPE)
    events = local.read(out / 'fixtures/events.json')
    cases = [c for c in local.read(ws / local.CASES) if c['destination'] == 'migrate']
    raw = []
    for case, event in zip(cases, events):
        payload = dict(case['expect'].get('fields', {}))
        if 'vector' in case['expect']:
            payload[case['expect']['vector']['field']] = json.dumps(case['expect']['vector']['values'])
        response = {'statusCode': case['expect']['status'], 'headers': {'content-type': 'application/json'},
                    'body': json.dumps(payload), 'isBase64Encoded': False}
        raw.append({'id': case['id'], 'event_sha256': local.sha(api().wire(event['event'])), 'elapsed_ms': 1.0,
                    'transport': {'status': 200, 'headers': [['Content-Type', 'text/plain']],
                                  'body_b64': base64.b64encode(json.dumps(response).encode()).decode()}})
    local.write(out / 'responses/raw.json', raw)
    local.write(out / 'image.inspect.json', [image])
    network = {'Id': 'network-id', 'Internal': True, 'Labels': {'m2s.lambda-local-run': binding['run_token']}}
    local.write(out / 'network.inspect.json', [network])
    cfg = {'Cmd': api().runtime_command(image, recipe), 'Entrypoint': ['/m2s-rie/aws-lambda-rie'],
           'User': recipe['runtime']['user'], 'WorkingDir': recipe['runtime']['workdir'],
           'Env': image['Config']['Env'] + ['AWS_LAMBDA_FUNCTION_TIMEOUT=120', 'AWS_LAMBDA_FUNCTION_MEMORY_SIZE=6144'],
           'Labels': {'m2s.lambda-local-run': binding['run_token']}}
    mounts = [{'Type': 'bind', 'Source': str(source), 'Destination': target, 'RW': writable}
              for source, target, writable in [(binding['rie']['source'], '/m2s-rie/aws-lambda-rie', False),
                                               (out / 'fixtures', '/m2s-rie/fixtures', False),
                                               (out / 'responses', '/m2s-rie/results', True)]]
    container = {'Id': 'container-id', 'Image': image['Id'], 'Config': cfg,
                 'State': {'Running': True, 'OOMKilled': False}, 'Mounts': mounts,
                 'HostConfig': {'ReadonlyRootfs': True, 'PortBindings': {}, 'Privileged': False, 'PublishAllPorts': False,
                                'Memory': 6 * 1024**3, 'MemorySwap': 6 * 1024**3, 'NanoCpus': 2000000000,
                                'PidsLimit': 256, 'CapDrop': ['ALL'], 'SecurityOpt': ['no-new-privileges'],
                                'Tmpfs': {'/tmp': 'rw,nosuid,mode=1777,size=2g'}},
                 'NetworkSettings': {'Networks': {'only': {'NetworkID': 'network-id'}}}}
    local.write(out / 'container.inspect.json', [container])
    adapter = local.read(ws / 'storage/lambda_config.json')['adapter']
    local.write(out / 'image-inputs.json', {'adapter_sha256': adapter['sha256'], 'adapter_mode': 493,
                                         'rie_sha256': binding['rie']['sha256'], 'uid': 10001})
    lines = ['External agent lambda-adapter (fixture) registered']
    for case in cases:
        lines.extend(['INVOKE RTDONE(status: success, fixture)',
                      'INFO: 127.0.0.1:1 - "' + case['request']['method'] + ' ' + case['request']['path']
                      + ' HTTP/1.1" ' + str(case['expect']['status']) + ' OK'])
    (out / 'container.log').write_text('\n'.join(lines), encoding='utf-8')
    local.write(out / 'cleanup.json', {'container_removed': 'container-id', 'network_removed': 'network-id', 'errors': []})


def successful(tmp_path, monkeypatch):
    ws, rie = ready(tmp_path, monkeypatch)
    monkeypatch.setattr(api(), 'execute', fake_execute)
    result = api().run(ws, rie, artifacts.digest(rie))
    assert result['status'] == 'PASS', result
    return ws, rie, result


def test_bound_run_and_check_require_current_lambda_and_frozen_contract(tmp_path, monkeypatch):
    ws, rie, result = successful(tmp_path, monkeypatch)
    assert result['cases_run'] == 1 and result['retained_tested'] == 0
    assert result['cloud_ready'] is False and result['aws_validated'] is False
    assert result['pipeline_gate_released'] is False
    assert api().check(ws)['status'] == 'PASS'


@pytest.mark.parametrize('change', ['raw', 'event', 'template', 'manifest', 'rie', 'binding', 'old-time',
                                    'anonymous-network', 'writable-fixtures', 'wrong-entrypoint', 'extra-mount', 'no-extension'])
def test_replay_tampering_and_runtime_policy_drift_are_rejected(tmp_path, monkeypatch, change):
    ws, rie, result = successful(tmp_path, monkeypatch)
    out = ws / result['run_dir']
    if change == 'template': (ws / 'output/lambda/template.yaml').write_text('{}')
    elif change == 'manifest': (ws / 'judge/hybrid_contract_manifest.json').write_text('{}')
    elif change == 'rie': rie.write_bytes(b'changed')
    else:
        if change == 'raw': name = 'responses/raw.json'; data = local.read(out / name); data[0]['event_sha256'] = '0' * 64
        elif change == 'event': name = 'fixtures/events.json'; data = local.read(out / name); data[0]['event']['rawQueryString'] = 'replay=1'
        elif change == 'binding': name = 'binding.json'; data = local.read(out / name); data['run_token'] = 'f' * 32
        elif change == 'old-time':
            import os
            os.utime(out / 'responses/raw.json', ns=(1000000000, 1000000000))
            assert api().check(ws)['status'] == 'ERROR'; return
        elif change == 'anonymous-network': name = 'network.inspect.json'; data = local.read(out / name); data[0]['Internal'] = False
        elif change == 'no-extension':
            name = 'container.log'; (out / name).write_text('no extension registration')
            data = None
        else:
            name = 'container.inspect.json'; data = local.read(out / name)
            if change == 'writable-fixtures': data[0]['Mounts'][1]['RW'] = True
            elif change == 'wrong-entrypoint': data[0]['Config']['Entrypoint'] = ['python']
            else: data[0]['Mounts'].append({'Type': 'bind', 'Source': '/host', 'Destination': '/source', 'RW': False})
        if data is not None: local.write(out / name, data)
        # Rehashing modified evidence must not bypass semantic verification.
        result['evidence'][name] = artifacts.digest(out / name)
        local.write(ws / api().VERDICT, result)
    assert api().check(ws)['status'] == 'ERROR'


def test_failed_attempt_invalidates_previous_rie_pass(tmp_path, monkeypatch):
    ws, rie, old = successful(tmp_path, monkeypatch)
    def fail(*args): raise RuntimeError('execution failed')
    monkeypatch.setattr(api(), 'execute', fail)
    assert api().run(ws, rie, artifacts.digest(rie))['status'] == 'ERROR'
    assert local.read(ws / api().VERDICT)['status'] == 'ERROR'
    assert api().check(ws)['status'] == 'ERROR'


@pytest.mark.parametrize('failure', ['preflight', 'execution'])
def test_restoring_old_pass_after_a_new_attempt_is_rejected(tmp_path, monkeypatch, failure):
    ws, rie, old = successful(tmp_path, monkeypatch)
    if failure == 'execution':
        def fail(*args): raise RuntimeError('execution failed')
        monkeypatch.setattr(api(), 'execute', fail)
    result = api().run(ws, rie, '0' * 64 if failure == 'preflight' else artifacts.digest(rie))
    assert result['status'] == 'ERROR'
    local.write(ws / api().VERDICT, old)
    assert api().check(ws)['status'] == 'ERROR'


def test_declared_object_fields_ignore_json_key_order():
    case, original, payload = protocol()
    case['expect']['fields']['metadata'] = {'a': 1, 'b': 2}
    payload['metadata'] = {'a': 1, 'b': 2}
    original['body_b64'] = base64.b64encode(json.dumps(payload).encode()).decode()
    payload['metadata'] = {'b': 2, 'a': 1}
    events, _, records = observations(case, payload)
    assert api().compare([case], [original], records, events)['status'] == 'PASS'


@pytest.mark.parametrize('key,value', [('multiValueHeaders', []), ('cookies', {}), ('cookies', False)])
def test_invalid_empty_envelope_fields_are_not_silently_dropped(key, value):
    case, original, payload = protocol()
    events, envelope, records = observations(case, payload)
    envelope[key] = value
    records[0]['transport']['body_b64'] = base64.b64encode(json.dumps(envelope).encode()).decode()
    assert api().compare([case], [original], records, events)['status'] == 'FAIL'


def test_rie_hash_and_missing_contract_prevent_docker_calls(tmp_path, monkeypatch):
    ws, rie = ready(tmp_path, monkeypatch)
    monkeypatch.setattr(api(), 'execute', lambda *a: pytest.fail('must fail before Docker'))
    assert api().run(ws, rie, '0' * 64)['status'] == 'ERROR'
    (ws / 'verification/verdict_hybrid_contract.json').write_text('{}')
    assert api().run(ws, rie, artifacts.digest(rie))['status'] == 'ERROR'


def test_execute_start_failure_still_removes_only_own_resources(tmp_path, monkeypatch):
    ws, rie = ready(tmp_path, monkeypatch)
    calls = []
    image = local.read(ws / local.CONFIG)['image_id']
    def docker(*args, **kwargs):
        calls.append(args)
        if args[:2] == ('context', 'inspect'): return '[{"Endpoints":{"docker":{"Host":"npipe://local"}}}]'
        if args[:2] == ('image', 'inspect'):
            receipt = local.read(ws / artifacts.RECEIPT)
            return json.dumps([local.read(ws / receipt['run_dir'] / 'image.json')])
        if args[:2] == ('network', 'create'): return 'own-network'
        if args[0] == 'create': return 'own-container'
        if args[0] == 'start': raise RuntimeError('start failed')
        if args[0] == 'inspect' or args[:2] == ('network', 'inspect'): return '[{}]'
        return ''
    monkeypatch.delenv('DOCKER_HOST', raising=False)
    monkeypatch.setattr(local, 'docker', docker)
    result = api().run(ws, rie, artifacts.digest(rie))
    assert result['status'] == 'ERROR'
    assert ('rm', '--force', 'own-container') in calls
    assert ('network', 'rm', 'own-network') in calls
    create = next(c for c in calls if c[0] == 'create')
    assert '--read-only' in create and '--entrypoint' in create and '-p' not in create
    assert image in create


def test_rie_uses_full_pinned_image_startup_command():
    image={'Config':{'Entrypoint':['tini','--'],'Cmd':['python','server.py']}}
    recipe={'runtime':{'command':['python','server.py']}}
    assert api().runtime_command(image,recipe)==['tini','--','python','server.py']
    image['Config']['Cmd']=['different']
    with pytest.raises(ValueError):api().runtime_command(image,recipe)


def test_self_hashed_unofficial_rie_is_not_an_official_release(tmp_path):
    from test_lambda_image import adapter
    binary,digest=adapter(tmp_path)
    with pytest.raises(ValueError,match='official'):
        api()._rie(binary,digest)
