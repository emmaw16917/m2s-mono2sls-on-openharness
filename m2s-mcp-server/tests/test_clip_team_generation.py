"""Generation-mode regressions. Offline tests do not assert model success."""
from pathlib import Path

import pytest

from test_clip_team import fixture, modules, dump
from coord.workers import WorkerJob, worker_settings


def prepared(tmp_path,monkeypatch,generate):
    c,_=modules();base,recipe,_=fixture(tmp_path)
    source=tmp_path/'source';baseline=tmp_path/'baseline';runtime=tmp_path/'runtime';runtime.mkdir()
    for rel in ('machine-learning/immich_ml/main.py','machine-learning/immich_ml/pipeline.py'):
        p=source/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('official source')
    dump(baseline/'baseline-config.json',{'model':'ViT-B-32__openai','source_commit':'b'*40,'images':[]})
    dump(baseline/'reference.json',{});(runtime/'rie').write_text('executable')
    for rel in (c.local.CASES,c.local.SCOPE,c.frozen.FACTS):dump(base/rel,{})
    raw='verification/local-hybrid/original/responses/raw.json';dump(base/raw,[])
    dump(base/c.frozen.MANIFEST,{'baseline':{'run_dir':'verification/local-hybrid/original','evidence':{'responses/raw.json':c.digest(base/raw)}}})
    dump(base/c.lambda_image.CONFIG,{'version':1})
    monkeypatch.setattr(c.run_handoff,'inputs',lambda *args:({},[],[],{},{}))
    monkeypatch.setattr(c.packages,'local_image_identity',lambda ws:{'package':'clip','dir':'clip','functions':['clip-ml']})
    # Exercise the real source snapshot, including the not-yet-implemented entry.
    new=tmp_path/'generated'
    result=c.prepare(new,base,source,baseline,baseline/'reference.json',runtime/'rie',generate=generate)
    return c,new,base,recipe,result


def test_generation_preparation_never_copies_finished_entry(tmp_path,monkeypatch):
    c,ws,base,recipe,result=prepared(tmp_path,monkeypatch,True)
    cfg=c.read_config(ws);entry=ws/c.OWN/'clip_app.py'
    assert cfg['implementation_mode']=='generate'
    assert entry.read_text()!=Path(recipe['files'][1]['source']).read_text()
    assert 'raise' in entry.read_text()
    assert not c.check_candidate(ws).ok
    assert cfg['generation']['initial_entry_sha256']==c.digest(entry)
    assert str(base) in cfg['generation']['deny_read']
    assert recipe['files'][1]['source'] in cfg['generation']['deny_read']
    assert c.read(ws/c.RESULT)['implementation_mode']=='generate'
    assert result['implementation_mode']=='generate'
    assert not (ws/c.VALID).exists()
    assert c.read(ws/'coord/image_inputs/CLIP-I1.json')['inputs']


def test_default_preparation_still_copies_existing_entry(tmp_path,monkeypatch):
    c,ws,_,recipe,result=prepared(tmp_path,monkeypatch,False)
    assert (ws/c.OWN/'clip_app.py').read_bytes()==Path(recipe['files'][1]['source']).read_bytes()
    assert c.read_config(ws)['implementation_mode']=='adapt'
    assert c.check_candidate(ws).ok


@pytest.mark.parametrize('source,valid',[('def broken(:\n',False),('',False),('app = object()\n',True)])
def test_generated_candidate_is_replaced_and_parsed_without_execution(tmp_path,monkeypatch,source,valid):
    c,ws,_,_,_=prepared(tmp_path,monkeypatch,True)
    (ws/c.OWN/'clip_app.py').write_text(source,encoding='utf-8')
    assert c.check_candidate(ws).ok is valid


def test_generation_keeps_original_settings_and_runtime_pinned(tmp_path,monkeypatch):
    c,ws,_,_,_=prepared(tmp_path,monkeypatch,True)
    (ws/c.OWN/'clip_app.py').write_text('app = object()\n')
    recipe=c.read(ws/c.artifacts.RECIPE);recipe['runtime']['user']='0'
    dump(ws/c.artifacts.RECIPE,recipe)
    assert not c.check_candidate(ws).ok


def test_generate_prompt_and_permissions_hide_known_finished_adapter(tmp_path,monkeypatch):
    c,ws,_,_,_=prepared(tmp_path,monkeypatch,True);_,r=modules()
    spec=r.make_template(ws).get('CLIP-I1')
    cfg=c.read_config(ws)
    assert set(cfg['generation']['deny_read'])<=set(spec.deny_read)
    job=WorkerJob('CLIP-I1',1,'m2s-code-developer',ws,ws/'coord','system','task',spec.scope,48,2400,
                  mode=spec.mode,pipeline=r.NAME,deny_read=spec.deny_read)
    prompt=r.prompt(job)
    assert 'Generate' in prompt and 'no-change review' not in prompt
    assert 'official_app' in prompt and 'validate_tasks' in prompt
    assert 'initial_entry_sha256' not in prompt and 'seed_recipe' not in prompt
    permissions=worker_settings(job,[])['permission']
    assert 'bash' in permissions['denied_tools']
    # Existing worker implementation receives actual paths, not workspace-relative globs.
    assert str(ws/'verification') in spec.deny_read


def test_generation_flag_is_explicit_and_default_is_compatible(tmp_path,monkeypatch,capsys):
    c,r=modules();calls=[]
    monkeypatch.setattr(c,'prepare',lambda *args,**kwargs:calls.append(kwargs) or {'status':'PREPARED'})
    args=['prepare']
    for key in ('workspace','baseline-workspace','source','baseline','reference','rie'):
        args.extend(['--'+key,str(tmp_path/key)])
    assert r.main(args)==0 and calls[-1]['generate'] is False
    assert r.main(args+['--generate'])==0 and calls[-1]['generate'] is True


def test_existing_sealed_workspaces_keep_adaptation_prompt(tmp_path):
    c,r=modules();ws,_,_=fixture(tmp_path)
    job=WorkerJob('CLIP-I1',1,'m2s-code-developer',ws,ws/'coord','system','task',(c.OWN+'/**',),48,2400)
    assert 'no-change review' in r.prompt(job)


def test_final_result_identifies_generation_without_claiming_aws(tmp_path,monkeypatch):
    c,r=modules();ws,_,cfg=fixture(tmp_path)
    monkeypatch.setattr(c,'read_config',lambda ws:{**cfg,'implementation_mode':'generate'})
    from coord.checks import CheckResult
    monkeypatch.setattr(c,'check_review',lambda ws:CheckResult('mock',True,'offline mock'))
    dump(ws/c.VALID,{});dump(ws/c.REVIEW,{})
    result=r.Actions(ws,'model-backed').finish(None)
    assert result.ok
    assert c.read(ws/c.RESULT)['implementation_mode']=='generate'
    assert c.read(ws/c.RESULT)['aws_validated'] is False


def test_dispatcher_budget_status_is_not_a_worker_scope_violation(tmp_path,monkeypatch):
    from test_clip_team_runner import dispatcher
    from coord.dispatcher import EXIT_STOPPED
    c,_=modules();d,_=dispatcher(tmp_path,stop_after='CLIP-P1')
    evaluate=d._evaluate
    def interrupted_status(spec,attempt,sub,snapshot,timed_out):
        # The monitor writes this after the worker snapshot, including after submit.
        c.write(d.ws/c.RESULT,{'status':'BUDGET_STOP','reported_tokens':123})
        return evaluate(spec,attempt,sub,snapshot,timed_out)
    monkeypatch.setattr(d,'_evaluate',interrupted_status)
    assert d.run()==EXIT_STOPPED
    assert d.events.count('spawn','CLIP-P1')==1
    assert d.board.status('CLIP-P1')=='closed'


def test_status_ownership_does_not_allow_workers_to_write_validation(tmp_path):
    from test_clip_team_runner import dispatcher
    from coord.template import in_scope
    c,_=modules();d,_=dispatcher(tmp_path);d.setup()
    assert d.template.get('CLIP-DONE').scope==(c.RESULT,)
    for task in ('CLIP-P1','CLIP-I1','CLIP-R1'):
        spec=d.template.get(task)
        assert not in_scope(c.RESULT,spec.scope)
        assert d._write_scope_outside(spec,[('M',c.RESULT)])==[]
        assert d._write_scope_outside(spec,[('M',c.VALID)])==[('M',c.VALID)]
