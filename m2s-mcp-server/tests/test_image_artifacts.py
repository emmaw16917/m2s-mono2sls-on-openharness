import copy
import hashlib
import importlib
import json
import sys
from pathlib import Path

import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import gates


def api():
    assert importlib.util.find_spec('image_artifacts'), 'image artifact compiler is not implemented'
    return importlib.import_module('image_artifacts')


def put(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(value),encoding='utf-8')


def fixture(tmp_path):
    ws=tmp_path/'ws';source=tmp_path/'source.py';source.write_text('print("local")\n')
    scope={'version':1,'default_action':'retain','retained_service':'original','routes':[{'id':'clip','method':'POST','path':'/predict','selector':{'body_field':'entries','encoding':'json','allowed_tasks':[['clip','textual']]}}]}
    put(ws/'storage/migration_scope.json',scope)
    recipe={'version':1,'base_image':'example/runtime@sha256:'+'a'*64,'platform':'linux/amd64',
            'files':[{'source':str(source),'destination':'/app/main.py','sha256':hashlib.sha256(source.read_bytes()).hexdigest()}],
            'runtime':{'user':'10001:10001','workdir':'/app','env':{'OFFLINE':'1'},'command':['python','/app/main.py']},
            'scope_destination':'/app/scope.json','policy_destination':'/app/scope_rules.py',
            'local_hybrid':{'version':1,'cases_sha256':'b'*64,'commands':{'migrate':[],'retain':['python','original.py'],'gateway':['python','gateway.py']},'ports':{'migrate':3003,'retain':3003,'gateway':3004},'gateway_env':{},'image_scope_path':'/app/scope.json','image_policy_path':'/app/scope_rules.py'}}
    from test_local_hybrid_judge import sample
    put(ws/'judge/local_hybrid_cases.json',sample()[0])
    recipe['local_hybrid']['cases_sha256']=hashlib.sha256((ws/'judge/local_hybrid_cases.json').read_bytes()).hexdigest()
    put(ws/'storage/image_recipe.json',recipe)
    return ws,recipe,source


def test_materialize_copies_pinned_bytes_and_canonical_scope(tmp_path):
    ws,recipe,source=fixture(tmp_path);out=ws/'output/images/test';out.mkdir(parents=True)
    manifest=api().materialize(ws,out)
    context=out/'context'
    assert (context/'payload/app/main.py').read_bytes()==source.read_bytes()
    assert (context/'payload/app/scope.json').read_bytes()==(ws/'storage/migration_scope.json').read_bytes()
    dockerfile=(context/'Dockerfile').read_text()
    assert 'FROM m2s-base' in dockerfile and 'RUN ' not in dockerfile and 'COPY payload/ /' in dockerfile
    assert manifest['files']['payload/app/main.py']==recipe['files'][0]['sha256']


@pytest.mark.parametrize('problem',['traversal','relative','newline','overlap','scope-collision','wrong-sha','tag-only','env-injection','empty','image-override'])
def test_invalid_recipe_fails_before_outputs(tmp_path,problem):
    ws,recipe,source=fixture(tmp_path)
    if problem=='traversal':recipe['files'][0]['destination']='/app/../escape'
    elif problem=='relative':recipe['files'][0]['destination']='app/main.py'
    elif problem=='newline':recipe['runtime']['workdir']='/app\nRUN bad'
    elif problem=='overlap':recipe['files'].append({**recipe['files'][0],'destination':'/app/main.py/child'})
    elif problem=='scope-collision':recipe['files'][0]['destination']='/app/scope.json'
    elif problem=='wrong-sha':recipe['files'][0]['sha256']='f'*64
    elif problem=='tag-only':recipe['base_image']='example/runtime:latest'
    elif problem=='env-injection':recipe['runtime']['env']={'A\nRUN bad':'x'}
    elif problem=='empty':recipe['files']=[]
    else:recipe['local_hybrid']['image_id']='sha256:'+'e'*64
    put(ws/'storage/image_recipe.json',recipe)
    with pytest.raises(ValueError):api().read_recipe(ws)
    assert not (ws/'output').exists()


def test_local_recipe_does_not_enable_existing_apps(tmp_path):
    assert gates.check_image_artifacts(tmp_path)==[]


def test_missing_build_is_not_accepted(tmp_path):
    ws,*_=fixture(tmp_path)
    assert api().check(ws)['status']=='ERROR'
    assert gates.check_image_artifacts(ws)[0]['severity']=='ERROR'


def test_source_change_invalidates_materialized_context(tmp_path):
    ws,_,source=fixture(tmp_path);out=ws/'output/images/test';out.mkdir(parents=True)
    api().materialize(ws,out);source.write_text('changed')
    with pytest.raises(ValueError):api().read_recipe(ws)


def test_prepare_does_not_overwrite_existing_context(tmp_path):
    ws,*_=fixture(tmp_path);out=ws/'output/images/test';out.mkdir(parents=True)
    api().materialize(ws,out)
    with pytest.raises((ValueError,FileExistsError)):api().materialize(ws,out)


def test_failed_build_invalidates_old_receipt_and_cleans_only_scratch(tmp_path,monkeypatch):
    ws,*_=fixture(tmp_path);put(ws/'storage/image_build.json',{'status':'PASS'})
    def fail(*a,**kw):raise RuntimeError('Docker unavailable')
    monkeypatch.setattr(api(),'build_local',fail)
    result=api().build(ws)
    assert result['status']=='ERROR'
    assert json.loads((ws/'storage/image_build.json').read_text())['status']=='ERROR'
    assert not (ws/'storage/local_hybrid.json').exists()


def test_whole_local_entry_exists():
    assert (Path(__file__).resolve().parents[2]/'examples/immich-clip-local/run_pipeline.py').is_file()

def successful_build(tmp_path,monkeypatch):
    ws,recipe,source=fixture(tmp_path)
    def fake(ws,out,recipe):
        put(out/'image.json',{'Id':'sha256:'+'c'*64,'Architecture':'amd64','Os':'linux'})
        return 'sha256:'+'c'*64
    monkeypatch.setattr(api(),'build_local',fake)
    assert api().build(ws)['status']=='PASS'
    return ws,source


@pytest.mark.parametrize('change',['source','recipe','context','extra-context','compose','identity','receipt','deleted-recipe'])
def test_changed_artifacts_or_inputs_are_rejected(tmp_path,monkeypatch,change):
    ws,source=successful_build(tmp_path,monkeypatch);m=api();doc=json.loads((ws/'storage/image_build.json').read_text());out=ws/doc['run_dir']
    assert m.check(ws)['status']=='PASS'
    if change=='source':source.write_text('changed')
    elif change=='recipe':(ws/'storage/image_recipe.json').write_text((ws/'storage/image_recipe.json').read_text()+' ')
    elif change=='deleted-recipe':(ws/'storage/image_recipe.json').unlink()
    elif change=='context':(out/'context/payload/app/main.py').write_text('changed')
    elif change=='extra-context':(out/'context/extra.txt').write_text('extra')
    elif change=='compose':(out/'compose.yaml').write_text('{}')
    elif change=='identity':put(ws/'storage/local_hybrid.json',{'image_id':'sha256:'+'d'*64})
    else:put(ws/'storage/image_build.json',{'status':'PASS'})
    assert m.check(ws)['status']=='ERROR'
    assert gates.check_image_artifacts(ws)[0]['severity']=='ERROR'


def test_generated_compose_uses_built_id_without_ports_or_download(tmp_path,monkeypatch):
    ws,_=successful_build(tmp_path,monkeypatch);doc=json.loads((ws/'storage/image_build.json').read_text())
    config=json.loads((ws/doc['run_dir']/'compose.yaml').read_text())
    assert config['networks']['local']['internal'] is True
    assert all(x['image']==doc['image_id'] and x['pull_policy']=='never' and 'ports' not in x and x['read_only'] for x in config['services'].values())


def test_clip_recipe_uses_existing_list_of_pinned_raw_models(tmp_path,monkeypatch):
    root=Path(__file__).resolve().parents[2]/'examples/immich-clip-local';monkeypatch.syspath_prepend(str(root))
    import run_pipeline as p
    source=tmp_path/'source';baseline=tmp_path/'baseline';recipe=tmp_path/'recipe'
    for path in (source/'machine-learning/immich_ml/a.py',source/'LICENSE',baseline/'cache/clip/model/file.onnx',*(recipe/n for n in ('clip_app.py','clip_runtime.py','hybrid_app.py','pins.json'))):
        path.parent.mkdir(parents=True,exist_ok=True);path.write_text('fixture')
    model=baseline/'cache/clip/model/file.onnx'
    put(recipe/'pins.json',{'source_commit':'abc','image':'example/runtime@sha256:'+'a'*64,'model':'model','files':[{'path':'file.onnx','sha256':hashlib.sha256(model.read_bytes()).hexdigest()}]})
    monkeypatch.setattr(p,'ROOT',recipe)
    def git(args,**kw):
        if 'rev-parse' in args:return 'abc'
        if 'ls-files' in args:return 'machine-learning/immich_ml/a.py'
        return ''
    monkeypatch.setattr(p.subprocess,'check_output',git)
    result=p.source_recipe(source,baseline)
    assert len(result['files'])==7
    assert any(x['destination']=='/opt/clip-model/file.onnx' for x in result['files'])

@pytest.mark.parametrize('bad',['/app/MAIN.py','/app/main.py.','/app/main.py ','/app/CON','/app/name?.py'])
def test_portable_staging_rejects_ambiguous_windows_names(tmp_path,bad):
    ws,recipe,_=fixture(tmp_path);recipe['files'].append({**recipe['files'][0],'destination':bad});put(ws/'storage/image_recipe.json',recipe)
    with pytest.raises(ValueError):api().read_recipe(ws)


def test_base_onbuild_is_rejected_before_export(tmp_path,monkeypatch):
    ws,recipe,_=fixture(tmp_path);out=ws/'output/images/test';out.mkdir(parents=True)
    def docker(*args,**kwargs):
        if args[:2]==('context','inspect'):return json.dumps([{'Endpoints':{'docker':{'Host':'npipe://local'}}}])
        if args[:2]==('image','inspect'):return json.dumps([{'RepoDigests':[recipe['base_image']],'Architecture':'amd64','Os':'linux','Config':{'OnBuild':['RUN hidden']}}])
        if args[:2]==('context','show'):return 'default'
        if args[:2]==('buildx','inspect'):return 'Driver: docker'
        pytest.fail('must reject before export/build')
    monkeypatch.delenv('DOCKER_HOST',raising=False);monkeypatch.setattr(api().local,'docker',docker)
    with pytest.raises(ValueError,match='ONBUILD'):api().build_local(ws,out,recipe)


def test_linked_output_directory_cannot_escape_workspace(tmp_path,monkeypatch):
    ws,*_=fixture(tmp_path);external=tmp_path/'external';external.mkdir()
    try:(ws/'output').symlink_to(external,target_is_directory=True)
    except OSError:pytest.skip('symlink privilege unavailable')
    monkeypatch.setattr(api(),'build_local',lambda *args: pytest.fail('must reject redirected output'))
    assert api().build(ws)['status']=='ERROR'
    assert list(external.iterdir())==[]


def test_linked_context_file_is_rejected_even_with_identical_bytes(tmp_path,monkeypatch):
    ws,source=successful_build(tmp_path,monkeypatch);doc=json.loads((ws/'storage/image_build.json').read_text())
    target=ws/doc['run_dir']/'context/payload/app/main.py';target.unlink()
    try:target.symlink_to(source)
    except OSError:pytest.skip('symlink privilege unavailable')
    assert api().check(ws)['status']=='ERROR'

def test_deleting_recipe_and_receipt_cannot_downgrade_generated_config(tmp_path,monkeypatch):
    ws,_=successful_build(tmp_path,monkeypatch)
    (ws/'storage/image_recipe.json').unlink();(ws/'storage/image_build.json').unlink()
    assert gates.check_image_artifacts(ws)[0]['severity']=='ERROR'
    with pytest.raises(ValueError,match='image artifacts'):api().local.read_inputs(ws)


@pytest.mark.parametrize('where,value',[('env','$HOSTNAME'),('env','中文'),('command','$HOME'),('workdir','/app/$HOME'),('gateway_env','$HOME')])
def test_recipe_rejects_unsupported_dsl_interpolation(tmp_path,where,value):
    ws,recipe,_=fixture(tmp_path)
    if where=='env':recipe['runtime']['env']['A']=value
    elif where=='command':recipe['runtime']['command'].append(value)
    elif where=='workdir':recipe['runtime']['workdir']=value
    else:recipe['local_hybrid']['gateway_env']['A']=value
    put(ws/'storage/image_recipe.json',recipe)
    with pytest.raises(ValueError):api().read_recipe(ws)


def test_output_link_check_precedes_lock_and_write(tmp_path,monkeypatch):
    ws,*_=fixture(tmp_path);original=Path.is_symlink
    monkeypatch.setattr(Path,'is_symlink',lambda p: p==ws/'output' or original(p))
    assert api().build(ws)['status']=='ERROR'
    assert not (ws/'verification').exists()


@pytest.mark.parametrize('mode',['0755','0644'])
def test_explicit_file_mode_compiles_without_shell(tmp_path,mode):
    ws,recipe,_=fixture(tmp_path)
    recipe['files'][0]['mode']=mode
    put(ws/'storage/image_recipe.json',recipe)
    out=ws/'output/images/mode';out.mkdir(parents=True)
    api().materialize(ws,out)
    dockerfile=(out/'context/Dockerfile').read_text()
    assert 'COPY --chmod='+mode+' ["payload/app/main.py", "/app/main.py"]' in dockerfile
    assert 'RUN ' not in dockerfile

@pytest.mark.parametrize('mode',['0777','4755',755,True,None,'0755\\nRUN bad'])
def test_unapproved_file_modes_rejected(tmp_path,mode):
    ws,recipe,_=fixture(tmp_path)
    recipe['files'][0]['mode']=mode
    put(ws/'storage/image_recipe.json',recipe)
    with pytest.raises(ValueError):api().read_recipe(ws)
