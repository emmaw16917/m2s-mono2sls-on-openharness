"""Free deterministic workers for local generation. No model launcher in this module."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from coord import tools
from face_team import contract as c


def main():
    ws, task = Path(os.environ['M2S_WORKSPACE']), os.environ['M2S_TASK_ID']
    c.require(os.environ.get('M2S_PIPELINE') == 'immich-face-team-v1'
              and c.read(ws/'coord/face_mode.json')['execution'] == 'offline-generator',
              'Offline workers require the dedicated offline workspace')
    if task == 'FACE-P1':
        cfg = c.config(ws)
        doc = c.discovery.inspect(cfg['source'])
        c.require(doc == cfg['discovery'], 'Source inspection changed')
        c.write(ws/c.PLAN, {**c.plan_fields(cfg),
                            'reason':'The recognizer consumes detection output in the same client request.'})
    elif task == 'FACE-I1':
        cfg = c.check_plan(ws)
        code = c.render(cfg['discovery'])
        c.validate_code(code)
        (ws/c.ENTRY).write_text(code, encoding='utf-8')
    elif task == 'FACE-R1':
        c.check_validation(ws)
        c.write(ws/c.REVIEW, c.review_fields(ws))
    else:
        raise ValueError('Unexpected offline task')
    c.write(ws/f'storage/stage_reports/{task}.json',
            {'task':task,'execution':'offline-generator','real_agent_run':False})
    receipt = tools.submit_task('Deterministic face generator, no model calls')
    print(json.dumps(receipt,ensure_ascii=False),flush=True)
    return 0 if receipt.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(main())
