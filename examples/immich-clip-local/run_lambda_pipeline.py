"""FREE CLIP image/SAM + frozen HTTP + Lambda RIE recipe chain.

Uses pinned local inputs only. Does not run Agent workers, deploy resources,
produce business annotations/fault coverage, or release J6/V2/MS2 gates.
A PASS is scoped to this explicitly declared local validation chain.
"""
from pathlib import Path
import argparse
import json
import sys

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT.parents[1]/'m2s-mcp-server'))
import run_pipeline
import lambda_image as template
import image_artifacts as artifacts
import local_hybrid_judge as local
import hybrid_contract as contract
import judge
import wrap_m2s


def prepare(ws,source,baseline,reference,adapter_path,adapter_sha256):
    ws=run_pipeline.prepare(ws,source,baseline,reference)
    recipe=template.prepare_recipe(ws,Path(adapter_path).absolute(),adapter_sha256)
    local.write(ws/artifacts.RECIPE,recipe)
    wrap_m2s.analyze(str(Path(source).resolve()/'machine-learning'),str(ws))
    built=artifacts.build(ws)
    local.require(built['status']=='PASS','image build: '+str(built.get('error')))
    result=template.write_template(ws)
    local.require(result['status']=='PASS','SAM template: '+str(result.get('error')))
    return ws


def verify(ws,rie_path,rie_sha256):
    import lambda_local_judge
    ws=Path(ws).absolute()
    result={'status':'ERROR','scope':'clip_local_lambda_recipe_chain','cloud_ready':False,
            'full_agent_pipeline_verified':False,'pipeline_gate_released':False,'stages':{}}
    summary = ws/'verification/local_lambda_pipeline.json'
    try:
        artifacts.safe_workspace(ws)
        artifacts.owned(ws, summary)
    except (OSError, ValueError) as exc:
        return {**result, 'error': str(exc)}
    local.write(summary, {**result, 'error': 'new verification started; prior summary invalidated'})
    def step(name,action):
        print(name+' started',flush=True)
        value=action();result['stages'][name]=value
        local.require(value['status']=='PASS',name+' failed: '+str(value.get('error',value.get('failures',value))))
        print(name+' PASS',flush=True)
    try:
        step('template',lambda:template.check(ws))
        step('baseline_http',lambda:judge.run_judge(ws,mode='local-hybrid'))
        step('freeze',lambda:contract.freeze(ws))
        step('bound_http',lambda:judge.run_judge(ws,mode='local-hybrid'))
        step('frozen',lambda:contract.check(ws))
        step('lambda_rie',lambda:lambda_local_judge.run(ws,Path(rie_path).absolute(),rie_sha256))
        result['status']='PASS'
    except (OSError,ValueError,RuntimeError,KeyError,TypeError) as exc:
        result['error']=str(exc)
    local.write(summary,result)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('workspace','source','baseline','reference','adapter','rie'):
        parser.add_argument('--'+name,type=Path,required=True)
    for name in ('adapter-sha256','rie-sha256'):
        parser.add_argument('--'+name,required=True)
    args=parser.parse_args()
    try:
        ws=prepare(args.workspace,args.source,args.baseline,args.reference,args.adapter,args.adapter_sha256)
        result=verify(ws,args.rie,args.rie_sha256)
    except (OSError,ValueError,RuntimeError) as exc:
        result={'status':'ERROR','error':str(exc),'cloud_ready':False,'full_agent_pipeline_verified':False}
    print(json.dumps({k:v for k,v in result.items() if k!='stages'},ensure_ascii=False))
    return 0 if result['status']=='PASS' else 1


if __name__=='__main__':
    raise SystemExit(main())
