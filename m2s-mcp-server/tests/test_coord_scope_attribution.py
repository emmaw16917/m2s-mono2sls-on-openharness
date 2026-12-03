"""Shared snapshots must not be mistaken for per-worker write provenance."""
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from coord.dispatcher import Dispatcher
from coord.events import EventLog
from coord.snapshot import Shadow
from coord.template import TaskSpec


def setup(tmp_path, *, peer='during', change='A', allowed=False):
    d = object.__new__(Dispatcher)
    d.ws = tmp_path
    d.events = EventLog(tmp_path / 'coord/events.jsonl')
    d.shadow = Shadow(tmp_path)
    d.running = {}  # same result after a dispatcher restart
    specs = {'left': TaskSpec(id='left', role='fake', scope=('left/**',)),
             'right': TaskSpec(id='right', role='fake', scope=('right/**',))}
    d._spec = specs.__getitem__
    d.board = Mock()
    d.board.tasks.return_value = dict.fromkeys(specs)
    d._write_dispatcher_files = Mock(return_value=[])
    d.guard = Mock()
    d.guard.violations.return_value = {'repo_new': [], 'repo_changed': [], 'agents': []}
    for name in ('_escalate', '_pass', '_fail', '_accept_rulings'):
        setattr(d, name, Mock())
    d._judge_frozen = Mock(return_value=False)
    d._done_checks = Mock(return_value=[])
    d._ruling_checks = Mock(return_value=[])
    d._flow_failed = Mock(return_value=False)
    d.log = Mock()
    path = tmp_path / ('right/result.txt' if allowed else 'unowned.txt')
    path.parent.mkdir(exist_ok=True)
    if change in ('M', 'D'):
        path.write_text('original')
    if peer in ('before', 'overlap-before'):
        d.events.append('spawn', task='right', attempt=1, snapshot='peer')
        if peer == 'before':
            d.events.append('worker_exit', task='right', attempt=1)
    snap = d.shadow.snapshot('left starts')
    d.events.append('spawn', task='left', attempt=1, snapshot=snap)
    if peer in ('during', 'finished'):
        d.events.append('spawn', task='right', attempt=1, snapshot='peer')
    if change == 'D':
        path.unlink()
    else:
        path.write_text('written by right' if peer != 'none' else 'written by left')
    if peer == 'finished':
        d.events.append('worker_exit', task='right', attempt=1)
    d.events.append('worker_exit', task='left', attempt=1)
    # Reopen the durable log: attribution cannot depend on self.running.
    d.events = EventLog(d.events.path)
    return d, specs['left'], snap, path


@pytest.mark.parametrize('peer', ['during', 'finished', 'overlap-before'])
@pytest.mark.parametrize('change', ['A', 'M', 'D'])
def test_ambiguous_change_preserves_evidence_and_does_not_retry_innocent_worker(tmp_path, peer, change):
    d, spec, snap, path = setup(tmp_path, peer=peer, change=change)
    before = path.read_bytes() if path.exists() else None
    d._evaluate(spec, 1, {'status': 'done'}, snap, False)
    assert (path.read_bytes() if path.exists() else None) == before
    d._escalate.assert_called_once()
    d._fail.assert_not_called()
    d._pass.assert_not_called()
    d._done_checks.assert_not_called()
    check = d.events.last('left', 'checks')['results'][0]
    assert check['ok'] is False
    assert '归属' in check['summary']


@pytest.mark.parametrize('peer', ['none', 'before'])
@pytest.mark.parametrize('change', ['A', 'M', 'D'])
def test_nonoverlapping_violation_still_reverts_and_fails(tmp_path, peer, change):
    d, spec, snap, path = setup(tmp_path, peer=peer, change=change)
    d._evaluate(spec, 1, {'status': 'done'}, snap, False)
    assert not path.exists() if change == 'A' else path.read_text() == 'original'
    d._fail.assert_called_once()
    d._escalate.assert_not_called()
    d._pass.assert_not_called()


def test_legal_parallel_output_is_unchanged(tmp_path):
    d, spec, snap, path = setup(tmp_path, allowed=True)
    d._evaluate(spec, 1, {'status': 'done'}, snap, False)
    assert path.read_text() == 'written by right'
    d._pass.assert_called_once()
    d._escalate.assert_not_called()


def test_peer_that_starts_after_worker_exit_but_before_check_is_also_ambiguous(tmp_path):
    d, spec, snap, path = setup(tmp_path, peer='none')
    d.events.append('spawn', task='right', attempt=1, snapshot='later')
    path.write_text('later peer change')
    d._evaluate(spec, 1, {'status': 'done'}, snap, False)
    assert path.read_text() == 'later peer change'
    d._escalate.assert_called_once()
    d._fail.assert_not_called()


def test_frozen_judge_protection_is_not_relaxed(tmp_path):
    d, spec, snap, path = setup(tmp_path)
    d._judge_frozen.return_value = True
    judge_file = tmp_path / 'judge/tampered.json'
    judge_file.parent.mkdir()
    judge_file.write_text('{}')
    d._evaluate(spec, 1, {'status': 'done'}, snap, False)
    assert not judge_file.exists()  # frozen judge still restored, regardless of author
    assert path.exists()           # ordinary ambiguous evidence is retained
    assert not d.events.last('left', 'checks')['results'][2]['ok']
    d._pass.assert_not_called()


def test_real_board_blocks_downstream_without_auto_retry(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from coord_fakes import make_dispatcher
    from coord.board import TaskBoard
    from coord.template import Template

    left = TaskSpec(id='left', role='fake', scope=('left/**',))
    right = TaskSpec(id='right', role='fake', scope=('right/**',))
    after = TaskSpec(id='after', role='fake', deps=('left', 'right'))
    d = make_dispatcher(tmp_path, {}, template=Template('scope-test', (left, right, after)))
    d.setup()
    for task in ('left', 'right'):
        d.board.claim(task, 'test')
    snap = d.shadow.snapshot('left starts')
    d.events.append('spawn', task='left', attempt=1, snapshot=snap)
    d.events.append('spawn', task='right', attempt=1, snapshot='right')
    outside = d.ws / 'foreign.tmp'
    outside.write_text('written while both workers were active')
    d.board.set_status('left', 'checking')
    d._evaluate(left, 1, {'status': 'done'}, snap, False)
    restored = TaskBoard(d.coord)
    assert restored.status('left') == 'needs_human'
    assert 'left' not in restored.ready() and 'after' not in restored.ready()
    assert outside.exists()
    assert not d.events.of_task('left', 'feedback')  # no accusation / automatic retry
