"""Explicit, budgeted OpenHarness execution for Immich joint composition only."""
import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import sysconfig

from coord import harness, workers
from coord.dispatcher import Dispatcher
from coord.events import EventLog
from coord.template import Template
from joint_team import agent_contract as a
from joint_team import runner as offline
from joint_team import contract as c
from local_hybrid_judge import read, require, write

ROLES = tuple(a.ROLES)
NAME = 'immich-joint-model-v1'
AUTH = 'coord/joint_authorization.json'
SUBMIT = 'mcp__m2s-server__submit_task'
LIMITS = {'execution': 'model-backed', 'scope': 'joint_local_http', 'aws_validated': False,
          'full_immich_verified': False, 'performance_verified': False, 'legacy_pipeline_verified': False}


def authorize(allow, budget):
    offline.offline()
    require(allow is True and type(budget) is int and budget > 0,
            'Real calls require explicit authorization and a positive cumulative token limit')


def model():
    name = harness._model_settings(harness._config_dir()).get('model')
    require(isinstance(name, str) and name.strip(), 'No OpenHarness model configured')
    return name


def template():
    specs = []
    for t in offline.tasks().tasks:
        if t.id in ROLES:
            t = replace(t, scope=(a.ROLES[t.id], t.scope[1]), max_turns=8, timeout_min=8)
        elif t.id == 'JOINT-DONE':
            t = replace(t, scope=(a.RESULT,))
        else:
            t = replace(t, scope=tuple('candidate/' + s for s in t.scope))
        specs.append(t)
    return Template(NAME, tuple(specs), max_attempts=1, max_rework_rounds=1)


def trace(path, files=None):
    """Read only completed log records. Never accept an unmetered or substituted response."""
    tokens = largest = turns = 0
    written, starts, ends = {}, [], []
    with path.open(encoding='utf8') as stream:
        for line in stream:
            if not line.endswith('\n') and files is None:
                break
            if not line.strip():
                continue
            row = json.loads(line)
            kind = row['type']
            require(kind not in ('api_error', 'error') and not row.get('is_error'),
                    'OpenHarness or tool error in ' + path.parent.name)
            if row.get('usage') is not None:
                amounts = [row['usage'].get(k, 0) for k in ('input_tokens', 'output_tokens')]
                require(all(type(x) is int and x >= 0 for x in amounts), 'Unusable token count')
                turns += 1
                tokens += sum(amounts)
                largest = max(largest, sum(amounts))
            if kind == 'tool_started':
                tool = row['tool_name']
                require(tool in ('write_file', SUBMIT), 'Unexpected worker tool: ' + tool)
                starts.append(tool)
                if tool == 'write_file':
                    obj = row['tool_input']
                    name = Path(obj['path'])
                    require(name.is_absolute() and name not in written and len(written) < 2,
                            'Unexpected or repeated worker write')
                    written[name] = obj['content']
            if kind == 'tool_completed':
                ends.append(row['tool_name'])
    if files is not None:
        require(tokens > 0 and starts == ['write_file', 'write_file', SUBMIT] and starts == ends,
                'Missing metering, output or submission')
        require(set(files) == set(written) and all(p.read_text(encoding='utf8') ==
                written[p].replace('\r\n', '\n') for p in files), 'Model output differs from submitted file')
    return {'tokens': tokens, 'turns': turns, 'largest': largest}


def account(ws, budget):
    total = largest = 0
    for role in ROLES:
        for path in (ws/'coord/run').glob(role+'-a*/stream.jsonl'):
            data = trace(path)
            total += data['tokens']
            largest = max(largest, data['largest'])
    reserve = max(64000, budget//8, 2*largest)
    require(total + reserve < budget, 'Cumulative token limit including in-flight reserve reached')
    return total


def records(ws):
    events = EventLog(ws/'coord/events.jsonl')
    usage = {}
    for name in ROLES:
        require(len(events.of_task(name, 'spawn')) == 1, 'Expected one model launch per role')
        passed = events.last(name, 'worker_exit')
        require(passed and passed['submitted'] and passed['rc'] == 0 and not passed['timed_out'],
                'Worker did not complete: ' + name)
        a.stage(ws, name)
        files = [c.owned(ws, k) for k in template().get(name).scope]
        info = trace(c.owned(ws, 'coord/run/'+name+'-a1/stream.jsonl'), files)
        usage[name] = {'tokens': info['tokens'], 'turns': info['turns'],
                       'seconds': passed['duration_s'], 'outputs': [c.digest(p) for p in files]}
    return usage


def result(ws):
    a.check_review(ws)
    usage = records(ws)
    valid = read(ws/'candidate'/c.VALID)
    total = sum(item['tokens'] for item in usage.values())
    auth = read(c.owned(ws, AUTH))
    require(total <= auth['budget'] and auth['model'] == read(ws/a.BIND)['model'], 'Usage or model mismatch')
    return {**LIMITS, 'status': 'LOCAL_PASS', 'real_agent_run': True, 'reported_tokens': total,
            'remaining': auth['budget'] - total, 'model': auth['model'], 'roles': usage, 'run': valid['run'],
            'binding': valid['binding'], **a.receipt(ws), 'review_sha256': c.digest(ws/a.REVIEW)}


def check(ws):
    saved = read(c.owned(ws, a.RESULT))
    require(saved['status'] == 'LOCAL_PASS' and saved == result(ws), 'Invalid or incomplete model result')
    events = EventLog(ws/'coord/events.jsonl')
    for spec in template().tasks:
        closed = events.last(spec.id, 'status')
        require(closed and closed['to'] == 'closed', 'Unclosed task: ' + spec.id)
        if spec.runner == 'dispatcher':
            require(events.last(spec.id, 'action_start'), 'Action never ran: ' + spec.id)
    return saved


class OneLaunch:
    def __init__(self, budget, hidden):
        self.budget, self.hidden = budget, hidden
        exe = Path(sysconfig.get_path('scripts')) / ('oh.exe' if os.name == 'nt' else 'oh')
        require(exe.is_file(), 'OpenHarness executable unavailable')
        self.launcher = workers.OhLauncher(oh_exe=exe)

    def start(self, job):
        require(job.attempt == 1 and not job.run_dir.exists() and job.pipeline == NAME,
                'Automatic model retries are disabled')
        require(job.env().get('M2S_AWS') == '0' and model() == read(job.ws/a.BIND)['model'],
                'Model or cloud setting changed')
        account(job.ws, self.budget)
        return self.launcher.start(a.envelope(job, self.hidden))


def agent_gate(ws, task, verify):
    a.stage(ws, task)
    files = [c.owned(ws, name) for name in template().get(task).scope]
    trace(ws/'coord/run'/(task+'-a1')/'stream.jsonl', files)
    verify(ws)


class ModelDispatcher(Dispatcher):
    def __init__(self, ws, budget, hidden):
        cfg = a.config(ws)
        self.budget = budget
        checks = {'joint_plan': lambda p: agent_gate(p, 'JOINT-P1', a.check_plan),
                  'joint_routes': lambda p: agent_gate(p, 'JOINT-I1', a.check_routes),
                  'joint_entry': a.check_entry, 'joint_validation': a.receipt,
                  'joint_review': lambda p: agent_gate(p, 'JOINT-R1', a.check_review)}
        actions = {'joint_build': a.build, 'joint_verify': a.verify, 'joint_finish': result}
        self.controls = checks
        super().__init__(ws, monolith=Path(cfg['source'])/'machine-learning', template=template(),
                         launcher=OneLaunch(budget, hidden), checks={k: offline.gate(k,f) for k,f in checks.items()},
                         actions={k: (lambda spec, fn=offline.gate(k,f): fn(ws)) for k,f in actions.items()},
                         max_workers=1, poll_s=.3, handler=False, phase_review=False,
                         role_prompts=lambda role: a.SYSTEM)

    def setup(self):
        super().setup()
        for spec in self.template.tasks:
            if self.board.status(spec.id) == 'closed':
                for name in spec.check:
                    self.controls[name](self.ws)
            elif spec.id in ROLES:
                require(not self.events.of_task(spec.id, 'spawn'), 'Inspect prior worker before retrying')
        write(self.ws/a.RESULT, {**LIMITS, 'status': 'RUNNING', 'real_agent_run': False})

    def _collect(self):
        account(self.ws, self.budget)
        super()._collect()

    def _start_ready(self):
        account(self.ws, self.budget)
        return super()._start_ready()

    def _finish(self, outcome):
        saved = result(self.ws) if outcome == 'done' else {
            **LIMITS, 'real_agent_run': False, 'status': outcome.upper(),
            'reported_tokens': account(self.ws, self.budget)}
        code = super()._finish(outcome)
        write(self.ws/a.RESULT, saved)
        if outcome == 'done':
            check(self.ws)
        return code


def run(ws, allow, budget, hidden):
    authorize(allow, budget)
    a.config(ws)
    settings = read(ws/a.BIND)
    require(settings['model'] == model(), 'Configured model changed')
    approval = {'model': model(), 'budget': budget}
    path = c.owned(ws, AUTH)
    if path.exists():
        require(read(path) == approval, 'Different cumulative authorization for this workspace')
    else:
        write(path, approval)
    if read(ws/a.RESULT)['status'] == 'LOCAL_PASS':
        check(ws)
        return 0
    account(ws, budget)
    d = ModelDispatcher(ws, budget, hidden)
    try:
        return d.run()
    finally:
        for handle in list(d.running.values()):
            if handle.poll() is None:
                handle.kill()
        for lock in list(d.worker_locks.values()):
            lock.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('prepare', 'run', 'check'):
        cmd = sub.add_parser(action)
        cmd.add_argument('--workspace', type=Path, required=True)
        if action == 'prepare':
            cmd.add_argument('--clip', type=Path, required=True)
            cmd.add_argument('--face', type=Path, required=True)
        if action == 'run':
            cmd.add_argument('--allow-model-calls', action='store_true', required=True)
            cmd.add_argument('--token-budget', type=int, required=True)
            cmd.add_argument('--hide', type=Path, action='append', default=[])
    args = parser.parse_args()
    try:
        offline.offline()
        os.environ.update(M2S_AWS='0', M2S_MAIL='0', M2S_ROOMS='0', AWS_EC2_METADATA_DISABLED='true',
                          SAM_CLI_TELEMETRY='0', PYTHONDONTWRITEBYTECODE='1')
        ws = args.workspace.absolute()
        if args.action == 'run':
            return run(ws, args.allow_model_calls, args.token_budget, [p.resolve() for p in args.hide])
        info = a.prepare(ws, args.clip, args.face, model()) if args.action == 'prepare' else check(ws)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    except offline.ERRORS as exc:
        print(json.dumps({'status': 'ERROR', 'error': str(exc), 'aws_validated': False}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
