"""The free CLIP recipe chain never claims full Agent/cloud validation."""
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
ROOT=Path(__file__).resolve().parents[2]/'examples/immich-clip-local'
sys.path.insert(0,str(ROOT))


def api():
    assert importlib.util.find_spec('run_lambda_pipeline'),'Lambda recipe chain is not implemented'
    return importlib.import_module('run_lambda_pipeline')


def fake_stages(monkeypatch,m,fail=None):
    calls=[]
    def fn(name):
        def action(*a,**k):
            calls.append(name)
            return {'status':'FAIL' if name==fail else 'PASS','cloud_ready':False}
        return action
    monkeypatch.setattr(m.template,'check',fn('template'))
    monkeypatch.setattr(m.judge,'run_judge',fn('http'))
    monkeypatch.setattr(m.contract,'freeze',fn('freeze'))
    monkeypatch.setattr(m.contract,'check',fn('frozen'))
    monkeypatch.setitem(sys.modules,'lambda_local_judge',SimpleNamespace(run=fn('lambda')))
    return calls


def test_free_chain_runs_baseline_freeze_fresh_acceptance_then_lambda(tmp_path,monkeypatch):
    m=api();calls=fake_stages(monkeypatch,m)
    result=m.verify(tmp_path,tmp_path/'rie','a'*64)
    assert calls==['template','http','freeze','http','frozen','lambda']
    assert result['status']=='PASS' and result['scope']=='clip_local_lambda_recipe_chain'
    assert result['cloud_ready'] is False and result['full_agent_pipeline_verified'] is False
    assert not (tmp_path/'verification/verdict_judge.json').exists()


@pytest.mark.parametrize('failed',['template','http','freeze','frozen','lambda'])
def test_failures_stop_chain_without_releasing_other_gates(tmp_path,monkeypatch,failed):
    m=api();calls=fake_stages(monkeypatch,m,failed)
    result=m.verify(tmp_path,tmp_path/'rie','a'*64)
    assert result['status']=='ERROR' and calls[-1]==failed
    assert result['cloud_ready'] is False


def test_new_workspace_preparation_never_reuses_existing(tmp_path):
    m=api()
    sentinel=tmp_path/'keep.txt';sentinel.write_text('keep')
    with pytest.raises(ValueError,match='NEW workspace'):
        m.prepare(tmp_path,tmp_path,tmp_path,tmp_path,tmp_path/'adapter','a'*64)
    assert sentinel.read_text()=='keep'


def test_documented_relative_rie_path_is_resolved_before_running(tmp_path,monkeypatch):
    m=api();fake_stages(monkeypatch,m)
    def invoke(ws,path,digest):
        assert Path(path).is_absolute(), 'CLI must resolve relative RIE path'
        return {'status':'PASS','cloud_ready':False}
    monkeypatch.setitem(sys.modules,'lambda_local_judge',SimpleNamespace(run=invoke))
    assert m.verify(tmp_path,Path('runtime/rie'),'a'*64)['status']=='PASS'


def test_chain_checks_output_before_any_summary_write(tmp_path,monkeypatch):
    m=api();fake_stages(monkeypatch,m)
    def unsafe(*a):raise ValueError('linked output')
    monkeypatch.setattr(m.artifacts,'owned',unsafe)
    result=m.verify(tmp_path,tmp_path/'rie','a'*64)
    assert result['status']=='ERROR'
    assert not (tmp_path/'verification').exists()


def test_retry_invalidates_old_chain_pass_at_start(tmp_path,monkeypatch):
    m=api();fake_stages(monkeypatch,m)
    m.local.write(tmp_path/'verification/local_lambda_pipeline.json',{'status':'PASS'})
    def inspect_start(ws):
        assert m.local.read(ws/'verification/local_lambda_pipeline.json')['status']=='ERROR'
        raise RuntimeError('interrupted attempt')
    monkeypatch.setattr(m.template,'check',inspect_start)
    assert m.verify(tmp_path,tmp_path/'rie','a'*64)['status']=='ERROR'
