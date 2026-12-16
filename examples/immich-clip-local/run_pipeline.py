"""Compile the pinned CLIP recipe and execute the FREE local artifact pipeline.

This does not run agents or invent business annotations, and is not AWS deployment.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT.parents[1]/'m2s-mcp-server'))
import image_artifacts as artifacts
import local_hybrid_judge as local
import wrap_m2s
import judge
from prepare_acceptance import build_contract


def source_recipe(source,baseline):
    source,baseline=Path(source).resolve(),Path(baseline).resolve()
    pins=local.read(ROOT/'pins.json')
    def git(*args):
        return subprocess.check_output(['git','-C',str(source),*args],text=True,encoding='utf-8').strip()
    if git('rev-parse','HEAD')!=pins['source_commit']:
        raise ValueError('official source commit differs')
    git('diff','--exit-code','HEAD','--','machine-learning/immich_ml','LICENSE')
    files=[]
    def add(src,dst):files.append({'source':str(src.resolve()),'destination':dst,'sha256':artifacts.digest(src)})
    names=git('ls-files','machine-learning/immich_ml').splitlines()
    if not names:raise ValueError('official source files not found')
    for name in names:
        src=source/name
        if src.is_symlink() or not src.resolve().is_relative_to(source):raise ValueError('source escapes checkout')
        add(src,'/usr/src/'+Path(name).relative_to('machine-learning').as_posix())
    add(source/'LICENSE','/opt/clip/IMMICH-LICENSE')
    for item in pins['files']:
        name,expected=item['path'],item['sha256']
        src=baseline/'cache/clip'/pins['model']/name
        if artifacts.digest(src)!=expected:raise ValueError('raw model hash differs: '+name)
        add(src,'/opt/clip-model/'+name)
    for name in ('clip_app.py','clip_runtime.py','hybrid_app.py','pins.json'):
        add(ROOT/name,'/opt/clip/'+name)
    return {'version':1,'base_image':pins['image'],'platform':'linux/amd64','files':files,
            'runtime':{'user':'10001:10001','workdir':'/opt/clip','command':['python','-m','uvicorn','clip_app:app','--host','0.0.0.0','--port','3003','--workers','1'],
                       'env':{'PYTHONPATH':'/opt/clip:/usr/src','MACHINE_LEARNING_CACHE_FOLDER':'/tmp/immich-clip','MACHINE_LEARNING_MODEL_REVISION':'main',
                              'MACHINE_LEARNING_REQUEST_THREADS':'1','HF_HUB_OFFLINE':'1','HF_HUB_DISABLE_TELEMETRY':'1',
                              'HF_HOME':'/tmp/hf','TRANSFORMERS_CACHE':'/tmp/hf','CUDA_CACHE_PATH':'/tmp/jit/cuda','AMD_COMGR_CACHE_DIR':'/tmp/jit/comgr','NEO_CACHE_DIR':'/tmp/jit/neo'}},
            'scope_destination':'/opt/clip/migration_scope.json','policy_destination':'/opt/clip/scope_rules.py'}


def prepare(ws,source,baseline,reference):
    ws,source,baseline,reference=map(Path,(ws,source,baseline,reference))
    if ws.exists():raise ValueError('use a NEW workspace; existing artifacts must not be overwritten')
    cases=build_contract(baseline,reference)
    recipe=source_recipe(source,baseline)
    ws.mkdir(parents=True)
    local.write(ws/local.CASES,cases)
    (ws/'storage').mkdir()
    (ws/local.SCOPE).write_bytes((ROOT/'migration_scope.json').read_bytes())
    command=['python','-m','uvicorn']
    recipe['local_hybrid']={'version':1,'cases_sha256':artifacts.digest(ws/local.CASES),
                           'commands':{'migrate':[],'retain':command+['clip_runtime:official_app','--factory','--host','0.0.0.0','--port','3003'],
                                       'gateway':command+['hybrid_app:configured_app','--factory','--host','0.0.0.0','--port','3004']},
                           'ports':{'migrate':3003,'retain':3003,'gateway':3004},
                           'gateway_env':{'M2S_CLIP_URL':'http://migrate:3003','M2S_RETAINED_URL':'http://retain:3003'},
                           'image_scope_path':recipe['scope_destination'],'image_policy_path':recipe['policy_destination']}
    local.write(ws/artifacts.RECIPE,recipe)
    artifacts.read_recipe(ws)
    return ws


def run(ws,source,baseline,reference):
    ws=prepare(ws,source,baseline,reference)
    result={'status':'ERROR','scope':'local_recipe_pipeline','cloud_ready':False,'stages':{}}
    try:
        result['stages']['analysis']=wrap_m2s.analyze(str(Path(source).resolve()/'machine-learning'),str(ws))
        print('Source analysis complete; business annotations remain required.',flush=True)
        built=artifacts.build(ws);result['stages']['image']=built
        if built['status']!='PASS':raise ValueError(built.get('error','image build failed'))
        print('Generated local image/context/compose: '+built['image_id'],flush=True)
        result['stages']['acceptance']=judge.run_judge(ws,mode='local-hybrid')
        if result['stages']['acceptance']['status']!='PASS':raise ValueError('local hybrid acceptance failed')
        result['status']='PASS'
    except (ValueError,RuntimeError,OSError) as exc:
        result['error']=str(exc)
    local.write(ws/'verification/local_pipeline.json',result)
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('workspace','source','baseline','reference'):parser.add_argument('--'+name,type=Path,required=True)
    args=parser.parse_args()
    result=run(args.workspace,args.source,args.baseline,args.reference)
    print(json.dumps({'status':result['status'],'scope':result['scope'],'cloud_ready':False,'error':result.get('error')},ensure_ascii=False))
    raise SystemExit(0 if result['status']=='PASS' else 1)
