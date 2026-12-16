"""Local tests only. No OpenHarness process or network calls."""
import json
from pathlib import Path

import pytest


@pytest.mark.parametrize('allow,budget,aws', [(False, 100000, '0'), (True, 0, '0'),
                                               (True, -4, '0'), (True, 100000, '1')])
def test_guard(allow, budget, aws, monkeypatch):
    from joint_team import agent_runner as r
    monkeypatch.setenv('M2S_AWS', aws)
    with pytest.raises(ValueError):
        r.authorize(allow, budget)


def test_budget_counts_across_all_roles_and_reserves_next_turn(tmp_path_factory):
    from joint_team import agent_runner as r
    ws = tmp_path_factory.mktemp('jw')
    for name in ('JOINT-P1', 'JOINT-I1'):
        folder = ws/'coord/run'/(name+'-a1')
        folder.mkdir(parents=True)
        (folder/'stream.jsonl').write_text(json.dumps({'type': 'assistant_complete',
            'usage': {'input_tokens': 23000, 'output_tokens': 1000}})+'\n', encoding='utf8')
    assert r.account(ws, 300000) == 48000
    with pytest.raises(ValueError):
        r.account(ws, 90000)


@pytest.mark.parametrize('event', [
    {'type': 'tool_started', 'tool_name': 'bash'},
    {'type': 'tool_completed', 'is_error': True},
    {'type': 'api_error'}, {'type': 'error'},
    {'type': 'assistant_complete', 'usage': {'input_tokens': -1}},
])
def test_bad_worker_signals_stop_before_next_launch(tmp_path_factory, event):
    from joint_team import agent_runner as r
    path = tmp_path_factory.mktemp('je')/'s'
    path.write_text(json.dumps(event)+'\n', encoding='utf8')
    with pytest.raises(ValueError):
        r.trace(path)


def test_model_writes_are_required_and_bound_to_files(tmp_path_factory):
    from joint_team import agent_runner as r
    root = tmp_path_factory.mktemp('jf')
    files = [root/'plan', root/'stage']
    for p in files:
        p.write_text('{"a":1}', encoding='utf8')
    rows = [{'type': 'assistant_complete', 'usage': {'input_tokens': 900, 'output_tokens': 70}}]
    for p in files:
        rows.extend([{'type': 'tool_started', 'tool_name': 'write_file',
                      'tool_input': {'path': str(p), 'content': '{"a":1}'}},
                     {'type': 'tool_completed', 'tool_name': 'write_file', 'is_error': False}])
    rows.extend([{'type': 'tool_started', 'tool_name': 'mcp__m2s-server__submit_task'},
                 {'type': 'tool_completed', 'tool_name': 'mcp__m2s-server__submit_task', 'is_error': False}])
    path = root/'stream'
    path.write_text(''.join(json.dumps(x)+'\n' for x in rows), encoding='utf8')
    assert r.trace(path, files)['tokens'] == 970
    files[0].write_text('{"a":2}', encoding='utf8')
    with pytest.raises(ValueError):
        r.trace(path, files)
    path.write_text(json.dumps(rows[0])+'\n', encoding='utf8')
    with pytest.raises(ValueError):
        r.trace(path, files)


def test_planner_must_derive_valid_calls_and_explain_them():
    from joint_team import agent_contract as a
    reference = {'calls': {'clip': ['encodeImage', 'encodeText'], 'face': ['detectFaces']},
                 'keep': ['ocr'], 'default': 'retain', 'mixed': 'retain',
                 'dependencies': {'recognition': ['detection']}, 'evidence': {'main': 'frozen'}}
    proposed = {k:v for k,v in reference.items() if k != 'evidence'}
    proposed['reason'] = 'Recognition needs the output of detection in the same request.'
    assert a.normalize(proposed, reference) == reference
    for change in ({'reason': ''}, {'keep': []}, {'dependencies': {}}, {'default': 'clip'},
                   {'mixed': 'face'}, {'calls': {'clip': ['encodeText']}}):
        with pytest.raises(ValueError):
            a.normalize({**proposed, **change}, reference)


def test_review_bound_to_current_evidence():
    from joint_team import agent_contract as a
    receipt = {'token': 'new', 'validation_sha256': 'digest', 'requests': 17}
    review = {**receipt, 'decision': 'accept', 'issues': [], 'reason': 'Two outages isolated, errors expected.'}
    a.validate_review(review, receipt)
    for delta in ({'token':'old'}, {'issues':['wrong target']}, {'requests':16},
                  {'validation_sha256': 'wrong'}, {'decision':'reject'}):
        with pytest.raises(ValueError):
            a.validate_review({**review, **delta}, receipt)


def test_runtime_scope():
    from joint_team import agent_runner as r
    from coord import workers
    template = r.template()
    assert template.name != 'immich-joint-team-v1'
    assert [s.id for s in template.tasks if s.runner == 'agent'] == list(r.ROLES)
    for name in r.ROLES:
        spec = template.get(name)
        assert len(spec.scope) == 2 and spec.mode == 'local-image-shared'
        assert all(not p.startswith(('coord/', 'verification/', 'candidate/verification/'))
                   and not p.endswith('.py') for p in spec.scope)
        assert spec.timeout_min <= 15 and spec.max_turns <= 10
    assert template.get('JOINT-I1').scope[0] == 'candidate/output/joint/routes.json'
    assert template.get('JOINT-R1').deps == ('JOINT-VERIFY',)
    assert workers.INLINE_PROMPT_LIMIT > 0
