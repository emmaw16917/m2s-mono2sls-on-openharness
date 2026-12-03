"""J3/J2 must find the existing shared case owner after J1 expansion."""
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from coord.dispatcher import Dispatcher
from coord.events import EventLog
from coord.template import load_template


def dispatcher(tmp_path, shared=True):
    d = object.__new__(Dispatcher)
    d.ws = tmp_path
    d.template = load_template('v2-split')
    d.board = Mock()
    d.board.tasks.return_value = {'J1-shared': {}} if shared else {}
    d.board.status.return_value = 'closed'
    d.events = EventLog(tmp_path/'coord/events.jsonl')
    d._downstream = Mock(return_value=['J2', 'RC', 'J3', 'J4'])
    d._next_tasks = Mock(return_value=['J4'])
    d._request_rework = Mock()
    d._human_gate = Mock()
    d.log = Mock()
    return d


def test_j1_lookup_uses_existing_shared_child(tmp_path):
    d = dispatcher(tmp_path)
    assert d._task_by(mode='J1', upstream_of='J3') == 'J1-shared'
    assert d._task_by(mode='J1', upstream_of='J2') == 'J1-shared'
    d._downstream.return_value = []
    assert d._task_by(mode='J1', upstream_of='J3') is None


def test_unsplit_j1_lookup_is_unchanged(tmp_path):
    d = dispatcher(tmp_path)
    d.template = load_template('v2')
    assert d._task_by(mode='J1', upstream_of='J3') == 'J1'
    d._downstream.assert_not_called()


@pytest.mark.parametrize('classification', ['case_error', 'fact_error'])
def test_j3_routes_predicted_corrections_to_shared_case_owner(tmp_path, classification):
    d = dispatcher(tmp_path)
    jd = tmp_path/'judge'
    jd.mkdir()
    (jd/'reconcile.json').write_text(json.dumps({'differences': [
        {'id':'case/step/status', 'case':'case', 'check':'status', 'predicted':201, 'actual':200}]}))
    (jd/'reconcile_classes.json').write_text(json.dumps({
        'case/step/status':{'class':classification, 'reason':'source-backed correction'}}))
    d._fact_targets = lambda items: {'F2-books':items} if items else {}
    d._after_j3('J3')
    targets = [call.args[0] for call in d._request_rework.call_args_list]
    assert 'J1-shared' in targets
    assert ('F2-books' in targets) == (classification == 'fact_error')
    assert 'G2' not in targets
    d._human_gate.assert_not_called()


def test_missing_shared_child_still_requires_human(tmp_path):
    d = dispatcher(tmp_path, shared=False)
    jd = tmp_path/'judge'
    jd.mkdir()
    (jd/'reconcile.json').write_text(json.dumps({'differences': [{'id':'x', 'case':'c'}]}))
    (jd/'reconcile_classes.json').write_text(json.dumps({'x':{'class':'case_error','reason':'bad assertion'}}))
    d._after_j3('J3')
    d._human_gate.assert_called_once()
    d._request_rework.assert_not_called()
