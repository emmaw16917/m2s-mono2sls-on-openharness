"""Offline protocol tests. Scripted workers are never model migration evidence."""
import copy
import hashlib
import importlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def modules():
    return importlib.import_module('clip_team.contract'),importlib.import_module('clip_team.runner')


def dump(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(data),encoding='utf-8')


def fixture(tmp_path):
    c,_=modules();ws=tmp_path/'candidate';ws.mkdir()
    src=tmp_path/'original.py';src.write_text('original implementation')
    own=ws/'output/image_sources/clip/clip_app.py';own.parent.mkdir(parents=True);own.write_text('entry')
    recipe={'version':1,'base_image':'pinned','platform':'linux/amd64','files':[
        {'source':str(src),'destination':'/usr/src/original.py','sha256':c.digest(src)},
        {'source':str(own),'destination':'/opt/clip/clip_app.py','sha256':c.digest(own)}],
        'runtime':{'user':'10001:10001','command':['python','app.py']}}
    config={'schema':1,'seed_recipe':recipe,'immutable_files':{str(src):c.digest(src)},'workspace_files':{},
            'source':str(tmp_path),'baseline_workspace':str(tmp_path/'old'),'required_evidence':{'original.py':c.digest(src)},
            'scope_sha256':'a'*64,'model':'ViT-B-32__openai','source_commit':'b'*40}
    dump(ws/'storage/image_recipe.json',recipe)
    c.seal_inputs(ws,config)
    return ws,recipe,config


def valid_plan(config):
    return {'schema':1,'decision':'proceed','scope_sha256':config['scope_sha256'],
            'model':config['model'],'source_commit':config['source_commit'],
            'target':'lambda-image','ephemeral_storage_mib':4096,
            'preserve':['facial-recognition','ocr','mixed','unclassified'],
            'evidence':[{'path':p,'sha256':v,'reason':'verified from official code'} for p,v in config['required_evidence'].items()],
            'limits':['local-only','clip-only','no-performance-claim']}


def test_changed_operator_inputs_are_blocked(tmp_path):
    c,_=modules();ws,_,_=fixture(tmp_path)
    value=json.loads((ws/c.CONFIG).read_text());value['model']='different'
    dump(ws/c.CONFIG,value)
    with pytest.raises(ValueError,match='binding'):c.read_config(ws)


def test_external_source_drift_invalidates_config(tmp_path):
    c,_=modules();ws,_,_=fixture(tmp_path)
    (tmp_path/'original.py').write_text('changed')
    with pytest.raises(ValueError,match='input'):c.read_config(ws)


@pytest.mark.parametrize('field,value',[('target','zip'),('ephemeral_storage_mib',2048),('scope_sha256','wrong'),('preserve',[]),('decision','blocked'),('limits',[])])
def test_plan_cannot_widen_scope_or_drop_limits(tmp_path,field,value):
    c,_=modules();ws,_,cfg=fixture(tmp_path);plan=valid_plan(cfg);plan[field]=value
    dump(ws/c.PLAN,plan)
    assert not c.check_plan(ws).ok


def test_plan_requires_source_evidence(tmp_path):
    c,_=modules();ws,_,cfg=fixture(tmp_path);plan=valid_plan(cfg);plan['evidence']=[]
    dump(ws/c.PLAN,plan)
    assert not c.check_plan(ws).ok
    dump(ws/c.PLAN,valid_plan(cfg))
    assert c.check_plan(ws).ok


def test_only_owned_clip_entry_can_change(tmp_path):
    c,_=modules();ws,recipe,_=fixture(tmp_path)
    Path(recipe['files'][1]['source']).write_text('fixed CLIP entry')
    c.validate_candidate(ws)
    recipe['files'][0]={'source':recipe['files'][1]['source'],'destination':'/usr/src/original.py','sha256':'x'}
    dump(ws/'storage/image_recipe.json',recipe)
    with pytest.raises(ValueError,match='pinned'):c.validate_candidate(ws)


@pytest.mark.parametrize('problem',['drop-original','base','runtime','outside-source','wrong-destination'])
def test_candidate_cannot_replace_original_runtime_or_escape_scope(tmp_path,problem):
    c,_=modules();ws,recipe,_=fixture(tmp_path)
    if problem=='drop-original':recipe['files'].pop(0)
    if problem=='base':recipe['base_image']='untrusted'
    if problem=='runtime':recipe['runtime']['user']='0'
    if problem=='outside-source':recipe['files'][1]['source']=str(tmp_path/'original.py')
    if problem=='wrong-destination':recipe['files'][1]['destination']='/opt/extensions/other'
    dump(ws/'storage/image_recipe.json',recipe)
    with pytest.raises(ValueError):c.validate_candidate(ws)


def test_existing_workspace_is_not_overwritten(tmp_path):
    c,_=modules();ws=tmp_path/'ws';ws.mkdir();(ws/'sentinel').write_text('keep')
    with pytest.raises(ValueError,match='new'):c.require_new_workspace(ws,[tmp_path/'source'])
    assert (ws/'sentinel').read_text()=='keep'


def test_workspace_cannot_overlap_inputs(tmp_path):
    c,_=modules();source=tmp_path/'source';source.mkdir()
    with pytest.raises(ValueError,match='overlap'):c.require_new_workspace(source/'candidate',[source])


def test_prepare_preserves_required_lambda_configuration(tmp_path,monkeypatch):
    c,_=modules();base,recipe,_=fixture(tmp_path)
    source=tmp_path/'official';baseline=tmp_path/'baseline';runtime=tmp_path/'runtime'
    for rel in ('machine-learning/immich_ml/main.py','machine-learning/immich_ml/pipeline.py'):
        p=source/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('official source')
    asset=baseline/'assets/sample.png';asset.parent.mkdir(parents=True);asset.write_bytes(b'test image')
    dump(baseline/'baseline-config.json',{'model':'ViT-B-32__openai','source_commit':'b'*40,
         'images':[{'file':'sample.png','sha256':c.digest(asset)}]})
    dump(baseline/'reference.json',{})
    runtime.mkdir();(runtime/'rie').write_text('test executable')
    for rel in (c.local.CASES,c.local.SCOPE,c.frozen.FACTS):dump(base/rel,{})
    raw='verification/local-hybrid/original/responses/raw.json';dump(base/raw,[])
    dump(base/c.frozen.MANIFEST,{'baseline':{'run_dir':'verification/local-hybrid/original',
                                          'evidence':{'responses/raw.json':c.digest(base/raw)}}})
    dump(base/c.lambda_image.CONFIG,{'version':1,'adapter':{'source':'pinned'},'profile':{'ephemeral_storage':2048}})
    monkeypatch.setattr(c.run_handoff,'inputs',lambda *args:({},[],[],{},{}))
    monkeypatch.setattr(c.packages,'local_image_identity',lambda ws:{'package':'clip','dir':'clip','functions':['clip-ml']})
    monkeypatch.setattr(c.packages,'capture_image_inputs',lambda *args:'a'*64)
    new=tmp_path/'new'
    c.prepare(new,base,source,baseline,baseline/'reference.json',runtime/'rie')
    assert (new/c.lambda_image.CONFIG).read_bytes()==(base/c.lambda_image.CONFIG).read_bytes()
    cfg=c.read_config(new)
    assert cfg['workspace_files'][c.lambda_image.CONFIG]==c.digest(new/c.lambda_image.CONFIG)
    assert str((c.EXAMPLE/'run_handoff.py').absolute()) in cfg['immutable_files']
    assert str((c.ROOT/'m2s-mcp-server/lambda_local_judge.py').absolute()) in cfg['immutable_files']
    assert cfg['immutable_files'][str(asset)]==c.digest(asset)
    asset.write_bytes(b'changed test image')
    with pytest.raises(ValueError,match='input changed'):c.read_config(new)


def test_acceptance_rechecks_frozen_framework_binding(tmp_path,monkeypatch):
    c,_=modules();ws,_,_=fixture(tmp_path)
    monkeypatch.setattr(c.frozen,'check_frozen',lambda ws:{'status':'ERROR','error':'frozen hybrid inputs/framework changed'})
    verdict=c.check_validation(ws)
    assert not verdict.ok and 'framework changed' in verdict.summary


def test_template_uses_existing_dispatcher_extensions_and_not_legacy_names(tmp_path):
    c,r=modules();ws,_,_=fixture(tmp_path)
    template=r.make_template(ws)
    assert [t.id for t in template.tasks]==['CLIP-P1','CLIP-I1','CLIP-BUILD','CLIP-VERIFY','CLIP-R1','CLIP-DONE']
    assert template.get('CLIP-VERIFY').deps==('CLIP-BUILD',)
    assert template.get('CLIP-R1').deps==('CLIP-VERIFY',)
    assert all(t.action not in ('run_judge','freeze_judge','final_v2') for t in template.tasks)
    assert not any('judge/' in path for t in template.tasks if t.runner=='agent' for path in t.scope)


def test_real_cli_cannot_start_models_without_explicit_flag(tmp_path,monkeypatch):
    _,r=modules()
    monkeypatch.setattr(r,'build_dispatcher',lambda *a,**kw:pytest.fail('No worker may be started'))
    assert r.main(['run','--workspace',str(tmp_path),'--token-budget','1000'])!=0


def test_custom_launcher_is_always_labelled_simulation(tmp_path):
    _,r=modules()
    assert r.execution_kind(object())=='scripted-replay'
    assert r.execution_kind(None)=='model-backed'


def test_source_profiles_and_old_templates_are_not_modified(tmp_path):
    _,r=modules();ws,_,_=fixture(tmp_path)
    from coord.template import load_template
    before=load_template('v2-split')
    r.make_template(ws)
    assert r.NAME!='v2-split'
    assert before==load_template('v2-split')
