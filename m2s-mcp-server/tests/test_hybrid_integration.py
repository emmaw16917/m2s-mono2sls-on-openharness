"""Opt-in integration must preserve default paths and fail closed."""
import json
from pathlib import Path
import pytest
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import local_hybrid_judge as local
import gates
import judge
from test_local_hybrid_judge import workspace


def test_frozen_runner_binds_before_execution(tmp_path,monkeypatch):
    import hybrid_contract as contract
    ws,*_=workspace(tmp_path)
    local.write(ws/contract.MANIFEST,{'marker':'unit'})
    expected=ws/'verification/local-hybrid/fresh'; expected.mkdir(parents=True)
    binding={'run_token':'fresh','run_dir':'verification/local-hybrid/fresh'}
    called=[]
    def begin(path,*,_locked=False):
        assert _locked
        called.append('begin')
        return {'status':'PASS','run_dir':str(expected),'binding':binding}
    def execute(path,cfg,out):
        assert called==['begin'] and out==expected
        raise RuntimeError('intentional unit stop')
    monkeypatch.setattr(contract,'begin_run',begin)
    monkeypatch.setattr(local,'execute',execute)
    result=local.run(ws)
    assert result['error']=='intentional unit stop'
    assert result['hybrid_contract']==binding


def test_stale_frozen_contract_never_launches_docker(tmp_path,monkeypatch):
    import hybrid_contract as contract
    ws,*_=workspace(tmp_path)
    local.write(ws/contract.MANIFEST,{})
    monkeypatch.setattr(contract,'begin_run',lambda *a,**k:{'status':'ERROR','error':'changed cases'})
    monkeypatch.setattr(local,'execute',lambda *a:pytest.fail('no launch on stale contract'))
    assert 'changed cases' in local.run(ws)['error']


def test_new_gates_leave_old_zip_workspace_unchanged(tmp_path):
    assert gates.check_hybrid_contract(tmp_path)==[]
    assert gates.check_lambda_image(tmp_path)==[]


@pytest.mark.parametrize('name',['judge/hybrid_contract_manifest.json','verification/verdict_hybrid_contract.json'])
def test_missing_frozen_evidence_blocks_formal_code_gate(tmp_path,name):
    local.write(tmp_path/name,{'status':'PASS'})
    findings=gates.run_gate('code',str(tmp_path))['checks']
    assert any(x['check_id']=='HCF' and x['severity']=='ERROR' for x in findings)


@pytest.mark.parametrize('name',['storage/lambda_config.json','storage/lambda_build.json','output/lambda/template.yaml'])
def test_missing_lambda_artifact_evidence_blocks_gate(tmp_path,name):
    local.write(tmp_path/name,{'status':'PASS'})
    findings=gates.run_gate('code',str(tmp_path))['checks']
    assert any(x['check_id']=='LIMG' and x['severity']=='ERROR' for x in findings)


def test_judge_accepts_only_after_successful_bound_run(tmp_path,monkeypatch):
    import hybrid_contract as contract
    ws,*_=workspace(tmp_path);local.write(ws/contract.MANIFEST,{})
    calls=[]
    monkeypatch.setattr(local,'run',lambda *a: calls.append('run') or {'status':'PASS','scope':'local_hybrid_only','hybrid_contract':{'run_token':'first'}})
    monkeypatch.setattr(contract,'accept',lambda *a,**kw: calls.append(('accept',kw.get('expected_run_token'))) or {'status':'ERROR','error':'stale binding'})
    result=judge.run_judge(ws,mode='local-hybrid')
    assert calls==['run',('accept','first')]
    assert result['status']=='ERROR' and 'stale binding' in result['error']


def test_local_tools_cannot_be_used_by_implementation_worker(tmp_path,monkeypatch):
    import server
    monkeypatch.setenv('M2S_WORKSPACE',str(tmp_path))
    monkeypatch.setenv('M2S_ROLE','m2s-code-developer')
    for tool,args in [(server.freeze_hybrid_contract,{}),(server.build_lambda_template,{})]:
        with pytest.raises(PermissionError):tool(**args)


def test_lambda_protocol_gate_requires_runtime_evidence(tmp_path,monkeypatch):
    import types
    fake=types.SimpleNamespace(check=lambda ws:{'status':'ERROR','error':'no runtime evidence'},VERDICT='verification/verdict_lambda_local.json')
    monkeypatch.setitem(sys.modules,'lambda_local_judge',fake)
    local.write(tmp_path/'storage/lambda_config.json',{})
    result=gates.run_gate('code',str(tmp_path))
    assert any(x['check_id']=='LRIE' and x['severity']=='ERROR' for x in result['checks'])


def test_lambda_runtime_tool_is_standalone_and_does_not_call_aws(tmp_path,monkeypatch):
    import server,types
    monkeypatch.setenv('M2S_ROLE','m2s-code-developer')
    with pytest.raises(PermissionError): server.run_lambda_local_judge('rie','a'*64)
    for name in ('M2S_ROLE','M2S_COORD_DIR','M2S_TASK_ID','M2S_MODE'):monkeypatch.delenv(name,raising=False)
    monkeypatch.setattr(server,'_workspace',lambda:tmp_path)
    calls=[]
    monkeypatch.setitem(sys.modules,'lambda_local_judge',types.SimpleNamespace(run=lambda *a:calls.append(a) or {'status':'PASS','cloud_ready':False}))
    result=json.loads(server.run_lambda_local_judge('rie','a'*64))
    assert calls==[(tmp_path,'rie','a'*64)] and result['cloud_ready'] is False
