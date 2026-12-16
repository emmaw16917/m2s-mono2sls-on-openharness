"""Only exercise behavior introduced by the two-target local example."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT.parent/'immich-clip-local'), str(ROOT.parent/'immich-face-local'),
                str(ROOT.parents[1]/'m2s-mcp-server')]
import face_policy
import local_hybrid_judge as local

CLIP = local.read(ROOT.parent/'immich-clip-local/migration_scope.json')
MODEL = 'ViT-B-32__openai'
SLOT = {'modelName': MODEL}
FACE = {'modelName': 'buffalo_s'}
PAIR = {'facial-recognition': {'detection': FACE, 'recognition': FACE}}


@pytest.mark.parametrize('entries, expected', [
    ({'clip': {'visual': SLOT}}, 'clip'),
    ({'clip': {'textual': SLOT, 'visual': None}}, 'clip'),
    ({'clip': {'visual': {'modelName': 'immich-app/' + MODEL}}}, 'clip'),
    (PAIR, 'face'),
    ({'facial-recognition': {'detection': FACE}}, 'retain'),
    ({'facial-recognition': {'recognition': FACE}}, 'retain'),
    ({'facial-recognition': {'detection': FACE, 'recognition': SLOT}}, 'retain'),
    ({'clip': {'visual': FACE}}, 'retain'),
    ({'clip': {'visual': SLOT}, **PAIR}, 'retain'),
    ({'clip': {'textual': SLOT}, 'ocr': {}}, 'retain'),
    ({'ocr': {'detection': FACE}}, 'retain'),
    ({'unknown': {}}, 'retain'),
    ({'clip': {'visual': None}}, 'retain'),
    ('{"clip": {}, "clip":{"textual":{"modelName":"ViT-B-32__openai"}}}', 'retain'),
    ('{', 'retain'),
])
def test_select(entries, expected):
    from joint_gateway import choose
    raw = entries if isinstance(entries, str) else json.dumps(entries)
    assert choose(face_policy, CLIP, MODEL, 'POST', '/predict', {'entries': raw}) == expected


@pytest.mark.parametrize('method, path, fields', [
    ('POST', '/predict', None),
    ('GET', '/predict', {'entries': json.dumps(PAIR)}),
    ('POST', '/other', {'entries': json.dumps(PAIR)}),
])
def test_only_predict_can_move(method, path, fields):
    from joint_gateway import choose
    assert choose(face_policy, CLIP, MODEL, method, path, fields) == 'retain'


def test_equal_http_results_do_not_hide_wrong_routing():
    from run_joint import verify_routes
    request = {'method': 'POST', 'path': '/predict?joint=test', 'body_b64': ''}
    response = {'status': 200, 'body_b64': ''}
    event = {'m2s_route': 'face', 'method': 'POST', 'path': request['path'],
             'request_sha256': local.sha(b''), 'response_sha256': local.sha(b''), 'status': 200}
    receipt = 'INFO: test - "POST /predict?joint=test HTTP/1.1" 200 OK'
    logs = {'clip': '', 'retain': '', 'face': receipt}
    verify_routes('face', request, response, [event], logs)
    for bad in [dict(logs, face=''), dict(logs, clip=receipt), dict(logs, face='', retain=receipt)]:
        with pytest.raises(ValueError):
            verify_routes('face', request, response, [event], bad)
    with pytest.raises(ValueError):
        verify_routes('face', request, response, [event, event], logs)
    with pytest.raises(ValueError):
        verify_routes('face', request, response, [dict(event, request_sha256='changed')], logs)
    with pytest.raises(ValueError):
        verify_routes('face', request, response, [dict(event, m2s_route='clip')], logs)


def test_outage_must_not_fall_back():
    from run_joint import verify_routes
    request = {'method': 'POST', 'path': '/predict?joint=down', 'body_b64': ''}
    response = {'status': 502, 'body_b64': ''}
    event = {'m2s_route': 'clip', 'method': 'POST', 'path': request['path'],
             'request_sha256': local.sha(b''), 'response_sha256': local.sha(b''), 'status': 502}
    logs = {'clip': '', 'face': '', 'retain': ''}
    verify_routes('clip', request, response, [event], logs, down=True)
    with pytest.raises(ValueError):
        verify_routes('clip', request, response, [event],
                      dict(logs, retain='"POST /predict?joint=down HTTP/1.1" 200 OK'), down=True)
    with pytest.raises(ValueError):
        verify_routes('clip', request, dict(response, status=200), [dict(event, status=200)], logs, down=True)


def test_joint_response_requires_both_correct_outputs():
    from run_joint import compare_mixed
    shape = {'imageWidth': 10, 'imageHeight': 10}
    vector = json.dumps([1.] * 512)
    detection = {'boundingBox': {'x1': 1, 'y1': 1, 'x2': 8, 'y2': 8},
                 'embedding': vector, 'score': .8}
    clip = dict(shape, clip=vector)
    face = {**shape, 'facial-recognition': [detection]}
    combined = {**clip, **face}
    assert compare_mixed(combined, clip, face)['clip_max_abs_diff'] == 0
    for broken in [face, clip, dict(combined, clip=json.dumps([2.] * 512)),
                   {**combined, 'facial-recognition': [dict(detection, score=.9)]},
                   dict(combined, imageWidth=9), dict(combined, clip='[1]')]:
        with pytest.raises(ValueError):
            compare_mixed(broken, clip, face)


def test_old_or_incomplete_workspace_rejected_before_docker(tmp_path):
    from run_joint import accepted
    (tmp_path/'verification').mkdir()
    result = tmp_path/'verification/clip_team_result.json'
    for data in ({'status': 'STALLED'}, {'status': 'LOCAL_PASS', 'real_agent_run': False}):
        result.write_text(json.dumps(data), encoding='utf-8')
        with pytest.raises(ValueError):
            accepted(tmp_path, 'clip')


def test_both_outages_exercise_other_backend_and_retained_requests():
    from run_joint import phases
    items = {'image': ('clip', {'path': '/predict?img=1'}),
             'text': ('clip', {'path': '/predict?text=1'}),
             'person': ('face', {'path': '/predict?face=1'}),
             'mixed': ('retain', {'path': '/predict?mix=1'})}
    result = phases(items)
    assert [row['route'] for row in result['normal'][:2]] == ['clip', 'face']
    assert set(result) == {'normal', 'clip', 'face'}
    paths = set()
    for phase, rows in result.items():
        assert {row['route'] for row in rows} == {'clip', 'face', 'retain'}
        for row in rows:
            assert row['down'] == (row['route'] == phase)
            path = row['request']['path']
            assert path not in paths and path.count('?') == 1
            paths.add(path)
