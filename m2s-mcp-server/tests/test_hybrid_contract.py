"""Frozen scoped CLIP contracts: real validation with only Docker replaced."""
import copy
import importlib
import json
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_hybrid_judge as local
import image_artifacts as artifacts
from test_image_artifacts import fixture as artifact_fixture
from test_local_hybrid_judge import make_evidence


def api():
    assert importlib.util.find_spec('hybrid_contract'), 'frozen hybrid contract is not implemented'
    return importlib.import_module('hybrid_contract')


def workspace(tmp_path, monkeypatch):
    ws, recipe, source = artifact_fixture(tmp_path)
    root = Path(__file__).resolve().parents[2] / 'examples/immich-clip-local'
    monkeypatch.syspath_prepend(str(root))
    from prepare_acceptance import make_cases
    assets = tmp_path / 'assets'
    assets.mkdir()
    images = []
    for name in ('cat', 'coffee', 'rocket'):
        (assets / (name + '.png')).write_bytes(b'unit image ' + name.encode())
        images.append({'id': name, 'file': name + '.png', 'text': name, 'width': 2, 'height': 3})
    reference = {'vectors': {key: {'values': [1.] + [0.] * 511}
                            for key in ['unicode-text'] + [n + kind for n in ('cat', 'coffee', 'rocket') for kind in ('-image', '-text')]}}
    cases = make_cases({'model': 'test-model', 'images': images, 'unicode_text': '\u4e00\u676f\u5496\u5561'}, reference, assets)
    local.write(ws / local.CASES, cases)
    scope = local.read(ws / local.SCOPE)
    scope['routes'][0]['selector']['allowed_tasks'] = [['clip', 'visual'], ['clip', 'textual']]
    local.write(ws / local.SCOPE, scope)
    local.write(ws / 'storage/analysis_report.json', {'entry_points': [{'method': 'POST', 'path': '/predict'}], 'migration_scope': scope})
    recipe['local_hybrid']['cases_sha256'] = artifacts.digest(ws / local.CASES)
    local.write(ws / artifacts.RECIPE, recipe)
    def fake_build(ws, out, recipe):
        local.write(out / 'image.json', {'Id': 'sha256:' + 'c' * 64, 'Architecture': 'amd64', 'Os': 'linux'})
        return 'sha256:' + 'c' * 64
    monkeypatch.setattr(artifacts, 'build_local', fake_build)
    assert artifacts.build(ws)['status'] == 'PASS'
    receipt(ws, cases)
    return ws, cases, source


def receipt(ws, cases, binding=None):
    raw, events = [], []
    for case in cases:
        exp = case['expect']
        payload = dict(exp.get('fields', {}))
        if 'vector' in exp:
            payload['clip'] = json.dumps(exp['vector']['values'])
        body = json.dumps(payload).encode()
        observation = {'id': case['id'], 'status': exp['status'], 'body_b64': __import__('base64').b64encode(body).decode(), 'headers': {'content-type': 'application/json'}, 'elapsed_ms': 1.0}
        observation['original'] = {k: v for k, v in observation.items() if k in ('status', 'body_b64', 'headers')}
        raw.append(observation)
        request = case['request']
        events.append({'m2s_route': case['destination'], 'method': request['method'], 'path': request['path'], 'request_sha256': local.sha(local.decode(request['body_b64'])), 'response_sha256': local.sha(body), 'status': exp['status']})
    old = make_evidence(ws, cases, raw, events)
    out = ws / (binding['run_dir'] if binding else 'verification/local-hybrid/' + uuid.uuid4().hex)
    out.mkdir(parents=True, exist_ok=True)
    for child in old.iterdir():
        child.rename(out / child.name)
    old.rmdir()
    info = local.read(out / 'gateway.inspect.json')
    for mount in info[0]['Mounts']:
        mount['Source'] = str(out / ('fixtures' if mount['Destination'] == '/m2s-checks' else 'responses'))
    local.write(out / 'gateway.inspect.json', info)
    doc = local.read(ws / local.VERDICT)
    doc['run_dir'] = out.relative_to(ws).as_posix()
    doc['evidence'] = {name: artifacts.digest(out / name) for name in doc['evidence']}
    if binding is not None:
        doc['hybrid_contract'] = binding
    local.write(ws / local.VERDICT, doc)
    return doc


def accept_fresh(ws, cases):
    started = api().begin_run(ws)
    assert started['status'] == 'PASS', started
    receipt(ws, cases, started['binding'])
    result = api().accept(ws)
    assert result['status'] == 'PASS', result
    return result


def test_freeze_requires_baseline_and_freezes_without_changing_v2(tmp_path, monkeypatch):
    ws, cases, _ = workspace(tmp_path, monkeypatch)
    original = {'status': 'FAIL', 'reason': 'V2 still blocked'}
    local.write(ws / 'verification/verdict_judge.json', original)
    frozen = api().freeze(ws)
    assert frozen['status'] == 'PASS', frozen
    assert frozen['version'] == 1
    assert api().freeze(ws)['unchanged'] is True
    assert api().check_frozen(ws)['status'] == 'PASS'
    assert api().check(ws)['status'] != 'PASS'
    result = accept_fresh(ws, cases)
    assert result['scope'] == 'declared_hybrid_local_contract'
    assert result['pipeline_gate_released'] is False
    assert result['cloud_ready'] is False
    assert local.read(ws / 'verification/verdict_judge.json') == original
    assert api().check(ws)['status'] == 'PASS'


@pytest.mark.parametrize('change', ['missing-baseline', 'failed-baseline', 'missing-source', 'missing-facts', 'missing-recipe', 'missing-task', 'missing-retained', 'duplicate-case', 'invalid-vector'])
def test_unready_contract_cannot_be_frozen(tmp_path, monkeypatch, change):
    ws, cases, source = workspace(tmp_path, monkeypatch)
    if change == 'missing-baseline': (ws / local.VERDICT).unlink()
    elif change == 'failed-baseline': local.write(ws / local.VERDICT, {'status': 'ERROR'})
    elif change == 'missing-source': source.unlink()
    elif change == 'missing-facts': (ws / 'storage/analysis_report.json').unlink()
    elif change == 'missing-recipe': (ws / artifacts.RECIPE).unlink()
    else:
        if change == 'missing-task': cases = [c for c in cases if not c['id'].endswith('-image')]
        elif change == 'missing-retained': cases = [c for c in cases if c['destination'] == 'migrate']
        elif change == 'duplicate-case': cases.append(copy.deepcopy(cases[0]))
        elif change == 'invalid-vector': cases[0]['expect']['vector']['values'] = [True] * 512
        local.write(ws / local.CASES, cases)
        recipe = local.read(ws / artifacts.RECIPE)
        recipe['local_hybrid']['cases_sha256'] = artifacts.digest(ws / local.CASES)
        local.write(ws / artifacts.RECIPE, recipe)
    assert api().freeze(ws)['status'] != 'PASS'
    assert not (ws / api().MANIFEST).exists()


@pytest.mark.parametrize('change', ['cases', 'scope', 'facts', 'source', 'config', 'framework', 'missing-raw'])
def test_frozen_identity_and_evidence_cannot_drift(tmp_path, monkeypatch, change):
    ws, cases, source = workspace(tmp_path, monkeypatch)
    assert api().freeze(ws)['status'] == 'PASS'
    accept_fresh(ws, cases)
    if change == 'framework':
        monkeypatch.setattr(api(), 'FRAMEWORK_FILES', (*api().FRAMEWORK_FILES, 'no-such-framework.py'))
    elif change == 'missing-raw':
        doc = local.read(ws / local.VERDICT)
        (ws / doc['run_dir'] / 'responses/raw.json').unlink()
    else:
        path = source if change == 'source' else ws / {'cases': local.CASES, 'scope': local.SCOPE, 'facts': 'storage/analysis_report.json', 'config': local.CONFIG}[change]
        path.write_bytes(path.read_bytes() + b' ')
    assert api().check(ws)['status'] != 'PASS'
    assert api().accept(ws)['status'] != 'PASS'
    assert local.read(ws / api().VERDICT)['status'] != 'PASS'


def test_refreeze_is_explicit_and_invalidates_prior_acceptance(tmp_path, monkeypatch):
    ws, cases, _ = workspace(tmp_path, monkeypatch)
    first = api().freeze(ws)
    accept_fresh(ws, cases)
    facts = ws / 'storage/analysis_report.json'
    facts.write_bytes(facts.read_bytes() + b' ')
    assert api().freeze(ws)['status'] != 'PASS'
    assert local.read(ws / api().MANIFEST)['version'] == first['version']
    monkeypatch.setattr(local, '_run_locked', lambda *a, **k: receipt(ws, cases))
    second = api().freeze(ws, refreeze=True)
    assert second['status'] == 'PASS', second
    assert second['version'] == 2
    assert api().check(ws)['status'] != 'PASS'
    accept_fresh(ws, cases)


def test_old_receipt_and_token_cannot_be_replayed_after_new_attempt(tmp_path, monkeypatch):
    ws, cases, _ = workspace(tmp_path, monkeypatch)
    assert api().freeze(ws)['status'] == 'PASS'
    assert api().accept(ws)['status'] != 'PASS'
    accept_fresh(ws, cases)
    old = local.read(ws / local.VERDICT)
    assert api().begin_run(ws)['status'] == 'PASS'
    assert api().check(ws)['status'] != 'PASS'
    local.write(ws / local.VERDICT, old)
    assert api().accept(ws)['status'] != 'PASS'
    assert local.read(ws / api().VERDICT)['status'] != 'PASS'


def test_failed_local_attempt_invalidates_contract_success(tmp_path, monkeypatch):
    ws, cases, _ = workspace(tmp_path, monkeypatch)
    assert api().freeze(ws)['status'] == 'PASS'
    accept_fresh(ws, cases)
    assert api().begin_run(ws)['status'] == 'PASS'
    local.write(ws / local.VERDICT, {'status': 'ERROR', 'error': 'execution failed'})
    assert api().accept(ws)['status'] != 'PASS'
    assert api().check(ws)['status'] != 'PASS'


def test_changed_inputs_during_evidence_check_cannot_freeze(tmp_path, monkeypatch):
    ws, _, _ = workspace(tmp_path, monkeypatch)
    original = local._check_evidence_locked
    def change(path):
        result = original(path)
        facts = ws / 'storage/analysis_report.json'
        facts.write_bytes(facts.read_bytes() + b' ')
        return result
    monkeypatch.setattr(local, '_check_evidence_locked', change)
    assert api().freeze(ws)['status'] != 'PASS'


def test_parallel_owner_lock_blocks_freeze_and_begin(tmp_path, monkeypatch):
    ws, _, _ = workspace(tmp_path, monkeypatch)
    with local.workspace_lock(ws):
        assert api().freeze(ws)['status'] != 'PASS'
        assert api().begin_run(ws)['status'] != 'PASS'


def test_escaping_verdict_link_is_rejected_without_writing_target(tmp_path, monkeypatch):
    ws, _, _ = workspace(tmp_path, monkeypatch)
    external = tmp_path / 'outside.json'
    external.write_text('keep')
    try:
        (ws / 'verification/verdict_hybrid_contract.json').symlink_to(external)
    except OSError:
        pytest.skip('symlink creation unavailable')
    assert api().freeze(ws)['status'] != 'PASS'
    assert external.read_text() == 'keep'

def test_other_declared_scope_and_vector_dimensions_can_freeze(tmp_path, monkeypatch):
    ws, _, _ = workspace(tmp_path, monkeypatch)
    from test_local_hybrid_judge import sample
    cases = sample()[0]
    for case in cases:
        case['request']['path'] = case['request']['path'].replace('/predict', '/infer')
    local.write(ws / local.CASES, cases)
    scope = local.read(ws / local.SCOPE)
    scope['routes'][0]['path'] = '/infer'
    scope['routes'][0]['selector']['allowed_tasks'] = [['clip', 'textual']]
    local.write(ws / local.SCOPE, scope)
    local.write(ws / 'storage/analysis_report.json', {'entry_points': [{'method': 'POST', 'path': '/infer'}]})
    recipe = local.read(ws / artifacts.RECIPE)
    recipe['local_hybrid']['cases_sha256'] = artifacts.digest(ws / local.CASES)
    local.write(ws / artifacts.RECIPE, recipe)
    assert artifacts.build(ws)['status'] == 'PASS'
    receipt(ws, cases)
    frozen = api().freeze(ws)
    assert frozen['status'] == 'PASS', frozen
    assert local.read(ws / api().MANIFEST)['cases'] == 2
    accept_fresh(ws, cases)


@pytest.mark.parametrize('change', ['binding-file', 'binding-summary', 'old-timestamp', 'baseline-removed', 'missing-frozen-case'])
def test_binding_and_frozen_baseline_are_required(tmp_path, monkeypatch, change):
    ws, cases, _ = workspace(tmp_path, monkeypatch)
    assert api().freeze(ws)['status'] == 'PASS'
    started = api().begin_run(ws)
    assert started['status'] == 'PASS'
    doc = receipt(ws, cases, started['binding'])
    out = ws / doc['run_dir']
    if change == 'binding-file':
        binding = copy.deepcopy(started['binding'])
        binding['run_token'] = 'f' * 32
        local.write(out / api().BINDING, binding)
    elif change == 'binding-summary':
        doc['hybrid_contract']['freeze_version'] += 1
        local.write(ws / local.VERDICT, doc)
    elif change == 'old-timestamp':
        import os
        path = out / 'responses/raw.json'
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    elif change == 'baseline-removed':
        baseline = local.read(ws / api().MANIFEST)['baseline']
        (ws / baseline['run_dir'] / 'responses/raw.json').unlink()
    else:
        local.write(ws / local.CASES, cases[1:])
    assert api().accept(ws)['status'] != 'PASS'
    assert api().check(ws)['status'] != 'PASS'


def test_input_change_during_acceptance_does_not_publish_pass(tmp_path, monkeypatch):
    ws, cases, _ = workspace(tmp_path, monkeypatch)
    assert api().freeze(ws)['status'] == 'PASS'
    start = api().begin_run(ws)
    receipt(ws, cases, start['binding'])
    original = local._check_evidence_locked
    def change(path):
        result = original(path)
        facts = ws / 'storage/analysis_report.json'
        facts.write_bytes(facts.read_bytes() + b' ')
        return result
    monkeypatch.setattr(local, '_check_evidence_locked', change)
    assert api().accept(ws)['status'] != 'PASS'
    assert local.read(ws / api().VERDICT)['status'] != 'PASS'

@pytest.mark.parametrize('when', ['before-begin', 'after-begin'])
def test_candidate_can_evolve_without_refreezing_validation_contract(tmp_path, monkeypatch, when):
    ws, cases, source = workspace(tmp_path, monkeypatch)
    first = api().freeze(ws)
    assert first['status'] == 'PASS'
    old_binding = api().begin_run(ws)['binding'] if when == 'after-begin' else None
    source.write_text('print("new implementation")\n')
    recipe = local.read(ws / artifacts.RECIPE)
    recipe['files'][0]['sha256'] = artifacts.digest(source)
    local.write(ws / artifacts.RECIPE, recipe)
    assert artifacts.build(ws)['status'] == 'PASS'
    assert api().check_frozen(ws)['status'] == 'PASS'
    if old_binding:
        receipt(ws, cases, old_binding)
        assert api().accept(ws)['status'] != 'PASS'
    result = accept_fresh(ws, cases)
    assert result['version'] == first['version'] == 1
    assert result['freeze_sha256'] == first['freeze_sha256']
    assert api().check(ws)['status'] == 'PASS'


@pytest.mark.parametrize('destination,change',[('retain','body'),('retain','header'),('migrate','body')])
def test_frozen_original_rejects_candidate_and_retain_codrift(tmp_path,monkeypatch,destination,change):
    ws,cases,_=workspace(tmp_path,monkeypatch)
    assert api().freeze(ws)['status']=='PASS'
    started=api().begin_run(ws);receipt(ws,cases,started['binding'])
    doc=local.read(ws/local.VERDICT);out=ws/doc['run_dir']
    raw=local.read(out/'responses/raw.json');i=next(i for i,c in enumerate(cases) if c['destination']==destination)
    if change=='body':
        payload=local.strict_json(local.decode(raw[i]['body_b64']));payload['unexpected']='changed in both services'
        blob=json.dumps(payload).encode();raw[i]['body_b64']=__import__('base64').b64encode(blob).decode()
        raw[i]['original']['body_b64']=raw[i]['body_b64']
        events=local.events_from((out/'gateway.log').read_text());events[i]['response_sha256']=local.sha(blob)
        (out/'gateway.log').write_text('\n'.join(json.dumps(e) for e in events))
    else:
        raw[i]['headers']['content-type']='text/plain';raw[i]['original']['headers']['content-type']='text/plain'
    local.write(out/'responses/raw.json',raw)
    doc['evidence']={n:artifacts.digest(out/n) for n in doc['evidence']};local.write(ws/local.VERDICT,doc)
    assert local.check_evidence(ws)['status']=='PASS', 'current-run comparator intentionally sees equal results'
    assert api().accept(ws)['status']=='ERROR'


def test_operator_refreeze_can_execute_a_new_case_baseline(tmp_path,monkeypatch):
    ws,cases,_=workspace(tmp_path,monkeypatch)
    first=api().freeze(ws);assert first['status']=='PASS'
    cases[0]['request']['path'] += '&new-contract=1'
    local.write(ws/local.CASES,cases)
    recipe=local.read(ws/artifacts.RECIPE);recipe['local_hybrid']['cases_sha256']=artifacts.digest(ws/local.CASES)
    local.write(ws/artifacts.RECIPE,recipe);assert artifacts.build(ws)['status']=='PASS'
    calls=[]
    def baseline(path,*,_baseline_only=False):
        assert _baseline_only
        calls.append('baseline');return receipt(path,cases)
    monkeypatch.setattr(local,'_run_locked',baseline)
    assert api().freeze(ws)['status']=='ERROR'
    assert calls==[]
    frozen=api().freeze(ws,refreeze=True)
    assert frozen['status']=='PASS',frozen
    assert frozen['version']==2 and calls==['baseline']
    assert api().check(ws)['status']=='ERROR'


def test_refreeze_failure_cannot_leave_old_acceptance_green(tmp_path,monkeypatch):
    ws,cases,_=workspace(tmp_path,monkeypatch);api().freeze(ws);accept_fresh(ws,cases)
    facts=ws/'storage/analysis_report.json';facts.write_bytes(facts.read_bytes()+b' ')
    monkeypatch.setattr(local,'_run_locked',lambda *a,**k:{'status':'ERROR','error':'baseline failed'})
    result=api().freeze(ws,refreeze=True)
    assert result['status']=='ERROR'
    assert local.read(ws/api().VERDICT)['status']=='ERROR'
    assert api().check(ws)['status']=='ERROR'


def test_expected_run_token_prevents_cross_run_acceptance(tmp_path,monkeypatch):
    ws,cases,_=workspace(tmp_path,monkeypatch);api().freeze(ws);accept_fresh(ws,cases)
    before=(ws/api().VERDICT).read_bytes()
    result=api().accept(ws,expected_run_token='f'*32)
    assert result['status']=='ERROR' and (ws/api().VERDICT).read_bytes()==before
