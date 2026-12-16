"""Explicit FREE integration replay: scripted decisions, real dispatcher/tools.

This is a test utility, never a model migration claim. It leaves the known
baseline CLIP source unchanged; independent tools must still rebuild and test it.
Run: python tests/clip_scripted_worker.py --drive <prepared-workspace>
"""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from clip_team import contract as c
from clip_team.runner import build_dispatcher
from coord import tools
from coord.workers import CommandLauncher


def main():
    if len(sys.argv)>1 and sys.argv[1]=='--drive':
        os.environ['M2S_AWS']='0'
        os.environ['M2S_MAIL']='0'
        os.environ['M2S_CLIP_SCRIPTED_REPLAY']='1'
        ws=Path(sys.argv[2]).absolute()
        d=build_dispatcher(ws,token_budget=1000,
            launcher=CommandLauncher([sys.executable,str(Path(__file__).resolve())]),poll_s=0.25)
        return d.run()
    if os.environ.get('M2S_CLIP_SCRIPTED_REPLAY')!='1':
        raise SystemExit('This utility requires the explicit scripted replay driver')
    ws=Path(os.environ['M2S_WORKSPACE']);task=os.environ['M2S_TASK_ID']
    if task=='CLIP-P1':
        cfg=c.read(ws/c.CONFIG)
        plan=c.expected_plan(cfg)
        plan['evidence']=[{'path':name,'sha256':value,
                          'reason':'Scripted replay of the fixed official CLIP baseline; no model reasoning evaluated.'}
                          for name,value in cfg['required_evidence'].items()]
        c.write(ws/c.PLAN,plan)
    elif task=='CLIP-I1':
        pass  # Test scheduling of the known correct entry; do not claim generation.
    elif task=='CLIP-R1':
        context=c.read(ws/'storage/clip_review_context.json')
        c.write(ws/c.REVIEW,{'schema':1,'decision':'accept','validation_sha256':context['validation_sha256'],
                            'findings':[],'limitations':['no-aws','no-full-immich','no-legacy-gate','no-performance-claim']})
    else:
        raise SystemExit('Unknown scripted task: '+task)
    c.write(ws/f'storage/stage_reports/{task}.json',{'execution':'scripted-replay','real_model':False,
            'summary':'Known baseline replay; dispatcher tool checks decide acceptance.'})
    print(json.dumps({'type':'scripted_worker','task':task,'real_model':False}),flush=True)
    result=tools.submit_task('Scripted replay; no model calls or source-generation claim')
    print(json.dumps(result,ensure_ascii=False),flush=True)
    return 0


if __name__=='__main__':raise SystemExit(main())
