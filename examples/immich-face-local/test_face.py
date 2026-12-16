"""Offline regressions for the opt-in face example."""
import copy
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parents[1] / 'm2s-mcp-server'))
sys.path.insert(0, str(ROOT))
from face_policy import request_destination
from face_checks import check_faces

SCOPE = json.loads((ROOT / 'migration_scope.json').read_text(encoding='utf-8'))
SLOT = {'modelName': 'buffalo_s'}
PAIR = {'detection': {**SLOT, 'options': {'minScore': 0.7}}, 'recognition': SLOT}
FACE = {'facial-recognition': PAIR}


@pytest.mark.parametrize('value,expected', [
    (FACE, 'migrate'),
    ({'facial-recognition': {k: {'modelName':'immich-app/buffalo_s'} for k in PAIR}}, 'migrate'),
    ({'facial-recognition': {'recognition':SLOT}}, 'retain'),
    ({'facial-recognition': {'detection':SLOT}}, 'retain'),
    ({'facial-recognition': {**PAIR, 'detection':None}}, 'retain'),
    ({'facial-recognition': {**PAIR, 'recognition':{'modelName':'buffalo_l'}}}, 'retain'),
    ({'facial-recognition': {**PAIR, 'recognition':{'modelName':[]}}}, 'retain'),
    ({'facial-recognition': {**PAIR, 'unknown':SLOT}}, 'retain'),
    ({**FACE, 'clip':{}}, 'retain'), ({**FACE, 'ocr':{'recognition':SLOT}}, 'retain'),
    ({'clip':{'visual':SLOT}}, 'retain'), ({'ocr':{'detection':SLOT}}, 'retain'),
    ({}, 'retain'), (None, 'retain')
])
def test_boundary(value, expected):
    assert request_destination(SCOPE, 'POST', '/predict', {'entries': json.dumps(value)}) == expected


def test_ambiguous_and_wrong_endpoints():
    good = json.dumps(FACE)
    duplicate = '{"facial-recognition":{},' + good[1:]
    for method,path,raw in [('GET','/predict',good),('POST','/ping',good),
                            ('POST','/predict',duplicate),('POST','/predict','{')]:
        assert request_destination(SCOPE,method,path,{'entries':raw}) == 'retain'


def sample():
    face = {'boundingBox':{'x1':10,'x2':30,'y1':12,'y2':26}, 'score':0.94,
            'embedding':json.dumps([0.1]*512)}
    return {'imageWidth':40,'imageHeight':30,'facial-recognition':[face]}


def test_compares_face_values_and_empty_results():
    assert check_faces(sample(),sample(),1,0.7)['embedding_max_abs_diff']==0
    empty = {**sample(),'facial-recognition':[]}
    assert check_faces(empty,empty,0,0.7)['count']==0
    with pytest.raises(ValueError):check_faces(empty,empty,1,0.7)


@pytest.mark.parametrize('bad', ['dimension','nonfinite','zero','box','score','extra','missing','vector','size'])
def test_corrupt_face_fails(bad):
    actual = copy.deepcopy(sample())
    face = actual['facial-recognition'][0]
    if bad=='dimension':face['embedding']='[1,2]'
    if bad=='nonfinite':face['embedding']=json.dumps([float('nan')]*512)
    if bad=='zero':face['embedding']=json.dumps([0]*512)
    if bad=='box':face['boundingBox']['x2']=31
    if bad=='score':face['score']=0.5
    if bad=='extra':actual['facial-recognition'].append(face)
    if bad=='missing':face.pop('embedding')
    if bad=='vector':face['embedding']=json.dumps([0.1001]*512)
    if bad=='size':actual['imageHeight']=29
    with pytest.raises(ValueError):check_faces(actual,sample(),1,0.7)


def test_all_faces_are_compared():
    original = sample()
    original['facial-recognition'].append(copy.deepcopy(original['facial-recognition'][0]))
    original['facial-recognition'][1]['boundingBox']['x1'] = 14
    actual = copy.deepcopy(original)
    assert check_faces(actual, original, 2, .7)['count'] == 2
    actual['facial-recognition'][1]['embedding'] = json.dumps([.11]*512)
    with pytest.raises(ValueError):
        check_faces(actual, original, 2, .7)


def test_wrong_sample_and_existing_workspace_are_rejected(tmp_path):
    import run_face as run
    (tmp_path / 'astronaut.png').write_bytes(b'wrong')
    with pytest.raises(ValueError, match='Sample differs'):
        run.cases(tmp_path)
    with pytest.raises(ValueError, match='new workspace'):
        run.prepare(tmp_path, tmp_path, tmp_path, tmp_path)
    assert (tmp_path / 'astronaut.png').read_bytes() == b'wrong'


def test_face_template_preserves_properties_and_shared_receipt(tmp_path, monkeypatch):
    import run_face as run
    doc = run.template._template({})
    monkeypatch.setattr(run.template, 'TEMPLATE', 'sam.json')
    (tmp_path / run.template.TEMPLATE).write_text(json.dumps(doc), encoding='utf-8')
    face = run.face_template(tmp_path)
    assert face['Resources'] == {'FaceFunction': doc['Resources']['ClipFunction']}
    assert 'ClipFunction' not in json.dumps(face)
    assert face['Outputs']['FunctionUrl']['Value']['Fn::GetAtt'][0] == 'FaceFunctionUrl'
    assert run.local.read(tmp_path / run.template.TEMPLATE) == doc


def test_current_face_contract_is_required(tmp_path):
    import run_face as run
    paths = {'/opt/face/scope_rules.py': ROOT / 'face_policy.py',
             '/opt/face/pins.json': ROOT / 'pins.json'}
    files = [{'destination': k, 'sha256': run.artifacts.digest(p)} for k,p in paths.items()]
    files += [{'destination':'/opt/face-model/' + item['path'], 'sha256':item['sha256']}
              for item in run.PINS['files']]
    recipe = {'base_image':run.PINS['image'], 'files':files}
    target = tmp_path / run.local.SCOPE
    target.parent.mkdir()
    target.write_bytes((ROOT / 'migration_scope.json').read_bytes())
    run.check_pins(tmp_path, recipe)
    for item in files:
        before = item['sha256']
        item['sha256'] = '0'*64
        with pytest.raises(ValueError):
            run.check_pins(tmp_path, recipe)
        item['sha256'] = before
    target.write_text('{}',encoding='utf-8')
    with pytest.raises(ValueError):
        run.check_pins(tmp_path, recipe)


@pytest.mark.parametrize('bad', ['none', 'receipt', 'extra', 'missing', 'fallback', 'count'])
def test_client_requires_actual_lambda_routes(bad):
    from run_face_client import verify_routes
    requests = [{'host':'gateway', 'method':'POST', 'path':'/predict', 'status':200,
                 'request_sha256':str(i), 'response_sha256':'response'} for i in range(3)]
    data = {'requests': requests + [{**r, 'host':'retain'} for r in requests], 'results':[{}, {}, {}]}
    routes = [{**r, 'm2s_route':'migrate'} for r in requests]
    bridge = [{**r, 'm2s_lambda_bridge':str(i)} for i,r in enumerate(requests)]
    for name, status in [('only-detection',400), ('only-recognition',400), ('other-model',400),
                         ('retained-inference',200), ('outage',502)]:
        routes.append({'path':'/predict?check=' + name, 'status':status,
                       'm2s_route':'migrate' if name == 'outage' else 'retain'})
    if bad == 'receipt': bridge[0]['request_sha256'] = 'changed'
    if bad == 'extra': bridge.append(bridge[0])
    if bad == 'missing': routes.pop(0)
    if bad == 'fallback': routes[-1]['status'] = 200
    runtime = 'INVOKE RTDONE(status: success' * (2 if bad == 'count' else 3)
    args = (data, '\n'.join(map(json.dumps, routes)), '\n'.join(map(json.dumps, bridge)), runtime)
    if bad == 'none':
        verify_routes(*args)
    else:
        with pytest.raises(ValueError):
            verify_routes(*args)
