"""Free independent CLIP handoff check; never changes or runs the Agent pipeline.

Consumes a previously verified Lambda workspace. Creates only owned local Docker
containers/network, runs the official Node ML client inside that network, and keeps
raw evidence in a NEW directory. No registry pulls, model APIs, AWS or credentials.
"""
import argparse
import base64
from email import policy
from email.parser import BytesParser
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT.parents[1]/'m2s-mcp-server'))
import image_artifacts as artifacts
import local_hybrid_judge as local
import hybrid_contract as contract
import lambda_image
import lambda_local_judge as rie
from prepare_acceptance import build_contract

LABEL='m2s.clip-handoff'
LIMITS={'scope':'clip_local_lambda_handoff','aws_validated':False,'full_agent_pipeline_verified':False,
        'pipeline_gate_released':False,'full_immich_server_verified':False}


def new_output(path):
    path=Path(path).absolute()
    artifacts.owned(path,path)
    local.require(not path.exists(),'Use a new output directory; previous evidence is never overwritten')
    path.mkdir(parents=True,exist_ok=False)
    return path


def verify_no_ports(inspect):
    local.require(all(not item['HostConfig'].get('PortBindings') and not item['HostConfig'].get('PublishAllPorts')
                      and not any(item['NetworkSettings'].get('Ports',{}).values()) for item in inspect),'Handoff containers must not publish host ports')


def json_lines(log,key):
    values=[local.strict_json(line) for line in log.splitlines() if line.startswith('{')]
    return [value for value in values if isinstance(value,dict) and key in value]


def validate_chain(cases,observations,route_log,bridge_log,rie_log):
    value=local.evaluate(cases,observations,json_lines(route_log,'m2s_route'))
    local.require(value['status']=='PASS','HTTP route/vector comparison failed: '+str(value))
    events=json_lines(bridge_log,'m2s_lambda_bridge')
    migrating=[(c,r) for c,r in zip(cases,observations) if c['destination']=='migrate']
    local.require(len(events)==len(migrating),'bridge invocation count differs')
    for case,row in migrating:
        matches=[e for e in events if e['path']==case['request']['path'] and e['method']==case['request']['method']]
        local.require(len(matches)==1,'bridge route is missing/duplicated')
        item=matches[0]
        local.require(item['request_sha256']==local.sha(local.decode(case['request']['body_b64']))
                      and item['response_sha256']==local.sha(local.decode(row['body_b64'])) and item['status']==row['status'],
                      'bridge bytes/status differ from the gateway')
    local.require(rie_log.count('INVOKE RTDONE(status: success')==len(migrating),'RIE invocation completion count differs')
    return value


def validate_client_routes(data,bridge_log):
    requests=[r for r in data['requests'] if r['label']=='hybrid']
    local.require(data.get('status')=='PASS' and len(requests)==7,'Seven official hybrid calls are required')
    events=[e for e in json_lines(bridge_log,'m2s_lambda_bridge') if e['path']=='/predict']
    local.require(len(events)==len(requests),'Official client bridge count differs')
    for row,event in zip(requests,events):
        local.require(all(row[k]==event[k] for k in ('method','path','request_sha256','response_sha256','status')),
                      'Official client did not traverse the Lambda bridge')
    return {'status':'PASS','cases':7,'max_abs_diff':max(row['max_abs_diff'] for row in data['results'])}


def validate_fault(clip,retained):
    local.require(clip['status']==502 and retained['status']==200,'Lambda outage must be visible while retained route stays available')
    return {'status':'PASS','clip_status':502,'retained_health_status':200,'fallback':False}


def case_identity(case):
    """Multipart boundaries are random; every actual part still has to match."""
    request=case['request'];headers={k.lower():v for k,v in request['headers'].items()}
    body=local.decode(request['body_b64']); mime=headers.get('content-type','')
    payload=local.sha(body)
    if mime.startswith('multipart/form-data;'):
        message=BytesParser(policy=policy.default).parsebytes(('Content-Type: '+mime+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+body)
        local.require(message.is_multipart() and not any(p.defects for p in message.walk()),'Incomplete multipart fixture')
        payload=[{'headers':list(p.raw_items()),'sha256':local.sha(p.get_payload(decode=True))} for p in message.iter_parts()]
        headers['content-type']=message.get_content_type()
    return {**case,'request':{**request,'headers':headers,'body_b64':payload}}


def prepare_profile(ws,out):
    """A derived CLIP artifact; never rewrite the base compiler/config/template."""
    source=ws/lambda_image.TEMPLATE
    template=local.read(source)
    base_metadata=template['Metadata']
    profile={'ephemeral_storage_mib':4096,'base_template_sha256':artifacts.digest(source),
             'local_image_id':base_metadata['M2S']['local_image_id'],**LIMITS,
             'reason':'2 GiB fills during official text-first then image model graph preparation',
             'base_metadata':base_metadata}
    template['Resources']['ClipFunction']['Properties']['EphemeralStorage']['Size']=profile['ephemeral_storage_mib']
    template['Metadata']={'M2SHandoff':profile}
    template['Parameters']['ImageUri']['Description']=template['Parameters']['ImageUri']['Description'].replace('Metadata.M2S.local_image_id','Metadata.M2SHandoff.local_image_id')
    template['Description']='CLIP local handoff profile: 4 GiB temp storage; ECR/AWS validation still required.'
    local.write(out/'template.yaml',template)
    profile={**profile,'template_sha256':artifacts.digest(out/'template.yaml')}
    local.write(out/'handoff-profile.json',profile)
    return profile


def inputs(ws,source,baseline,reference,rie_path):
    for result in (lambda_image.check(ws),contract.check_frozen(ws)):
        local.require(result['status']=='PASS','Existing artifact/frozen baseline is invalid: '+str(result.get('error')))
    rie_info=rie._rie(rie_path,rie.RIE_SHA256)
    cfg,cases,scope=local.read_inputs(ws)
    local.require([case_identity(c) for c in cases]==[case_identity(c) for c in build_contract(baseline,reference)],
                  'Cases must match the pinned official CLIP baseline')
    repository=source/'server/src/repositories/machine-learning.repository.ts'
    local.require(artifacts.digest(repository)=='f4d8564b05322c9ee264406160fc4b50c7f66a6b92f672f480a28dbf53e1d4f2','Official ML Repository hash differs')
    manifest=local.read(ws/contract.MANIFEST)
    originals=local.read(ws/manifest['baseline']['run_dir']/'responses/raw.json')
    local.require([r['id'] for r in originals]==[c['id'] for c in cases],'Frozen baseline cases differ')
    paths=[ws/local.CASES,ws/local.CONFIG,ws/contract.MANIFEST,ws/artifacts.RECIPE,ws/artifacts.RECEIPT,
           repository,baseline/'baseline-config.json',reference,rie_path,
           *(ROOT/name for name in ('run_handoff.py','lambda_bridge.py','official_client.cjs','handoff_probe.py'))]
    fingerprint={str(p):artifacts.digest(p) for p in paths}
    return cfg,cases,originals,rie_info,fingerprint


def run(workspace,source,baseline,reference,rie_path,output,node_image):
    ws=Path(workspace).absolute(); source=Path(source).absolute(); baseline=Path(baseline).absolute()
    reference=Path(reference).absolute(); rie_path=Path(rie_path).absolute()
    out=new_output(output); token=uuid.uuid4().hex
    result={'status':'ERROR',**LIMITS,'run_token':token,'stages':{}}
    local.write(out/'summary.json',{**result,'error':'New run in progress'})
    containers={}; network=None; cleanup={'containers_removed':[],'network_removed':None,'errors':[]}
    def save(name,value): local.write(out/name,value)
    def logs(role): return local.docker('logs',containers[role])
    try:
        print('Checking pinned inputs',flush=True)
        cfg,cases,originals,rie_info,fingerprint=inputs(ws,source,baseline,reference,rie_path)
        save('inputs.json',fingerprint); save('cases.json',cases)
        profile=prepare_profile(ws,out)
        fingerprint[str(out/'template.yaml')]=profile['template_sha256']
        fixtures=out/'fixtures';fixtures.mkdir()
        for name in ('lambda_bridge.py','official_client.cjs','handoff_probe.py'):
            shutil.copyfile(ROOT/name,fixtures/name)
        shutil.copyfile(source/'server/src/repositories/machine-learning.repository.ts',fixtures/'official-repository.ts')
        image=local.strict_json(local.docker('image','inspect',cfg['image_id']))
        save('image.inspect.json',image)
        node_inspect=local.strict_json(local.docker('image','inspect',node_image))
        save('node-image.inspect.json',node_inspect)
        node_id=node_inspect[0]['Id']
        endpoint=local.strict_json(local.docker('context','inspect'))[0]['Endpoints']['docker']['Host']
        local.require(not os.environ.get('DOCKER_HOST') and endpoint.startswith(('npipe://','unix://')),'Local Docker socket required')
        network=local.docker('network','create','--internal','--label',LABEL+'='+token,'m2s-clip-handoff-'+token[:12])
        recipe=local.read(ws/artifacts.RECIPE)
        def create(role,command,*,env=(),mounts=(),entry=None,memory='6g',image_id=None,start=True,tmp='2g'):
            args=['create','--pull=never','--network',network,'--network-alias',role,'--read-only','--user',recipe['runtime']['user'],
                  '--cpus=2','--memory='+memory,'--memory-swap='+memory,'--pids-limit=256','--cap-drop=ALL','--security-opt=no-new-privileges',
                  '--no-healthcheck','--label',LABEL+'='+token,'--tmpfs','/tmp:rw,nosuid,mode=1777,size='+tmp]
            for value in env: args+=['--env',value]
            for src,dest in mounts:
                local.require(',' not in str(src),'Comma in Docker mount source')
                args+=['--mount',f'type=bind,source={src},target={dest},readonly']
            if entry: args+=['--entrypoint',entry]
            args+=[image_id or cfg['image_id'],*command]
            containers[role]=local.docker(*args)
            if start: local.docker('start',containers[role])
            verify_no_ports(local.strict_json(local.docker('inspect',containers[role])))
            return containers[role]
        print('Starting local Lambda, retained ML, bridge and router',flush=True)
        create('lambda',rie.runtime_command(image[0],recipe),entry=rie.RIE_TARGET,
               mounts=[(rie_path,rie.RIE_TARGET)],env=['AWS_LAMBDA_FUNCTION_TIMEOUT=120','AWS_LAMBDA_FUNCTION_MEMORY_SIZE=6144'],
               tmp=str(profile['ephemeral_storage_mib'])+'m')
        # Both model loading orders need headroom during official graph preparation.
        create('retain',cfg['commands']['retain'],tmp='4g')
        create('bridge',['python','/m2s-handoff/fixtures/lambda_bridge.py'],mounts=[(fixtures,'/m2s-handoff/fixtures')],memory='512m')
        create('gateway',cfg['commands']['gateway'],memory='512m',mounts=[(fixtures,'/m2s-handoff/fixtures')],
               env=['M2S_CLIP_URL=http://bridge:8081','M2S_RETAINED_URL=http://retain:3003'])
        def request(host,req):
            local.write(fixtures/'request.json',{'host':host,'port':3004 if host=='gateway' else 3003,'request':req})
            return local.strict_json(local.docker('exec',containers['gateway'],'python','/m2s-handoff/fixtures/handoff_probe.py',
                                                '/m2s-handoff/fixtures/request.json',timeout=190))
        # Wait only for listeners; no readiness request is counted as inference.
        probe="import socket,time;\ndeadline=time.monotonic()+180\nwhile True:\n try:\n  s=socket.create_connection(('127.0.0.1',8080),1);s.close();break\n except OSError:\n  if time.monotonic()>deadline: raise\n  time.sleep(.5)"
        local.docker('exec',containers['lambda'],'python','-c',probe,timeout=190)
        health={'method':'GET','path':'/ping?m2s_readiness=1','body_b64':'','headers':{}}
        for host in ('retain','gateway'):
            deadline=time.monotonic()+180
            while True:
                try:
                    if request(host,health)['status']==200: break
                except (OSError,http.client.HTTPException,RuntimeError): pass
                local.require(time.monotonic()<deadline,'Local services did not become ready')
                time.sleep(.5)
        print('Running all 18 frozen HTTP cases through the Lambda handoff',flush=True)
        observations=[]
        for case,old in zip(cases,originals):
            actual=request('gateway',case['request'])
            original=old['original']
            # Compare to immutable old original, not a fresh co-drifting target.
            local.compare_response(case,actual,original)
            observations.append({'id':case['id'],**actual,'original':original})
            save('responses.json',observations)
        logset={role:logs(role) for role in ('gateway','bridge','lambda')}
        for role,text in logset.items(): (out/(role+'-cases.log')).write_text(text,encoding='utf-8')
        result['stages']['frozen_cases']=validate_chain(cases,observations,logset['gateway'],logset['bridge'],logset['lambda'])
        print('Running official ML Repository image/text methods',flush=True)
        config=local.read(baseline/'baseline-config.json'); oracle=local.read(reference)
        (fixtures/'assets').mkdir()
        for im in config['images']: shutil.copyfile(baseline/'assets'/im['file'],fixtures/'assets'/im['file'])
        local.write(fixtures/'client-config.json',{**config,'repository':'/m2s-handoff/fixtures/official-repository.ts',
                                  'assets':'/m2s-handoff/fixtures/assets','vectors':oracle['vectors'],
                                  'hybrid':'http://gateway:3004/','original':'http://retain:3003/'})
        create('client',['/m2s-handoff/fixtures/official_client.cjs','/m2s-handoff/fixtures/client-config.json'],
               entry='/var/lang/bin/node',mounts=[(fixtures,'/m2s-handoff/fixtures')],memory='512m',image_id=node_id,start=False)
        # Attach only stdout for JSON; keep stderr separately in the final Docker log.
        binary=shutil.which('docker') or 'C:/Program Files/Docker/Docker/resources/bin/docker.exe'
        proc=subprocess.run([binary,'start','--attach',containers['client']],capture_output=True,encoding='utf-8',errors='replace',timeout=180*14+30)
        (out/'client.stderr.log').write_text(proc.stderr,encoding='utf-8')
        client_state=local.strict_json(local.docker('inspect',containers['client']))[0]['State']
        local.require(proc.returncode==0 and client_state['ExitCode']==0 and not client_state['Running'],
                      'Official client failed: '+'\n'.join(line[:250] for line in proc.stderr.splitlines()[:6]))
        client=local.strict_json(proc.stdout);save('client-results.json',client)
        result['stages']['official_client']=validate_client_routes(client,logs('bridge'))
        local.require(logs('lambda').count('INVOKE RTDONE(status: success')==17,'Expected 17 real RIE invocations')
        print('Checking fresh Lambda with text arriving before image',flush=True)
        local.docker('stop','--time','2',containers['lambda'])
        local.docker('start',containers['lambda'])
        local.docker('exec',containers['lambda'],'python','-c',probe,timeout=190)
        cold=[]
        for cid in ('cat-text','cat-image'):
            case=next(c for c in cases if c['id']==cid)
            req={**case['request'],'path':'/predict?m2s_cold='+cid}
            actual=request('gateway',req)
            save('cold-order-responses.json',cold+[{'id':cid,**actual}])
            original=next(row['original'] for row in originals if row['id']==cid)
            difference=local.compare_response(case,actual,original)
            cold.append({'id':cid,**actual,'max_abs_diff':difference})
        result['stages']['cold_text_first']={'status':'PASS','cases':2,'max_abs_diff':max(row['max_abs_diff'] for row in cold)}
        print('Checking visible Lambda failure and retained-route availability',flush=True)
        local.docker('stop','--time','2',containers['lambda'])
        stopped=local.strict_json(local.docker('inspect',containers['lambda']))
        local.require(stopped[0]['State']['Running'] is False,'Lambda fault was not activated')
        save('lambda-stopped.inspect.json',stopped)
        chosen=next(c for c in cases if c['destination']=='migrate' and 'vector' in c['expect'])
        fault_request={**chosen['request'],'path':'/predict?m2s_fault=lambda-stopped'}
        fault=request('gateway',fault_request)
        health['path']='/ping?m2s_fault=retained-check'
        retained=request('gateway',health)
        result['stages']['outage']=validate_fault(fault,retained);save('fault-responses.json',{'clip':fault,'retained':retained})
        local.require(fingerprint=={p:artifacts.digest(p) for p in fingerprint},'Inputs changed during handoff test')
        # Recheck immutable artifact inputs/model files after inference as well.
        local.require(lambda_image.check(ws)['status']=='PASS','Candidate changed during handoff test')
        result['status']='PASS'
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        result['error']=str(exc)
    finally:
        for role,container in containers.items():
            try:
                (out/(role+'.log')).write_text(local.docker('logs',container),encoding='utf-8')
                save(role+'.inspect.json',local.strict_json(local.docker('inspect',container)))
            except Exception as exc: cleanup['errors'].append(role+' evidence: '+str(exc))
            try:
                local.docker('rm','--force',container);cleanup['containers_removed'].append(container)
            except Exception as exc: cleanup['errors'].append(role+' cleanup: '+str(exc))
        if network:
            try: save('network.inspect.json',local.strict_json(local.docker('network','inspect',network)))
            except Exception as exc: cleanup['errors'].append('network evidence: '+str(exc))
            try:
                local.docker('network','rm',network);cleanup['network_removed']=network
            except Exception as exc: cleanup['errors'].append('network cleanup: '+str(exc))
        save('cleanup.json',cleanup)
        if cleanup['errors']:
            result['status']='ERROR';result['cleanup_errors']=cleanup['errors']
        result['evidence']={p.relative_to(out).as_posix():artifacts.digest(p) for p in out.rglob('*') if p.is_file() and p.name!='summary.json'}
        save('summary.json',result)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('workspace','source','baseline','reference','rie','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--node-image',default='public.ecr.aws/lambda/nodejs:22-x86_64',help='Already cached Node 22.14+ Lambda image; never pulled')
    args=parser.parse_args()
    try:
        result=run(args.workspace,args.source,args.baseline,args.reference,args.rie,args.output,args.node_image)
    except (OSError,ValueError) as exc: result={'status':'ERROR',**LIMITS,'error':str(exc)}
    print(json.dumps({k:v for k,v in result.items() if k!='evidence'},ensure_ascii=False))
    return 0 if result['status']=='PASS' else 1


if __name__=='__main__': raise SystemExit(main())
