"""Offline regressions for the CLIP run that overspent during a slow poll."""
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from test_clip_team import modules, fixture
from test_clip_team_runner import dispatcher
from coord.dispatcher import Dispatcher
from coord.workers import WorkerHandle, WorkerJob


def test_prompt_carries_source_evidence_without_machine_inventory(tmp_path):
    c,r=modules();ws,_,cfg=fixture(tmp_path)
    job=WorkerJob('CLIP-P1',1,'m2s-architect',ws,ws/'coord','system','task',(c.PLAN,),24,900)
    before=(ws/c.CONFIG).read_bytes()
    text=r.prompt(job)
    data=json.loads(next(line.removeprefix('Pinned task inputs: ') for line in text.splitlines()
                         if line.startswith('Pinned task inputs: ')))
    assert data['required_evidence']=={'original.py':c.digest(tmp_path/'original.py')}
    assert data['source']==str(tmp_path) and data['model']=='ViT-B-32__openai'
    assert 'immutable_files' not in data and 'seed_recipe' not in data
    assert (ws/c.CONFIG).read_bytes()==before


def test_implementation_receives_runtime_reference_without_frozen_oracle(tmp_path):
    c,r=modules();ws,_,_=fixture(tmp_path)
    # A large machine-only inventory must never be copied into the role context.
    cfg={'source':'official-source','source_commit':'b'*40,'model':'fixed-model','scope_sha256':'a'*64,
         'required_evidence':{'main.py':'c'*64},'reference':'private-oracle',
         'immutable_files':{str(n):'d'*64 for n in range(1000)},
         'seed_recipe':{'files':[{'source':'runtime.py','destination':'/opt/clip/clip_runtime.py'},
                                 {'source':'private-oracle','destination':'/private'}]}}
    data=r.task_inputs(cfg,'CLIP-I1')
    assert data['runtime_source']=='runtime.py'
    assert data['source']=='official-source' and data['model']=='fixed-model'
    assert 'private-oracle' not in json.dumps(data)
    assert len(json.dumps(data))<1500


@pytest.mark.parametrize('resumed',[False,True])
def test_budget_monitor_stops_worker_while_dispatcher_is_blocked(tmp_path,monkeypatch,resumed):
    c,r=modules();d,_=dispatcher(tmp_path);d.token_budget=1000
    if resumed:
        monkeypatch.setattr(Dispatcher,'run',lambda self,max_cycles=None:0)
        assert d.run()==0
    run=d.coord/'run/CLIP-P1-a1';run.mkdir(parents=True)
    worker=tmp_path/'usage_worker.py'
    worker.write_text('import json,time,sys\nfrom pathlib import Path\n'
                      'Path(sys.argv[1]).write_text(json.dumps({"usage":{"input_tokens":900,"output_tokens":0}})+"\\n")\n'
                      'time.sleep(60)\n',encoding='utf-8')
    proc=subprocess.Popen([sys.executable,str(worker),str(run/'stream.jsonl')])
    d.running['CLIP-P1']=WorkerHandle('CLIP-P1',1,'test',proc.pid,time.time(),60,run,proc=proc)
    released=[];d.worker_locks['CLIP-P1']=SimpleNamespace(release=lambda:released.append(True))
    def slow_board_call(self,max_cycles=None):
        # Represents a blocking external board call, not the model or monitor.
        deadline=time.monotonic()+6
        while proc.poll() is None and time.monotonic()<deadline:time.sleep(.05)
        assert proc.poll() is not None, 'budget monitor did not interrupt the worker during the blocked call'
        return 99
    monkeypatch.setattr(Dispatcher,'run',slow_board_call)
    try:
        with pytest.raises(r.BudgetStop):d.run()
        assert proc.poll() is not None
        result=c.read(d.ws/c.RESULT)
        assert result['status']=='BUDGET_STOP' and result['reported_tokens']==900
        assert released==[True] and not d.running
    finally:
        if proc.poll() is None:proc.kill()
        proc.wait(timeout=10)


def test_budget_failure_is_checked_before_slow_collection(tmp_path,monkeypatch):
    c,r=modules();d,_=dispatcher(tmp_path)
    log=d.coord/'run/CLIP-P1-a1/stream.jsonl';log.parent.mkdir(parents=True)
    log.write_text(json.dumps({'usage':{'input_tokens':10001,'output_tokens':0}})+'\n')
    monkeypatch.setattr(Dispatcher,'_collect',lambda self:pytest.fail('slow collection must not precede budget stop'))
    with pytest.raises(r.BudgetStop):d._collect()
    assert c.read(d.ws/c.RESULT)['reported_tokens']==10001


def test_monitor_does_not_survive_dispatcher_error(tmp_path,monkeypatch):
    _,_=modules();d,_=dispatcher(tmp_path)
    before=set(threading.enumerate())
    def fail(self,max_cycles=None):raise RuntimeError('board unavailable')
    monkeypatch.setattr(Dispatcher,'run',fail)
    with pytest.raises(RuntimeError,match='board unavailable'):d.run()
    assert not [t for t in set(threading.enumerate())-before if t.name=='clip-token-budget']


def test_unreadable_usage_stops_instead_of_silently_losing_budget(tmp_path):
    c,r=modules();d,_=dispatcher(tmp_path)
    log=d.coord/'run/CLIP-I1-a1/stream.jsonl';log.parent.mkdir(parents=True)
    log.write_text(json.dumps({'usage':{'input_tokens':'unavailable','output_tokens':0}})+'\n')
    with pytest.raises(r.BudgetStop):d._check_budget()
    result=c.read(d.ws/c.RESULT)
    assert result['status']=='BUDGET_STOP' and result['monitor_error']


def test_budget_counts_previous_roles_and_attempts(tmp_path):
    c,r=modules();d,_=dispatcher(tmp_path);d.token_budget=1000
    for name,value in [('CLIP-P1-a1',300),('CLIP-I1-a1',350),('CLIP-I1-a2',400)]:
        log=d.coord/'run'/name/'stream.jsonl';log.parent.mkdir(parents=True)
        log.write_text(json.dumps({'usage':{'input_tokens':value,'output_tokens':0}})+'\n')
    with pytest.raises(r.BudgetStop):d._check_budget()
    assert c.read(d.ws/c.RESULT)['reported_tokens']==1050
