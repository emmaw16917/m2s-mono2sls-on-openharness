"""Opt-in offline M2S team for composing two accepted Immich ML targets."""
import argparse
import json
import os
from pathlib import Path
import sys

from coord.checks import CheckResult
from coord.dispatcher import Dispatcher
from coord.events import EventLog
from coord.template import TaskSpec, Template
from coord.workers import CommandLauncher
from joint_team import contract as c

NAME = 'immich-joint-team-v1'
ERRORS = (OSError, ValueError, KeyError, RuntimeError, TypeError, SyntaxError, AttributeError)
GATES = {'joint_plan': c.check_plan, 'joint_routes': c.check_routes, 'joint_entry': c.check_entry,
         'joint_validation': c.check_validation, 'joint_review': c.check_review}


def offline():
    c.require(os.environ.get('M2S_AWS', '0').lower() in ('0', 'false', 'no'), 'Disable AWS first')
    return 'offline-generator'


def tasks():
    def worker(name, role, output, gate, dep=None):
        return TaskSpec(name, role=role, mode='local-image-shared', check=(gate,),
                        scope=(output, f'storage/stage_reports/{name}.json'), timeout_min=3,
                        deps=(dep,) if dep else ())
    return Template(NAME, (
        worker('JOINT-P1', 'm2s-architect', c.PLAN, 'joint_plan'),
        worker('JOINT-I1', 'm2s-code-developer', c.ROUTES, 'joint_routes', 'JOINT-P1'),
        TaskSpec('JOINT-BUILD', runner='dispatcher', action='joint_build', deps=('JOINT-I1',),
                 scope=(c.ENTRY,), check=('joint_entry',)),
        TaskSpec('JOINT-VERIFY', runner='dispatcher', action='joint_verify', deps=('JOINT-BUILD',),
                 scope=(c.VALID, 'verification/joint-runs/**'), check=('joint_validation',)),
        worker('JOINT-R1', 'm2s-verifier', c.REVIEW, 'joint_review', 'JOINT-VERIFY'),
        TaskSpec('JOINT-DONE', runner='dispatcher', action='joint_finish', deps=('JOINT-R1',),
                 scope=(c.RESULT,)),
    ), max_attempts=1, max_rework_rounds=1)


def gate(name, fn):
    def check(ws):
        try:
            fn(ws)
            return CheckResult(name, True, name + ' passed')
        except ERRORS as exc:
            return CheckResult(name, False, str(exc), relay=str(exc), detail={'escalate': True})
    return check


def result(ws):
    c.check_review(ws)
    valid = c.read(ws/c.VALID)
    return {'status': 'LOCAL_PASS', 'requests': len(valid['checks']),
            'run': valid['run'], 'images': valid['images'], 'binding': valid['binding'],
            'validation_sha256': c.digest(ws/c.VALID), 'review_sha256': c.digest(ws/c.REVIEW), **c.LIMITS}


def check(ws):
    saved = c.read(c.owned(ws, c.RESULT))
    c.require(saved.get('status') == 'LOCAL_PASS' and saved == result(ws), 'Missing or stale joint result')
    events = EventLog(ws/'coord/events.jsonl')
    for spec in tasks().tasks:
        status = events.last(spec.id, 'status')
        c.require(status and status['to'] == 'closed' and events.last(
            spec.id, 'spawn' if spec.runner == 'agent' else 'action_start'), 'Missing completion: ' + spec.id)
    return saved


class JointDispatcher(Dispatcher):
    def __init__(self, ws):
        offline()
        cfg = c.config(ws)
        actions = {'joint_build': c.build, 'joint_verify': c.verify, 'joint_finish': c.check_review}
        launcher = CommandLauncher([sys.executable, '-B', str(Path(__file__).with_name('worker.py'))])
        super().__init__(ws, monolith=Path(cfg['source'])/'machine-learning', template=tasks(),
                         launcher=launcher, checks={k: gate(k, f) for k, f in GATES.items()},
                         actions={k: (lambda spec, fn=gate(k, f): fn(ws)) for k, f in actions.items()},
                         max_workers=1, poll_s=.35, handler=False, phase_review=False,
                         role_prompts=lambda role: 'Offline joint composition: ' + role)

    def setup(self):
        super().setup()
        for spec in self.template.tasks:
            if self.board.status(spec.id) == 'closed':
                for name in spec.check:
                    GATES[name](self.ws)
        c.write(self.ws/c.RESULT, {'status': 'RUNNING', **c.LIMITS})

    def _finish(self, outcome):
        saved = result(self.ws) if outcome == 'done' else {'status': outcome.upper(), **c.LIMITS}
        code = super()._finish(outcome)
        c.write(self.ws/c.RESULT, saved)
        if outcome == 'done':
            check(self.ws)
        return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('prepare', 'run', 'check'):
        cmd = sub.add_parser(action)
        cmd.add_argument('--workspace', type=Path, required=True)
        if action == 'prepare':
            cmd.add_argument('--clip', type=Path, required=True)
            cmd.add_argument('--face', type=Path, required=True)
    args = parser.parse_args()
    try:
        offline()
        os.environ.update(M2S_AWS='0', M2S_MAIL='0', AWS_EC2_METADATA_DISABLED='true')
        ws = args.workspace.absolute()
        if args.action == 'prepare':
            info = c.prepare(ws, args.clip, args.face)
        elif args.action == 'run' and c.read(c.owned(ws, c.RESULT)).get('status') != 'LOCAL_PASS':
            return JointDispatcher(ws).run()
        else:
            info = check(ws)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    except ERRORS as exc:
        print(json.dumps({'status': 'ERROR', 'error': str(exc), **c.LIMITS}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
