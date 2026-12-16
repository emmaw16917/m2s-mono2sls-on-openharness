"""Pinned inputs and independent acceptance for the optional CLIP team.

This scope is fixed CLIP runtime adaptation or entry generation, not arbitrary migration.
No legacy judge PASS is imported or produced. Original oracle bytes are copied;
candidate evidence must be generated afresh by the independent handoff runner.
"""
from __future__ import annotations

from pathlib import Path
import shutil
import sys

ROOT=Path(__file__).resolve().parents[2]
EXAMPLE=ROOT/'examples/immich-clip-local'
sys.path.insert(0,str(EXAMPLE))
import run_handoff
import image_artifacts as artifacts
import local_hybrid_judge as local
import hybrid_contract as frozen
import lambda_image
from coord.checks import CheckResult
from coord import packages

CONFIG='storage/clip_team_inputs.json'
BINDING='coord/clip_team_inputs_binding.json'
PLAN='storage/clip_plan.json'
REVIEW='storage/clip_review.json'
VALID='verification/clip_team_validation.json'
CURRENT='coord/clip_team_validation_current.json'
RESULT='verification/clip_team_result.json'
OWN='output/image_sources/clip'
ENTRY='/opt/clip/clip_app.py'
GENERATION_STUB='raise RuntimeError("CLIP entry has not been generated")\n'
LIMITS={'scope':'clip_optional_team_local','aws_validated':False,'legacy_pipeline_verified':False,
        'full_immich_verified':False,'performance_verified':False}
digest=artifacts.digest
read=local.read
write=local.write
require=local.require


def owned(ws,relative):
    path=Path(ws)/relative
    artifacts.owned(ws,path)
    return path


def seal_inputs(ws,config):
    """Operator preparation only; workers cannot write either of these paths."""
    ws=Path(ws).absolute()
    for name in (CONFIG,BINDING):
        require(not owned(ws,name).exists(),'inputs are already sealed')
    write(ws/CONFIG,config)
    write(ws/BINDING,{'sha256':digest(ws/CONFIG)})


def read_config(ws):
    ws=Path(ws).absolute()
    require(digest(owned(ws,CONFIG))==read(owned(ws,BINDING))['sha256'],'operator input binding changed')
    cfg=read(ws/CONFIG)
    require(cfg.get('schema')==1,'unknown CLIP input schema')
    require(cfg.get('implementation_mode','adapt') in ('adapt','generate'),'unknown CLIP implementation mode')
    for name,expected in cfg['workspace_files'].items():
        require(digest(owned(ws,name))==expected,'frozen workspace input changed: '+name)
    for name,expected in cfg['immutable_files'].items():
        path=Path(name)
        require(path.is_absolute() and not any(artifacts.linked(p) for p in (path,*path.parents)),'linked external input')
        require(digest(path)==expected,'pinned external input changed: '+path.name)
    return cfg


def require_new_workspace(ws,inputs):
    ws=Path(ws).absolute()
    artifacts.owned(ws,ws)
    require(not ws.exists(),'use a new workspace')
    for source in inputs:
        source=Path(source).resolve()
        require(not ws.resolve().is_relative_to(source) and not source.is_relative_to(ws.resolve()),'workspace/input overlap')
    return ws


def prepare(ws,baseline_workspace,source,baseline,reference,rie_path,*,generate=False):
    base,source,baseline,reference,rie_path=map(lambda p:Path(p).absolute(),(baseline_workspace,source,baseline,reference,rie_path))
    ws=require_new_workspace(ws,[base,source,baseline,reference.parent,rie_path.parent])
    _,cases,_,_,_=run_handoff.inputs(base,source,baseline,reference,rie_path)
    manifest=read(base/frozen.MANIFEST)
    paths=[local.CASES,local.SCOPE,frozen.FACTS,frozen.MANIFEST,lambda_image.CONFIG]
    paths += [manifest['baseline']['run_dir']+'/'+name for name in manifest['baseline']['evidence']]
    # All paths validated before creating/writing the destination.
    for name in paths:
        owned(base,name);owned(ws,name)
    recipe=read(base/artifacts.RECIPE)
    entry=[item for item in recipe['files'] if item['destination']==ENTRY]
    require(len(entry)==1,'prepared CLIP entry must be unique')
    ws.mkdir(parents=True)
    for name in paths:
        target=ws/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(base/name,target)
    target=ws/OWN/'clip_app.py';target.parent.mkdir(parents=True)
    original_entry=entry[0]['source']
    if generate:target.write_text(GENERATION_STUB,encoding='utf-8')
    else:shutil.copyfile(original_entry,target)
    entry[0]['source']=str(target)
    entry[0]['sha256']=digest(target)
    write(ws/artifacts.RECIPE,recipe)
    write(ws/'storage/work_packages.json',{'impl_packages':{'clip':{'artifact_type':'local-image','dir':'clip','functions':['clip-ml']}}})
    required={name:digest(source/name) for name in ('machine-learning/immich_ml/main.py','machine-learning/immich_ml/pipeline.py')}
    baseline_cfg=read(baseline/'baseline-config.json')
    immutable={item['source']:item['sha256'] for item in recipe['files'] if item['destination']!=ENTRY}
    helpers=[EXAMPLE/name for name in ('run_handoff.py','lambda_bridge.py','handoff_probe.py',
                                     'official_client.cjs','prepare_acceptance.py','smoke.py','pins.json','clip_runtime.py')]
    helpers.append(ROOT/'m2s-mcp-server/lambda_local_judge.py')
    assets=[owned(baseline,'assets/'+image['file']) for image in baseline_cfg['images']]
    for path in [source/name for name in required]+[baseline/'baseline-config.json',reference,rie_path,
                 Path(__file__),Path(__file__).with_name('runner.py'),*helpers,*assets]:
        immutable[str(path.absolute())]=digest(path)
    cfg={'schema':1,'source':str(source),'baseline_workspace':str(base),'baseline':str(baseline),'reference':str(reference),'rie':str(rie_path),
         'seed_recipe':recipe,'immutable_files':immutable,'workspace_files':{name:digest(ws/name) for name in paths},
         'required_evidence':required,'scope_sha256':digest(ws/local.SCOPE),'model':baseline_cfg['model'],
         'source_commit':baseline_cfg['source_commit'],'cases':len(cases),**LIMITS}
    cfg['implementation_mode']='generate' if generate else 'adapt'
    if generate:
        cfg['generation']={'initial_entry_sha256':digest(target),
            'deny_read':list(dict.fromkeys((str(base),original_entry,str(EXAMPLE/'clip_app.py'))))}
    identity=packages.local_image_identity(ws)
    manifest_sha=packages.capture_image_inputs(ws,'CLIP-I1',identity,[])
    cfg['image_inputs_sha256']=manifest_sha
    seal_inputs(ws,cfg)
    write(ws/RESULT,{'status':'NOT_RUN',**LIMITS,'implementation_mode':cfg['implementation_mode'],
                     'reason':'Agents and new candidate acceptance have not run'})
    return {'status':'PREPARED',**LIMITS,'workspace':str(ws),'cases':len(cases),
            'implementation_mode':cfg['implementation_mode']}


def expected_plan(cfg):
    """Contract fields only; source reasoning is supplied by the planning worker."""
    return {'schema':1,'decision':'proceed','scope_sha256':cfg['scope_sha256'],'model':cfg['model'],
            'source_commit':cfg['source_commit'],'target':'lambda-image','ephemeral_storage_mib':4096,
            'preserve':['facial-recognition','ocr','mixed','unclassified'],
            'limits':['local-only','clip-only','no-performance-claim']}


def check_plan(ws):
    try:
        cfg=read_config(ws);plan=read(owned(ws,PLAN));expected=expected_plan(cfg)
        require(set(plan)==set(expected)|{'evidence'},'plan fields differ from declared CLIP scope')
        require(all(plan.get(k)==v for k,v in expected.items()),'plan changes fixed scope/limits or reports blocked')
        evidence=plan['evidence']
        require(isinstance(evidence,list) and len(evidence)==len(cfg['required_evidence']),'source evidence missing')
        require({row['path']:row['sha256'] for row in evidence}==cfg['required_evidence'],'source evidence differs')
        require(all(isinstance(row.get('reason'),str) and row['reason'].strip() for row in evidence),'evidence reasoning missing')
        return CheckResult('clip_plan',True,'CLIP scope and source references agree')
    except (OSError,ValueError,KeyError,TypeError) as exc:
        return CheckResult('clip_plan',False,str(exc),relay=str(exc))


def validate_candidate(ws):
    ws=Path(ws).absolute();cfg=read_config(ws)
    seed=cfg['seed_recipe'];recipe=read(owned(ws,artifacts.RECIPE))
    require({k:v for k,v in recipe.items() if k!='files'}=={k:v for k,v in seed.items() if k!='files'},'base/runtime/scope recipe settings changed')
    expected={item['destination']:item for item in seed['files']}
    rows=recipe['files']
    require(isinstance(rows,list) and len({row['destination'] for row in rows})==len(rows),'duplicate recipe destination')
    actual={item['destination']:item for item in rows}
    require(set(expected)<=set(actual),'pinned original source removed')
    for destination,item in expected.items():
        if destination!=ENTRY:
            require(actual[destination]==item,'pinned original runtime/source replaced: '+destination)
    for destination,item in actual.items():
        if destination in expected and destination!=ENTRY:continue
        source=Path(item['source'])
        require(source.is_absolute() and source.is_file() and source.resolve().is_relative_to((ws/OWN).resolve()),'candidate source outside owned package')
        artifacts.owned(ws,source)
        if destination==ENTRY:
            require(source==ws/OWN/'clip_app.py','candidate entry path changed')
        else:
            require(destination.startswith('/opt/clip/candidate/') and '..' not in Path(destination).parts,'candidate destination outside package')
    if cfg.get('implementation_mode')=='generate':
        entry=owned(ws,OWN+'/clip_app.py')
        require(digest(entry)!=cfg['generation']['initial_entry_sha256'],'CLIP entry has not been generated')
        code=entry.read_text(encoding='utf-8')
        require(bool(code.strip()),'generated CLIP entry is empty')
        try:compile(code,str(entry),'exec',dont_inherit=True)
        except SyntaxError as exc:raise ValueError('generated CLIP entry has invalid Python syntax: '+str(exc)) from exc
    return recipe


def check_candidate(ws):
    try:
        validate_candidate(ws)
        return CheckResult('clip_candidate',True,'only owned CLIP implementation may differ')
    except (OSError,ValueError,KeyError,TypeError) as exc:
        return CheckResult('clip_candidate',False,str(exc),relay=str(exc))


def candidate_identity(ws):
    recipe=validate_candidate(ws)
    return {'recipe_sha256':digest(Path(ws)/artifacts.RECIPE),
            'sources':{row['source']:digest(row['source']) for row in recipe['files']},
            'plan_sha256':digest(Path(ws)/PLAN)}


def _review_response(case,row,diff):
    """Only expose this projection after validate_chain verifies the gateway and bridge."""
    expected=case['expect']
    return {'response_sha256':local.sha(local.decode(row['body_b64'])),
            'expected_status':expected['status'],'bridge_checked':case['destination']=='migrate',
            'max_abs_diff':diff if 'vector' in expected else None}


def check_validation(ws):
    """Recompute local proof, including the independently frozen original bytes."""
    ws=Path(ws).absolute()
    try:
        read_config(ws)
        frozen_result=frozen.check_frozen(ws)
        require(frozen_result['status']=='PASS','Frozen baseline is invalid: '+str(frozen_result.get('error')))
        saved=read(owned(ws,VALID));current=read(owned(ws,CURRENT))
        require(saved['state']=='ACCEPTED' and saved['binding']==current,'no current accepted validation')
        binding=saved['binding'];out=owned(ws,binding['directory'])
        require(out.resolve().is_relative_to((ws/'verification/clip-runs').resolve()),'validation path escapes run root')
        require(binding['candidate']==candidate_identity(ws),'candidate changed after validation')
        require(digest(out/'summary.json')==saved['summary_sha256'],'validation summary changed')
        summary=read(out/'summary.json')
        require(summary['status']=='PASS' and summary['aws_validated'] is False and summary['pipeline_gate_released'] is False,'local validation not PASS')
        for name,value in summary['evidence'].items():
            require(digest(owned(out,name))==value,'raw evidence changed: '+name)
        for name,value in read(out/'inputs.json').items():
            require(digest(name)==value,'validation input changed: '+Path(name).name)
        cases=read(ws/local.CASES);observations=read(out/'responses.json')
        require(read(out/'cases.json')==cases,'run cases differ from frozen cases')
        manifest=read(ws/frozen.MANIFEST)
        originals=read(ws/manifest['baseline']['run_dir']/'responses/raw.json')
        require(len(observations)==len(originals)==len(cases),'case count differs')
        responses={}
        for case,row,original in zip(cases,observations,originals):
            require(row['id']==original['id']==case['id'] and row['original']==original['original'],'original oracle changed')
            diff=local.compare_response(case,row,original['original'])
            responses[case['id']]=_review_response(case,row,diff)
        result=run_handoff.validate_chain(cases,observations,(out/'gateway-cases.log').read_text(encoding='utf-8'),
            (out/'bridge-cases.log').read_text(encoding='utf-8'),(out/'lambda-cases.log').read_text(encoding='utf-8'))
        client=run_handoff.validate_client_routes(read(out/'client-results.json'),(out/'bridge.log').read_text(encoding='utf-8'))
        cold=read(out/'cold-order-responses.json')
        require([row['id'] for row in cold]==['cat-text','cat-image'],'cold-order cases differ')
        cold_diffs=[]
        for row in cold:
            case=next(c for c in cases if c['id']==row['id']);oracle=next(r['original'] for r in originals if r['id']==row['id'])
            cold_diffs.append(local.compare_response(case,row,oracle))
        fault=read(out/'fault-responses.json')
        outage=run_handoff.validate_fault(fault['clip'],fault['retained'])
        for role in ('lambda','retain','bridge','gateway','client'):run_handoff.verify_no_ports(read(out/(role+'.inspect.json')))
        require(read(out/'network.inspect.json')[0]['Internal'] is True,'network was not internal')
        require(not read(out/'cleanup.json')['errors'],'local cleanup failed')
        require(read(out/'template.yaml')['Resources']['ClipFunction']['Properties']['EphemeralStorage']['Size']==4096,'derived CLIP profile differs')
        require('size=4096m' in read(out/'lambda.inspect.json')[0]['HostConfig']['Tmpfs']['/tmp'],'runtime storage differs from derived template')
        require(read(out/'image.inspect.json')[0]['Id']==read(ws/artifacts.RECEIPT)['image_id'],'accepted image is not current candidate')
        require(lambda_image.check(ws)['status']=='PASS','base image/template binding changed')
        # Reuse the checked observations, not a previous review packet or a claimed PASS.
        evidence={'frozen_cases':result,'official_client':client,'outage':outage,
                  'summary_sha256':saved['summary_sha256'],'response_checks':responses,
                  'cold_text_first':{'ids':[row['id'] for row in cold],'max_abs_diff':max(cold_diffs)},
                  'routes':[[case['id'],case['destination'],row['status']] for case,row in zip(cases,observations)]}
        return CheckResult('clip_validation',True,'current candidate passed declared CLIP local tests',
                           detail={**LIMITS,'cases':result['cases_run'],'directory':binding['directory'],
                                   'review_evidence':evidence})
    except (OSError,ValueError,KeyError,TypeError,StopIteration,IndexError) as exc:
        return CheckResult('clip_validation',False,str(exc),relay=str(exc))


def check_review(ws):
    verdict=check_validation(ws)
    if not verdict.ok:return verdict
    try:
        report=read(owned(ws,REVIEW))
        require(set(report)=={'schema','decision','validation_sha256','findings','limitations'},'review fields differ')
        require(report['schema']==1 and report['decision']=='accept' and report['findings']==[],'review has unresolved findings')
        require(report['validation_sha256']==digest(Path(ws)/VALID),'review belongs to old validation')
        require(set(report['limitations'])=={'no-aws','no-full-immich','no-legacy-gate','no-performance-claim'},'review omits validation limits')
        return CheckResult('clip_review',True,'review refers to the current independently verified result')
    except (OSError,ValueError,KeyError,TypeError) as exc:
        return CheckResult('clip_review',False,str(exc),relay=str(exc))
