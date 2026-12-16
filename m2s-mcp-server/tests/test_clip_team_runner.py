"""Free dispatcher regression tests; mocked validation is NOT artifact evidence."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_clip_team import modules, fixture, valid_plan, dump
from coord_fakes import FakeGuard, FAKE_WORKER
from coord.workers import CommandLauncher, WorkerJob, worker_settings
from coord.checks import CheckResult
from coord.dispatcher import EXIT_STOPPED, EXIT_HUMAN


def dispatcher(tmp_path, script=None, **kwargs):
    c,r=modules();ws,_,cfg=fixture(tmp_path)
    script_path=tmp_path/'script.json'
    dump(script_path,script if script is not None else {'CLIP-P1':[{'write':{c.PLAN:valid_plan(cfg)},'submit':'done'}]})
    d=r.build_dispatcher(ws,token_budget=10000,launcher=CommandLauncher([sys.executable,str(FAKE_WORKER),str(script_path)]),
        guard=FakeGuard(),stamp=lambda:{'scripted-test':True},poll_s=0.01,log=lambda _:None,**kwargs)
    return d,cfg


def close_all(d):
    for task in d.template.tasks:
        d.board.claim(task.id,'test');d.board.set_status(task.id,'checking')
        d.board.report_gate(task.id,True);d.board.close(task.id)


def test_valid_finished_run_does_not_become_running_on_resume(tmp_path,monkeypatch):
    c,r=modules();d,cfg=dispatcher(tmp_path);d.setup()
    dump(d.ws/c.PLAN,valid_plan(cfg));close_all(d)
    monkeypatch.setattr(c,'check_validation',lambda ws:CheckResult('unit-proof',True,'unit mock'))
    monkeypatch.setattr(c,'check_review',lambda ws:CheckResult('unit-review',True,'unit mock'))
    dump(d.ws/c.RESULT,{'status':'LOCAL_PASS','execution':'scripted-replay','real_agent_run':False})
    d.setup()
    assert c.read(d.ws/c.RESULT)['status']=='LOCAL_PASS'


def test_closed_board_with_stale_evidence_reopens_every_dependent(tmp_path):
    c,r=modules();d,cfg=dispatcher(tmp_path);d.setup()
    dump(d.ws/c.PLAN,valid_plan(cfg));close_all(d)
    d.setup()
    assert d.board.status('CLIP-P1')=='closed'
    assert all(d.board.status(t)=='open' for t in ('CLIP-I1','CLIP-BUILD','CLIP-VERIFY','CLIP-R1','CLIP-DONE'))
    assert c.read(d.ws/c.RESULT)['status']=='RUNNING'


def test_stopped_run_has_honest_status(tmp_path):
    c,_=modules();d,_=dispatcher(tmp_path,stop_after='CLIP-P1')
    assert d.run()==EXIT_STOPPED
    assert c.read(d.ws/c.RESULT)['status']=='STOPPED'
    assert d.events.count('spawn','CLIP-I1')==0


def test_wrong_plan_retries_then_blocks_and_reports_human(tmp_path):
    c,_=modules();d,_=dispatcher(tmp_path,{'CLIP-P1':[{'write':{c.PLAN:{'decision':'proceed'}},'submit':'done'}]})
    assert d.run()==EXIT_HUMAN
    assert d.events.count('spawn','CLIP-P1')==2
    assert d.events.count('spawn','CLIP-I1')==0
    assert c.read(d.ws/c.RESULT)['status']=='NEEDS_HUMAN'


def test_scope_violation_is_reverted_before_retry(tmp_path):
    c,_=modules();d,cfg=dispatcher(tmp_path,stop_after='CLIP-P1')
    sentinel=d.ws/'judge/frozen.json';dump(sentinel,{'oracle':'original'})
    script={'CLIP-P1':[
        {'write':{c.PLAN:valid_plan(cfg),'judge/frozen.json':{'oracle':'tampered'}},'submit':'done'},
        {'write':{c.PLAN:valid_plan(cfg)},'submit':'done'}]}
    dump(tmp_path/'script.json',script)
    assert d.run()==EXIT_STOPPED
    assert c.read(sentinel)=={'oracle':'original'}
    assert d.events.count('spawn','CLIP-P1')==2


def test_reported_budget_stops_before_first_worker(tmp_path):
    c,r=modules();d,_=dispatcher(tmp_path)
    log=d.coord/'run/CLIP-P1-a1/stream.jsonl';log.parent.mkdir(parents=True)
    log.write_text(json.dumps({'usage':{'input_tokens':10000,'output_tokens':1}})+'\n',encoding='utf-8')
    with pytest.raises(r.BudgetStop):d.run()
    assert d.events.count('spawn','CLIP-P1')==0
    assert c.read(d.ws/c.RESULT)['status']=='BUDGET_STOP'


def test_scoped_launcher_preserves_enforcement_and_provider_environment(tmp_path):
    c,r=modules();ws,_,_=fixture(tmp_path);seen=[]
    raw=SimpleNamespace(start=lambda job:seen.append(job))
    job=WorkerJob('CLIP-P1',1,'m2s-architect',ws,ws/'coord','old system','old prompt',(c.PLAN,),24,900,
                  deny_read=('private',),deny_write=('protected',),mode='local-image-shared',pipeline=r.NAME,
                  extra_env={'provider_setting':'unchanged'})
    r.ScopedLauncher(raw).start(job);got=seen[0]
    assert got.extra_env==job.extra_env and got.scope==job.scope and got.deny_read==job.deny_read
    assert str(ws/'judge') in got.deny_write and 'protected' in got.deny_write
    p=worker_settings(got,[])['permission']
    assert p['mode']=='default' and 'bash' in p['denied_tools'] and 'agent' in p['denied_tools']
    assert 'mcp__m2s-server__build_image_artifacts' not in p['allowed_tools']
    assert c.PLAN in got.prompt


def test_execution_provenance_cannot_change_on_resume(tmp_path):
    _,r=modules();d,_=dispatcher(tmp_path);d.setup();d.execution='model-backed'
    with pytest.raises(ValueError,match='provenance'):d.setup()


def test_changed_validation_result_is_failed_not_accepted(tmp_path,monkeypatch):
    c,r=modules();ws,_,cfg=fixture(tmp_path)
    # Only the tool invocation is simulated here; result persistence is real.
    cfg.update(source=str(tmp_path),baseline='baseline',reference='ref',rie='rie')
    monkeypatch.setattr(c,'read_config',lambda ws:cfg)
    monkeypatch.setattr(c,'candidate_identity',lambda ws:{'sha':'test'})
    def fake_run(*args):
        dump(Path(args[5])/'summary.json',{'status':'PASS'});return {'status':'PASS'}
    monkeypatch.setattr(c.run_handoff,'run',fake_run)
    monkeypatch.setattr(c,'check_validation',lambda ws:CheckResult('proof',False,'bytes changed'))
    result=r.Actions(ws,'scripted-replay').verify(None)
    assert not result.ok and c.read(ws/c.VALID)['state']=='FAILED'


def test_non_dict_plan_is_rejected_without_crashing(tmp_path):
    c,_=modules();ws,_,_=fixture(tmp_path);dump(ws/c.PLAN,[])
    assert not c.check_plan(ws).ok


def test_resume_cannot_relabel_new_workspace_as_model_backed(tmp_path):
    # Custom launchers remain labelled scripted, even if they happen to use APIs.
    _,r=modules();d,_=dispatcher(tmp_path)
    assert d.execution=='scripted-replay'
