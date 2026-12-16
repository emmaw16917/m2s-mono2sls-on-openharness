"""Application-level checks only. No requests to Docker, Immich or a paid provider."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))


def test_search_requires_expected_first_item():
    import app_client as api
    result = {'assets': {'items': [{'id': 'cat'}, {'id': 'coffee'}]}}
    assert api.top(result, 'cat') == 'cat'
    for response in (result, {'assets': {'items': []}}):
        with pytest.raises(ValueError):
            api.top(response, 'coffee')


def test_queues_must_be_complete_and_no_failures():
    import app_client as api
    jobs = [{'name': name, 'isPaused': False,
             'statistics': {'active': 0, 'waiting': 0, 'delayed': 0, 'failed': 0, 'completed': 3}}
            for name in ('thumbnailGeneration', 'metadataExtraction', 'faceDetection',
                         'facialRecognition', 'smartSearch')]
    assert api.queues_idle(jobs)
    with pytest.raises(ValueError):
        api.queues_idle(jobs[:-1])
    jobs[0]['statistics']['waiting'] = 1
    assert not api.queues_idle(jobs)
    jobs[0]['statistics']['failed'] = 1
    with pytest.raises(ValueError):
        api.queues_idle(jobs)


def test_person_must_belong_to_correct_asset():
    import app_client as api
    record = {'imageWidth': 500, 'imageHeight': 500, 'boundingBoxX1': 15, 'boundingBoxX2': 50,
              'boundingBoxY1': 20, 'boundingBoxY2': 70, 'person': {'id': 'p'}}
    result = {'astronaut': [record], 'coffee': [], 'cat': []}
    assert api.person_id(result, ['p']) == 'p'
    for other in [dict(result, astronaut=[]), dict(result, cat=[record]),
                  dict(result, astronaut=[dict(record, person=None)]),
                  dict(result, astronaut=[dict(record, boundingBoxX2=9)])]:
        with pytest.raises(ValueError):
            api.person_id(other, ['p'])
    with pytest.raises(ValueError):
        api.person_id(result, ['different'])


def test_effective_config_must_use_only_the_generated_gateway():
    import app_client as api
    cfg = {'enabled': True, 'urls': ['http://gateway:3004'], 'ocr': {'enabled': False},
           'clip': {'modelName': 'ViT-B-32__openai', 'enabled': True},
           'facialRecognition': {'enabled': True, 'modelName': 'buffalo_s', 'minFaces': 1, 'minScore': .7}}
    api.verify_config(cfg)
    for bad in [dict(cfg, urls=['http://gateway:3004', 'http://retain:3003']),
                dict(cfg, clip={'enabled': False}), dict(cfg, facialRecognition={'modelName': 'buffalo_l'})]:
        with pytest.raises(ValueError):
            api.verify_config(bad)


def logs():
    rows = [json.dumps({'joint_entry': 'entry', 'routes': 'routes'})]
    outputs = {'clip': '', 'face': '', 'retain': ''}
    for n, name in enumerate(['clip', 'face', 'clip', 'face', 'clip', 'face', 'clip', 'clip', 'clip']):
        rows.append(json.dumps({'m2s_route': name, 'method': 'POST', 'path': '/predict',
                                'request_sha256': f'{n:064x}', 'response_sha256': f'{n+10:064x}',
                                'status': 200}))
        outputs[name] += 'INFO: a - "POST /predict HTTP/1.1" 200 OK' + '\n'
    outputs['gateway'] = '\n'.join(rows)
    return outputs


@pytest.mark.parametrize('change', ['old-entry', 'old-routes', 'wrong-backend', 'lost', 'extra', '502'])
def test_receipts_require_full_round_trip(change):
    from run_app import receipts
    actual = logs()
    counts = receipts(actual, 'entry', 'routes')
    assert counts == {'clip': 6, 'face': 3, 'retain': 0}
    if change == 'old-entry':
        actual['gateway'] = actual['gateway'].replace('"entry"', '"old"')
    elif change == 'old-routes':
        actual['gateway'] = actual['gateway'].replace('"routes"', '"old"')
    elif change == 'wrong-backend':
        actual['retain'], actual['clip'] = actual['clip'], ''
    elif change == 'lost':
        actual['face'] = ''
    elif change == 'extra':
        actual['face'] *= 2
    else:
        actual['gateway'] = actual['gateway'].replace('"status": 200', '"status": 502', 1)
    with pytest.raises(ValueError):
        receipts(actual, 'entry', 'routes')


@pytest.mark.parametrize('key', ['clip', 'faces', 'embeddings', 'thumbs', 'previews'])
def test_no_pass_on_partial_database(key):
    from run_app import check_database
    valid = {'assets': 3, 'clip': 3, 'faces': 1, 'embeddings': 1, 'thumbs': 3, 'previews': 3}
    check_database(valid)
    with pytest.raises(ValueError):
        check_database({**valid, key: 0})


def test_geodata_startup_pause_waits_for_resume_but_failures_still_stop():
    import app_client as api
    rows = [{'name': name, 'isPaused': name == 'metadataExtraction',
             'statistics': {'active': 0, 'waiting': 0, 'delayed': 0, 'failed': 0}}
            for name in api.QUEUES]
    assert not api.queues_idle(rows)
    metadata = next(row for row in rows if row['name'] == 'metadataExtraction')
    metadata['isPaused'] = False
    assert api.queues_idle(rows)
    metadata['isPaused'] = True
    metadata['statistics']['failed'] = 1
    with pytest.raises(ValueError):
        api.queues_idle(rows)


def test_single_person_visibility_is_read_back_from_test_user():
    from app_client import Immich

    class LocalAPI(Immich):
        def __init__(self, saved):
            self.minimum = 3
            self.saved = saved

        def request(self, path, data=None, *, method='GET'):
            assert path == '/api/users/me/preferences'
            if method == 'PUT':
                assert data == {'people': {'minimumFaces': 1}}
                if self.saved:
                    self.minimum = 1
                return {'people': {'minimumFaces': 1}}
            return {'people': {'minimumFaces': self.minimum}}

    assert LocalAPI(True).single_person() == {'before': 3, 'after': 1}
    with pytest.raises(ValueError):
        LocalAPI(False).single_person()
