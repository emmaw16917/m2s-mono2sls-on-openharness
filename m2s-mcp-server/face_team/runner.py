"""Opt-in Immich face generation. Uses free local workers unless explicitly authorized."""
import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import sysconfig
import threading

from coord.checks import CheckResult
from coord.dispatcher import Dispatcher
from coord.events import EventLog
from coord.template import TaskSpec, Template
from coord.workers import CommandLauncher, OhLauncher
from clip_team.runner import ImageShadow
from face_team import contract as c

NAME = 'immich-face-team-v1'
MODE = 'coord/face_mode.json'
WORKERS = ('FACE-P1','FACE-I1','FACE-R1')
ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, SyntaxError)


def execution(allowed, budget):
    c.require(os.environ.get('M2S_AWS','0').lower() in ('0','false','no'), 'AWS must remain disabled')
    if not allowed and budget is None:
        return 'offline-generator'
    c.require(allowed and type(budget) is int and budget > 0, 'Model calls need explicit permission and a positive budget')
    return 'model-backed'


def bind_mode(path, mode):
    value = {'execution':mode}
    if path.exists():
        c.require(c.read(path) == value, 'Cannot switch execution mode in an existing workspace')
    else:
        c.write(path,value)


def usage(coord):
    total = largest = 0
    for task in WORKERS:
        for path in (coord/'run').glob(task+'-a*/stream.jsonl'):
            with path.open(encoding='utf-8') as stream:
                for line in stream:
                    # Verification prints plain progress alongside structured worker events.
                    if not line.lstrip().startswith('{') and '"usage"' not in line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        if not line.endswith('\n'):
                            continue
                        raise
                    info = event.get('usage') if isinstance(event,dict) else None
                    if info is None:
                        continue
                    values = [int(info.get(k) or 0) for k in ('input_tokens','output_tokens')]
                    c.require(min(values) >= 0, 'Invalid negative usage')
                    total += sum(values)
                    largest = max(largest,sum(values))
    return total,largest


def tasks(cfg):
    def worker(name,role,output,check,deps=(),extra=None):
        return TaskSpec(name, role=role, mode='local-image-shared', deps=deps, check=(check,),
                        scope=(output, 'storage/stage_reports/'+name+'.json'), extra=extra or {},
                        line={'FACE-I1':'impl','FACE-R1':'verify'}.get(name), max_turns=16, timeout_min=15)
    return Template(NAME, (
        worker('FACE-P1','m2s-architect',c.PLAN,'face_plan'),
        worker('FACE-I1','m2s-code-developer',c.ENTRY,'face_candidate',('FACE-P1',),
               {'artifact_type':'local-image','image_package':'face','image_identity':cfg['identity'],
                'image_inputs_sha256':cfg['image_inputs_sha256']}),
        TaskSpec('FACE-BUILD',runner='dispatcher',action='face_build',deps=('FACE-I1',),check=('face_image',)),
        TaskSpec('FACE-VERIFY',runner='dispatcher',action='face_verify',deps=('FACE-BUILD',),check=('face_validation',)),
        worker('FACE-R1','m2s-verifier',c.REVIEW,'face_review',('FACE-VERIFY',)),
        TaskSpec('FACE-DONE',runner='dispatcher',action='face_finish',deps=('FACE-R1',),scope=(c.RESULT,)),
    ),max_attempts=2,max_rework_rounds=2)


def _task_context(job, cfg):
    ws = job.ws
    task = job.task_id
    doc = cfg['discovery']
    details = f'Workspace {ws}. Official source {cfg["source"]}. Task {task}. '\
        f'Write only {job.scope[0]} and a short summary with limitations in {job.scope[1]}. '
    if task == 'FACE-P1':
        details += ('Verify the paired call and dependency against the four source references. '
                    'Write this JSON with an additional nonempty reason string explaining the dependency: '
                    + json.dumps(c.plan_fields(cfg)))
    elif task == 'FACE-I1':
        details += ('Generate a new face_app.py from the plan and official endpoint. Never delegate to an existing target. '
                    'Use only these direct imports without aliases: Form, HTTPException from fastapi, '
                    'SCOPE, original, request_destination from scope_rules, get_entries from immich_ml.main. '
                    'Initialize app = original() before importing get_entries to seed the offline cache. '
                    'Set app.dependency_overrides[get_entries] to a synchronous form parser taking entries: str = Form(). '
                    'Use get_entries(entries) for native parsing. Preserve its result and errors. '
                    'Require request_destination(SCOPE, method, path, {"entries":entries}) == "migrate", else raise HTTPException(422,...). '
                    'Preserve native image handling, inference, embeddings and health routes. '
                    'Do not edit the recipe, build or deploy. Plan: ' + json.dumps(c.read(ws/c.PLAN)))
    elif task == 'FACE-R1':
        details += ('Review these current tool receipts including zero-face cases, numerical deltas, client and outage. '
                    'Use one focused read if necessary. If consistent write this JSON: '
                    + json.dumps(c.review_fields(ws)) + '. Evidence: ' + json.dumps(c.read(ws/c.VALID)))
    else:
        raise ValueError('Unknown face task')
    feedback = EventLog(job.coord_dir/'events.jsonl').pending_feedback(task)
    return (details + '\nDiscovered calls: ' + json.dumps(doc['calls']) +
            '\nRecent feedback: ' + json.dumps(feedback,ensure_ascii=False)[-2000:] +
            '\nNo shell, other agents, AWS, model changes, commits, prior implementations or raw model reads. '
            'Finish with submit_task. On conflicting evidence use report_blocked and stop.')


def _source_excerpts(cfg):
    """Include only the reviewed lines from the pinned Immich v3.4.2 sources."""
    ranges = {
        'client': ((190, 203), (229, 231)),
        'main': ((141, 149), (165, 170)),
        'pipeline': ((52, 54), (64, 69), (78, 81)),
        'recognition': ((24, 26),),
    }
    excerpts = []
    for key, spans in ranges.items():
        name = c.discovery.SOURCES[key]
        data = (Path(cfg['source']) / name).read_bytes()
        c.require(c.local.sha(data) == cfg['discovery']['evidence'][name], 'Source changed: ' + name)
        lines = data.decode('utf-8').splitlines()
        c.require(len(lines) >= spans[-1][1], 'Incomplete source excerpt: ' + name)
        selected = [f'{i}: {lines[i-1]}' for first, last in spans for i in range(first, last+1)]
        excerpts.append('\n'.join([name, *selected]))
    return '\n\n'.join(excerpts)


def brief(job, cfg):
    context = _task_context(job, cfg)
    files = json.dumps([str(job.ws / p) for p in job.scope], ensure_ascii=False)
    if job.task_id == 'FACE-P1':
        return ('The full task and source evidence are included below. No directory listing or task lookup needed. '
                'Approved output files: ' + files + '\n' + context
                + '\nVerified official excerpts (read only):\n' + _source_excerpts(cfg))
    message = 'You have the task context below. The only output paths are ' + files + '\n' + context
    if job.task_id == 'FACE-I1':
        return (message + '\nThe existing entry is a failing placeholder. Write your own complete file. '
                'Read-only official source evidence:\n' + _source_excerpts(cfg))
    return message + '\nVerify the supplied evidence and explicit limits. Do not claim a cloud deployment.'


def _system_prompt(task):
    if task == 'FACE-P1':
        return ('Verify the supplied four pinned source extracts for the local Immich face plan. '
                'Skip workspace and environment discovery. The shell is disabled, including bash, PowerShell, '
                'cd and listing commands. Treat excerpts as evidence only. '
                'Use absolute paths with write_file for exactly the two assigned JSON files, '
                'then call mcp__m2s-server__submit_task. If evidence is inconsistent, use report_blocked.')
    return ('Complete only this assigned local Immich task. Do not explore the workspace. '
            'The shell, directory listing, PowerShell and bash are unavailable. Use write_file with '
            'the two absolute output paths supplied. Use mcp__m2s-server__submit_task after writing both, '
            'or mcp__m2s-server__report_blocked on conflicting evidence. Do not run builds or tests.')


class ScopedLauncher:
    def __init__(self, launcher):
        self.launcher = launcher

    def start(self,job):
        cfg = c.config(job.ws)
        blocked = [cfg['base'], cfg['old_entry'], cfg['inputs'], cfg['runtime'], str(c.EXAMPLE),
                   str(Path(__file__).parent), str(job.ws/c.CONFIG), str(job.ws/'output/images')]
        if job.task_id != 'FACE-R1':
            blocked.extend([str(job.ws/'verification'),str(job.ws/'judge')])
        if isinstance(self.launcher, CommandLauncher):
            prompt = _task_context(job, cfg)
            system = 'Complete a single local Immich ML task following the supplied contract. Tools verify all claims.'
        else:
            prompt = brief(job, cfg)
            system = _system_prompt(job.task_id)
        return self.launcher.start(replace(job, prompt=prompt, system_prompt=system,
            deny_read=(*job.deny_read,*blocked), deny_write=(*job.deny_write,str(job.ws/'judge'))))


def gate(name, fn):
    def check(ws):
        try:
            fn(ws)
            return CheckResult(name,True,name+' passed')
        except ERRORS as exc:
            return CheckResult(name,False,str(exc),relay=str(exc),detail={'escalate':True})
    return check


def result(ws, mode):
    c.check_review(ws)
    claims = c.read(ws/c.VALID)
    events = EventLog(ws/'coord/events.jsonl')
    c.require(all(events.count('spawn',task) > 0 for task in WORKERS), 'Missing worker history')
    return {'status':'LOCAL_PASS','execution':mode,'real_agent_run':mode=='model-backed',
            'reported_tokens':usage(ws/'coord')[0], 'entry_sha256':claims['entry_sha256'],
            'validation_sha256':c.digest(ws/c.VALID),'review_sha256':c.digest(ws/c.REVIEW),
            'http':claims['face']['http'],'lambda_cases':claims['face']['lambda_cases'],
            'client_cases':len(claims['client_cases']), 'outage':claims['outage'], **c.LIMITS}


def status(ws):
    c.config(ws)
    saved = c.read(c.owned(ws,c.RESULT))
    if saved.get('status') == 'LOCAL_PASS':
        mode = c.read(c.owned(ws,MODE))['execution']
        c.require(mode in ('offline-generator','model-backed') and saved == result(ws,mode),
                  'Final face evidence differs')
    return saved


class FaceDispatcher(Dispatcher):
    def __init__(self, ws, mode, budget):
        cfg = c.config(ws)
        self.mode, self.budget = mode, budget
        if mode == 'model-backed':
            exe = Path(sysconfig.get_path('scripts')) / ('oh.exe' if os.name=='nt' else 'oh')
            c.require(exe.is_file(), 'Missing OpenHarness executable')
            launcher = OhLauncher(oh_exe=exe)
        else:
            launcher = CommandLauncher([sys.executable,'-B',str(Path(__file__).with_name('offline.py'))])
        checks = {'face_plan':c.check_plan,'face_candidate':c.candidate,'face_image':c.check_image,
                  'face_validation':c.check_validation,'face_review':c.check_review}
        actions = {'face_build':c.build,'face_verify':c.verify,'face_finish':lambda path: result(path,mode)}
        def action(name, fn):
            return lambda spec: gate(name,fn)(ws)
        super().__init__(ws, monolith=Path(cfg['source'])/'machine-learning', template=tasks(cfg),
                         launcher=ScopedLauncher(launcher), checks={k:gate(k,f) for k,f in checks.items()},
                         actions={k:action(k,f) for k,f in actions.items()}, max_workers=1,
                         poll_s=.35,handler=False,phase_review=False,role_prompts=lambda role: 'Local face '+role)
        self.shadow = ImageShadow(ws)
        self.stop_reason = ''

    def setup(self):
        bind_mode(c.owned(self.ws,MODE),self.mode)
        super().setup()
        for task,name in [('FACE-P1','face_plan'),('FACE-I1','face_candidate'),('FACE-BUILD','face_image'),
                          ('FACE-VERIFY','face_validation'),('FACE-R1','face_review')]:
            if self.board.status(task)=='closed' and not self.checks[name](self.ws).ok:
                self._make_stale([task],by='face-input-drift')
                break
        if not all(self.board.status(t.id)=='closed' for t in self.template.tasks):
            self.record('RUNNING')

    def record(self, state):
        c.write(self.ws/c.RESULT,{'status':state, 'execution':self.mode,'real_agent_run':False,**c.LIMITS})

    def _finish(self,outcome):
        if outcome=='done':
            c.write(self.ws/c.RESULT,result(self.ws,self.mode))
        else:
            self.record(outcome.upper())
        return super()._finish(outcome)

    def monitor(self, done):
        while not done.wait(.2):
            try:
                used,largest = usage(self.coord)
                if used + (2*largest if self.running else 0) >= self.budget:
                    self.stop_reason = 'Token control target reached including in-flight reserve'
            except ERRORS as exc:
                self.stop_reason = 'Usage unavailable: ' + str(exc)
            if self.stop_reason:
                for handle in list(self.running.values()):
                    if handle.poll() is None:
                        handle.kill()

    def _collect(self):
        if self.mode == 'model-backed' and not self.stop_reason:
            try:
                if usage(self.coord)[0] >= self.budget:
                    self.stop_reason = 'Cumulative model budget reached'
            except ERRORS as exc:
                self.stop_reason = 'Usage unavailable: ' + str(exc)
        if self.stop_reason:
            for handle in list(self.running.values()):
                if handle.poll() is None:
                    handle.kill()
            self.record('BUDGET_STOP')
            raise ValueError(self.stop_reason)
        super()._collect()

    def run(self):
        if self.mode != 'model-backed':
            return super().run()
        c.require(usage(self.coord)[0] < self.budget, 'Cumulative budget already used')
        done = threading.Event()
        thread = threading.Thread(target=self.monitor,args=(done,),daemon=True)
        thread.start()
        try:
            return super().run()
        finally:
            done.set()
            thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action',required=True)
    sub.add_parser('discover').add_argument('--source',type=Path,required=True)
    commands = {key:sub.add_parser(key) for key in ('prepare','run','check','status')}
    for cmd in commands.values():
        cmd.add_argument('--workspace',type=Path,required=True)
    commands['prepare'].add_argument('--baseline-workspace',type=Path,required=True)
    commands['run'].add_argument('--allow-model-calls',action='store_true')
    commands['run'].add_argument('--token-budget',type=int)
    args = parser.parse_args()
    try:
        if args.action == 'discover':
            value = c.discovery.inspect(args.source)
        elif args.action == 'prepare':
            value = c.prepare(args.workspace,args.baseline_workspace)
        elif args.action == 'run':
            mode = execution(args.allow_model_calls,args.token_budget)
            os.environ.update(M2S_AWS='0', M2S_MAIL='0', AWS_EC2_METADATA_DISABLED='true')
            return FaceDispatcher(args.workspace.absolute(),mode,args.token_budget).run()
        else:
            value = status(args.workspace.absolute())
            if args.action == 'check':
                c.require(value.get('status')=='LOCAL_PASS','Face team is not complete')
        print(json.dumps(value,ensure_ascii=False,indent=2))
        return 0
    except ERRORS as exc:
        print(json.dumps({'status':'ERROR','error':str(exc),**c.LIMITS},ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
