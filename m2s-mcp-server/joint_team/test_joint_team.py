"""Regression tests for the optional composition stage, independent of Docker and LLMs."""
import json
import runpy

import pytest


def cfg():
    return {'doc': {'method': 'POST', 'path': '/predict', 'field': 'entries',
                    'groups': {'clip': ['visual', 'textual'], 'facial-recognition': ['detection', 'recognition'],
                               'ocr': ['detection', 'recognition']},
                    'calls': {'encodeText': {'group': 'clip', 'slots': ['textual']},
                              'encodeImage': {'group': 'clip', 'slots': ['visual']},
                              'detectFaces': {'group': 'facial-recognition', 'slots': ['detection', 'recognition']},
                              'ocr': {'group': 'ocr', 'slots': ['detection', 'recognition']}},
                    'selected': 'detectFaces', 'dependencies': {'recognition': ['detection']}},
            'images': {'clip': 'sha256:'+'1'*64, 'face': 'sha256:'+'2'*64},
            'models': {'clip': 'ViT-B-32__openai', 'face': 'buffalo_s'}}


def test_joint_plan_preserves_dependencies_and_excludes_ocr():
    from joint_team import contract as c
    plan = c.plan(cfg())
    assert plan['calls'] == {'clip': ['encodeImage', 'encodeText'], 'face': ['detectFaces']}
    assert plan['keep'] == ['ocr']
    assert plan['default'] == 'retain'
    assert plan['dependencies'] == {'recognition': ['detection']}


@pytest.mark.parametrize('change', ['call', 'dependency', 'wire', 'image', 'unknown'])
def test_ambiguous_source_or_reused_image_is_rejected(change):
    from joint_team import contract as c
    data = cfg()
    doc = data['doc']
    if change == 'call':
        doc['calls']['encodeText']['slots'] = ['visual']
    elif change == 'dependency':
        doc['dependencies'] = {}
    elif change == 'wire':
        doc['field'] = 'other'
    elif change == 'image':
        data['images']['clip'] = data['images']['face']
    else:
        doc['calls']['unexpected'] = doc['calls']['detectFaces']
    with pytest.raises(ValueError):
        c.plan(data)


def test_generated_module_uses_generated_routes(tmp_path_factory, capsys):
    from joint_team import contract as c
    import face_policy
    tmp_path = tmp_path_factory.mktemp('jt')
    config = cfg()
    routes = c.routes(config, c.plan(config))
    entry = tmp_path/'joint_gateway.py'
    path = tmp_path/'routes.json'
    path.write_text(json.dumps(routes), encoding='utf8')
    entry.write_text(c.render(c.digest(path)), encoding='utf8')
    generated = runpy.run_path(str(entry))
    assert c.digest(entry) in capsys.readouterr().out
    clip = {'clip': {'textual': {'modelName': 'ViT-B-32__openai'}}}
    slot = {'modelName': 'buffalo_s'}
    pair = {'facial-recognition': {'detection': slot, 'recognition': slot}}
    for value, target in [(clip, 'clip'), (pair, 'face'), ({**clip, **pair}, 'retain'),
                          ({'clip': {'textual': slot}}, 'retain'), ({'ocr': {}}, 'retain'),
                          ({'facial-recognition': {'detection': slot}}, 'retain')]:
        assert generated['choose'](face_policy, c.clip_scope(), config['models']['clip'],
                                   'POST', '/predict', {'entries': json.dumps(value)}) == target
    routes['default'] = 'clip'
    path.write_text(json.dumps(routes), encoding='utf8')
    with pytest.raises(ValueError):
        runpy.run_path(str(entry))


@pytest.mark.parametrize('change', ['default', 'models', 'targets', 'path'])
def test_wrong_route_contract_cannot_be_compiled(change):
    from joint_team import contract as c
    data = cfg()
    p = c.plan(data)
    routes = c.routes(data, p)
    routes[change] = 'unexpected'
    with pytest.raises(ValueError):
        c.validate_routes(data, p, routes)


def test_actual_gateway_receipt_must_match_both_files():
    from joint_team import contract as c
    line = json.dumps({'joint_entry': 'a', 'routes': 'b'})
    c.check_boot(line, 'a', 'b')
    for content in ('', line + '\n' + line, line.replace('"a"', '"old"'), line.replace('"b"', '"old"')):
        with pytest.raises(ValueError):
            c.check_boot(content, 'a', 'b')


def test_failed_responses_cannot_be_called_success():
    from joint_team import contract as c
    checks = [{'phase': 'normal', 'id': 'image', 'route': 'clip', 'status': 200}]*17
    with pytest.raises(ValueError):
        c.audit_rows(checks)


def test_permissions_and_dependencies():
    from joint_team import runner as r
    template = r.tasks()
    assert [t.id for t in template.tasks] == ['JOINT-P1', 'JOINT-I1', 'JOINT-BUILD',
                                             'JOINT-VERIFY', 'JOINT-R1', 'JOINT-DONE']
    for previous, current in zip(template.tasks, template.tasks[1:]):
        assert current.deps == (previous.id,)
    for spec in template.tasks:
        if spec.runner == 'agent':
            assert len(spec.scope) == 2
            assert all(not p.startswith(('coord/', 'verification/')) for p in spec.scope)


def test_disabled_cloud_and_offline_only(monkeypatch):
    from joint_team import runner as r
    monkeypatch.setenv('M2S_AWS', '1')
    with pytest.raises(ValueError):
        r.offline()
    monkeypatch.setenv('M2S_AWS', '0')
    assert r.offline() == 'offline-generator'
