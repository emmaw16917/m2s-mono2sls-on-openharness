"""Deterministic local image artifacts. No registry pull, installation or cloud actions."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import uuid

import local_hybrid_judge as local

RECIPE = 'storage/image_recipe.json'
RECEIPT = 'storage/image_build.json'


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def linked(path):
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def owned(ws, path):
    ws, path = Path(ws).absolute(), Path(path).absolute()
    local.require(path.is_relative_to(ws) and path.resolve().is_relative_to(ws.resolve()), 'owned artifact path escapes workspace')
    local.require(not any(linked(p) for p in (path, *path.parents)), 'linked workspace/output path is unsupported')


def safe_workspace(ws):
    for name in (RECIPE, RECEIPT, local.CONFIG, local.CASES, local.SCOPE,
                 'output/images', 'verification/local-hybrid.lock'):
        owned(ws, Path(ws)/name)


def configured(ws):
    ws=Path(ws)
    if (ws/RECIPE).exists() or (ws/RECEIPT).exists():
        return True
    try:
        cfg=local.read(ws/local.CONFIG)
        return isinstance(cfg,dict) and 'artifact_receipt' in cfg
    except (OSError,ValueError):
        return False


def inventory(context):
    result={}
    for root,dirs,files in os.walk(context,followlinks=False):
        for name in dirs+files:
            local.require(not linked(Path(root)/name), 'linked build context entry')
        for name in files:
            path=Path(root)/name;result[path.relative_to(context).as_posix()]=digest(path)
    return result


def destination(value):
    local.require(isinstance(value,str) and value.startswith('/') and not value.startswith('//')
                  and not any(c in value for c in '\\:\r\n\0'), 'invalid image destination')
    parts=value[1:].split('/')
    local.require(parts and all(p and p not in ('.','..') for p in parts), 'invalid image destination')
    reserved={'con','prn','aux','nul'} | {f'{prefix}{n}' for prefix in ('com','lpt') for n in range(1,10)}
    local.require(all(p==p.rstrip(' .') and not any(c in p for c in '<>"|?*')
                      and p.split('.')[0].casefold() not in reserved for p in parts), 'nonportable image destination')
    return PurePosixPath(value)


def read_recipe(ws):
    ws=Path(ws)
    safe_workspace(ws)
    recipe=local.read(ws/RECIPE)
    local.require(isinstance(recipe,dict) and set(recipe)=={'version','base_image','platform','files','runtime','scope_destination','policy_destination','local_hybrid'}, 'invalid image recipe keys')
    local.require(type(recipe['version']) is int and recipe['version']==1, 'unsupported image recipe version')
    local.require(isinstance(recipe['base_image'],str) and re.fullmatch(r'[a-z0-9./:_-]+@sha256:[a-f0-9]{64}',recipe['base_image']), 'base image must use a digest')
    local.require(recipe['platform']=='linux/amd64', 'only validated linux/amd64 local recipes are supported')
    from coord.packages import load_migration_scope
    local.require(load_migration_scope(ws) is not None, 'explicit migration_scope is required')
    runtime=recipe['runtime']
    local.require(isinstance(runtime,dict) and set(runtime)=={'user','workdir','env','command'}, 'invalid runtime keys')
    local.require(isinstance(runtime['user'],str) and re.fullmatch(r'[1-9][0-9]*:[1-9][0-9]*',runtime['user']), 'runtime requires numeric non-root uid:gid')
    destination(runtime['workdir'])
    local.require(runtime['workdir'].isascii() and '$' not in runtime['workdir'], 'unsupported workdir interpolation')
    local.require(isinstance(runtime['env'],dict) and all(re.fullmatch(r'[A-Z_][A-Z0-9_]*',k) and isinstance(v,str) and not any(c in v for c in '\r\n\0') for k,v in runtime['env'].items()), 'invalid environment')
    local.require(isinstance(runtime['command'],list) and runtime['command'] and all(isinstance(v,str) and v and '\0' not in v for v in runtime['command']), 'invalid command')
    local.require(all(re.fullmatch(r'[A-Za-z0-9_./:,@+= -]*',v) for v in runtime['env'].values()), 'unsupported Dockerfile environment value')
    local.require(all('$' not in v for v in runtime['command']), 'unsupported Compose command interpolation')
    paths=[destination(recipe[k]) for k in ('scope_destination','policy_destination')]
    files=recipe['files']
    local.require(isinstance(files,list) and 1<=len(files)<=10000, 'recipe files must be nonempty')
    for item in files:
        local.require(isinstance(item,dict) and set(item) in ({'source','destination','sha256'}, {'source','destination','sha256','mode'}), 'invalid file mapping')
        local.require('mode' not in item or item['mode'] in ('0644','0755'), 'unsupported file mode')
        local.require(isinstance(item['source'],str) and Path(item['source']).is_absolute(), 'source must be an absolute path')
        src=Path(item['source'])
        local.require(src.is_file() and not any(p.is_symlink() or (hasattr(p,'is_junction') and p.is_junction()) for p in (src,*src.parents)), 'source missing or linked')
        local.require(isinstance(item['sha256'],str) and re.fullmatch(r'[a-f0-9]{64}',item['sha256']) and digest(src)==item['sha256'], 'source hash differs: '+str(src))
        paths.append(destination(item['destination']))
    keys=sorted(str(p).casefold() for p in paths)
    local.require(not any(a==b or b.startswith(a+'/') for a,b in zip(keys,keys[1:])), 'overlapping or aliased image destinations')
    cfg=recipe['local_hybrid']
    required={'version','cases_sha256','commands','ports','gateway_env','image_scope_path','image_policy_path'}
    local.require(isinstance(cfg,dict) and set(cfg)==required, 'invalid hybrid settings (image ID is generated, not supplied)')
    local.require(cfg['image_scope_path']==recipe['scope_destination'] and cfg['image_policy_path']==recipe['policy_destination'], 'hybrid scope/policy paths disagree')
    local.require(isinstance(cfg.get('gateway_env'),dict) and all(isinstance(v,str) and '$' not in v for v in cfg['gateway_env'].values()), 'unsupported Compose environment interpolation')
    local.require(isinstance(cfg.get('commands'),dict) and all(isinstance(cmd,list) and all(isinstance(v,str) and '$' not in v for v in cmd) for cmd in cfg['commands'].values()), 'unsupported Compose command interpolation')
    local.read_inputs(ws, config={**cfg, "image_id": "sha256:"+"0"*64}, check_artifact=False)
    return recipe


def inputs(ws):
    ws=Path(ws)
    return {'recipe':digest(ws/RECIPE),'scope':digest(ws/local.SCOPE),'compiler':digest(__file__),
            'scope_rules':digest(Path(__file__).parent/'coord/packages.py')}


def materialize(ws,out):
    ws,out=Path(ws),Path(out)
    recipe=read_recipe(ws)
    owned(ws,out/'context')
    context=out/'context';context.mkdir()
    mappings=[(Path(i['source']),destination(i['destination']),i['sha256']) for i in recipe['files']]
    mappings += [(ws/local.SCOPE,destination(recipe['scope_destination']),digest(ws/local.SCOPE)),
                 (Path(__file__).parent/'coord/packages.py',destination(recipe['policy_destination']),digest(Path(__file__).parent/'coord/packages.py'))]
    for source,target,pinned in mappings:
        dest=context/'payload'/str(target).lstrip('/')
        dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,dest)
        local.require(digest(dest)==pinned, 'input changed during materialization')
    runtime=recipe['runtime']
    lines=['FROM m2s-base','# Generated from pinned input files; no install or network steps.','COPY payload/ /']
    lines += ['COPY --chmod='+item['mode']+' '+json.dumps(['payload'+item['destination'],item['destination']])
              for item in recipe['files'] if 'mode' in item]
    lines += ['ENV '+key+'='+json.dumps(value) for key,value in sorted(runtime['env'].items())]
    lines += ['USER '+runtime['user'],'WORKDIR '+json.dumps(runtime['workdir']),'CMD '+json.dumps(runtime['command'])]
    (context/'Dockerfile').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    files=inventory(context)
    expected={'payload/'+str(target).lstrip('/'):pinned for _,target,pinned in mappings}
    expected['Dockerfile']=digest(context/'Dockerfile')
    local.require(files==expected, 'staged file set/hash differs from recipe')
    manifest={'inputs':inputs(ws),'files':files}
    local.write(out/'context.json',manifest)
    return manifest


def unpack_base(archive_path,layout,expected_digest):
    with tarfile.open(archive_path) as archive:
        for member in archive.getmembers():
            p=PurePosixPath(member.name)
            local.require((member.isfile() or member.isdir()) and not p.is_absolute() and '..' not in p.parts
                          and ':' not in member.name and '\\' not in member.name, 'invalid OCI archive path/type')
        archive.extractall(layout,filter='data')
    local.require((layout/'oci-layout').is_file() and digest(layout/'blobs/sha256'/expected_digest)==expected_digest, 'local OCI digest mismatch')


def build_local(ws,out,recipe):
    endpoint=local.strict_json(local.docker('context','inspect'))[0]['Endpoints']['docker']['Host']
    local.require(not os.environ.get('DOCKER_HOST') and endpoint.startswith(('npipe://','unix://')), 'local Docker socket required')
    base=local.strict_json(local.docker('image','inspect',recipe['base_image']))[0]
    local.require(recipe['base_image'] in base.get('RepoDigests',[]) and base['Architecture']=='amd64' and base['Os']=='linux', 'local base image identity/platform differs')
    local.require(not base.get('Config',{}).get('OnBuild'), 'base ONBUILD instructions are unsupported')
    builder=local.docker('context','show')
    description=local.docker('buildx','inspect',builder)
    local.require(any(line.startswith('Driver:') and line.split(':',1)[1].strip()=='docker' for line in description.splitlines()), 'current local Docker engine builder required')
    scratch=out/('build-'+uuid.uuid4().hex);scratch.mkdir()
    try:
        archive=scratch/'base.tar';layout=scratch/'base'
        local.docker('image','save','--output',str(archive),recipe['base_image'],timeout=600)
        pinned=recipe['base_image'].split('@sha256:')[1]
        unpack_base(archive,layout,pinned);archive.unlink()
        binary=shutil.which('docker') or 'C:/Program Files/Docker/Docker/resources/bin/docker.exe'
        tag='m2s-artifact:'+out.name
        # Relative ASCII OCI path avoids Buildx's Windows drive/Unicode URL parsing.
        command=[binary,'buildx','build','--builder',builder,'--load','--pull=false','--network=none','--platform',recipe['platform'],
                 '--build-context',f'm2s-base=oci-layout://{layout.relative_to(out).as_posix()}:pinned@sha256:{pinned}',
                 '--tag',tag,'context']
        proc=subprocess.run(command,cwd=out,capture_output=True,encoding='utf-8',errors='replace',timeout=1800)
        (out/'build.log').write_text(proc.stdout+'\n'+proc.stderr,encoding='utf-8')
        local.require(proc.returncode==0, 'local image build failed; see build.log')
        image=local.strict_json(local.docker('image','inspect',tag))[0]
        local.require(image['Architecture']=='amd64' and image['Os']=='linux', 'output platform mismatch')
        local.write(out/'image.json',image)
        return image['Id']
    finally:
        local.require(scratch.resolve().parent==out.resolve(), 'scratch directory escaped run')
        shutil.rmtree(scratch)


def compose(config):
    services={}
    for role in local.ROLES:
        port=config['ports'][role]
        service={'image':config['image_id'],'pull_policy':'never','read_only':True,'networks':{'local':{'aliases':[role]}},
                 'cpus':1 if role=='gateway' else 2,'mem_limit':'512m' if role=='gateway' else '6g',
                 'tmpfs':['/tmp:rw,nosuid,mode=1777,size='+('256m' if role=='gateway' else '2g')],
                 'healthcheck':{'test':['CMD','python','-c',f"import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:{port}/ping',timeout=2).status==200"],'interval':'2s','timeout':'3s','retries':30}}
        if config['commands'][role]:service['command']=config['commands'][role]
        if role=='gateway':
            service['environment']=config['gateway_env']
            service['depends_on']={name:{'condition':'service_healthy'} for name in ('migrate','retain')}
        services[role]=service
    return {'services':services,'networks':{'local':{'internal':True}}}


def build(ws):
    ws=Path(ws).absolute()
    try:
        safe_workspace(ws)
        with local.workspace_lock(ws):
            doc={'status':'ERROR','scope':'local_image_artifact','error':'build started; previous receipt invalidated'}
            local.write(ws/RECEIPT,doc)
            try:
                recipe=read_recipe(ws);before=inputs(ws)
                out=ws/'output/images'/uuid.uuid4().hex;out.mkdir(parents=True)
                doc['run_dir']=out.relative_to(ws).as_posix()
                materialize(ws,out)
                image_id=build_local(ws,out,recipe)
                local.require(isinstance(image_id,str) and re.fullmatch(r'sha256:[a-f0-9]{64}',image_id), 'invalid built image ID')
                read_recipe(ws)
                local.require(inputs(ws)==before, 'inputs changed during build')
                cfg={**recipe['local_hybrid'],'image_id':image_id,'artifact_receipt':RECEIPT}
                local.write(out/'compose.yaml',compose(cfg))
                # Any previously frozen local test input must agree; never rewrite cases or scope.
                local.require(digest(ws/local.CASES)==cfg['cases_sha256'], 'fixed acceptance contract hash differs')
                local.write(ws/local.CONFIG,cfg)
                doc={'status':'PASS','scope':'local_image_artifact','image_id':image_id,'run_dir':out.relative_to(ws).as_posix(),
                     'inputs':before,'artifacts':{n:digest(out/n) for n in ('context.json','compose.yaml','image.json')},
                     'local_config_sha256':digest(ws/local.CONFIG),'cloud_ready':False}
                local.write(ws/RECEIPT,doc)
                local.read_inputs(ws)  # full existing case/scope validation, including receipt binding
            except (OSError,ValueError,RuntimeError,KeyError,TypeError,IndexError,OverflowError,tarfile.TarError,RecursionError,subprocess.SubprocessError) as exc:
                doc.update(status='ERROR',error=str(exc));local.write(ws/RECEIPT,doc)
            return doc
    except (OSError,RuntimeError,ValueError) as exc:
        return {'status':'ERROR','error':str(exc)}


def check(ws):
    ws=Path(ws).absolute()
    try:
        read_recipe(ws)
        doc=local.read(ws/RECEIPT)
        local.require(doc['status']=='PASS' and doc['cloud_ready'] is False, 'no successful local image receipt')
        local.require(doc['inputs']==inputs(ws), 'image recipe/scope/compiler changed')
        owned(ws,ws/doc['run_dir'])
        out=(ws/doc['run_dir']).resolve()
        local.require(out.is_relative_to((ws/'output/images').resolve()) and out!=(ws/'output/images').resolve(), 'invalid artifact location')
        local.require(set(doc['artifacts'])=={'context.json','compose.yaml','image.json'}, 'incomplete artifact receipt')
        for name,value in doc['artifacts'].items():
            local.require((out/name).resolve().is_relative_to(out) and digest(out/name)==value, 'artifact hash differs: '+name)
        manifest=local.read(out/'context.json');context=out/'context'
        owned(ws,context)
        actual=inventory(context)
        local.require(manifest['inputs']==doc['inputs'] and actual==manifest['files'] and actual, 'context files changed or missing')
        cfg=local.read(ws/local.CONFIG);image=local.read(out/'image.json')
        local.require(digest(ws/local.CONFIG)==doc['local_config_sha256'] and cfg['image_id']==doc['image_id']==image['Id'], 'image/acceptance identity differs')
        local.require(local.read(out/'compose.yaml')==compose(cfg), 'compose differs from runtime settings')
        return {'status':'PASS','image_id':doc['image_id'],'run_dir':doc['run_dir'],'cloud_ready':False}
    except (OSError,ValueError,KeyError,TypeError,IndexError,AttributeError,OverflowError,RecursionError) as exc:
        return {'status':'ERROR','error':str(exc)}
