"""A review may continue only on ok or an actually executed upstream rework."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from coord.dispatcher import Dispatcher
from coord.template import load_template


def review(decision, *, timed_out=False, budget=True):
    d = object.__new__(Dispatcher)
    d.template = load_template('v2-split')
    d.board = Mock()
    d.board.tasks.return_value = {
        'J1-shared': {}, 'J2': {}, 'RC': {}, 'J3': {}, 'J4': {},
        'J5': {}, 'J5C': {}, 'J6': {}, 'A1': {}, 'I1-domain': {}, 'I1-shared': {},
    }
    edges = {'J1-shared': ['J2'], 'J2': ['RC'], 'RC': ['J3'], 'J3': ['J4'],
             'J4': ['J5'], 'J5': ['J5C'], 'J5C': ['J6'],
             'J6': ['I1-domain', 'I1-shared'], 'A1': ['I1-domain', 'I1-shared']}
    d.board.dependents.side_effect = lambda t: edges.get(t, [])
    d._accept_rulings = Mock()
    d._rework_budget_ok = Mock(return_value=budget)
    d._request_rework = Mock()
    d._human_gate = Mock()
    d.cases = SimpleNamespace(record=Mock())
    case = SimpleNamespace(case_id='review-test', task_id='J6', kind='review',
                           decision=lambda: decision)
    d._on_handler_exit(SimpleNamespace(meta={'case': case}), timed_out)
    return d


@pytest.mark.parametrize('decision', [
    None, {}, [], 'malformed', {'action': 'unknown'}, {'action': 'retry'},
    {'action': 'reroute'}, {'action': 'reroute', 'target': 'missing'},
    {'action': 'reroute', 'target': 'J6'},
    {'action': 'reroute', 'target': 'I1-domain'},
    {'action': 'reroute', 'target': 'A1'},  # parallel branch, not an upstream task
    {'action': 'reroute', 'target': 'J1'},  # split family, not a real board task
    {'action': 'reroute', 'target': ['J4']},
])
def test_unexecutable_review_blocks_instead_of_continuing(decision):
    d = review(decision)
    d._request_rework.assert_not_called()
    d._human_gate.assert_called_once()
    gate, reason, blocks = d._human_gate.call_args.args
    assert gate == 'HUMAN_J6' and reason
    assert set(blocks) == {'I1-domain', 'I1-shared'}
    assert '按继续处理' not in d.cases.record.call_args.args[2]


@pytest.mark.parametrize('action', ['ok', 'reroute'])
def test_timed_out_review_cannot_use_a_written_decision(action):
    d = review({'action': action, 'target': 'J4'}, timed_out=True)
    d._human_gate.assert_called_once()
    d._request_rework.assert_not_called()
    d._accept_rulings.assert_not_called()


def test_exhausted_rework_budget_blocks_review():
    d = review({'action': 'reroute', 'target': 'J4'}, budget=False)
    d._human_gate.assert_called_once()
    assert '次数' in d._human_gate.call_args.args[1]
    d._request_rework.assert_not_called()


@pytest.mark.parametrize('target', ['J4', 'J1-shared'])
def test_upstream_rework_uses_actual_board_including_expanded_tasks(target):
    d = review({'action': 'reroute', 'target': target, 'feedback': 'repair assertions'})
    d._request_rework.assert_called_once_with(
        target, 'repair assertions', reason='handler', by='review-test')
    d._human_gate.assert_not_called()


def test_explicit_ok_still_continues():
    d = review({'action': 'ok'})
    d._human_gate.assert_not_called()
    d._request_rework.assert_not_called()
    assert d.cases.record.call_args.args[2] == '继续'


def test_explicit_escalation_preserves_the_reason():
    d = review({'action': 'escalate', 'rationale': 'a behavior decision is required'})
    d._human_gate.assert_called_once()
    assert 'a behavior decision is required' in d._human_gate.call_args.args[1]
