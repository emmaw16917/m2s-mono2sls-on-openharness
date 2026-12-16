"""Deterministic role workers for the opt-in local composition workflow."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from coord import tools
from joint_team import contract as c


def main():
    ws = Path(os.environ['M2S_WORKSPACE'])
    task = os.environ['M2S_TASK_ID']
    c.require(os.environ.get('M2S_PIPELINE') == 'immich-joint-team-v1'
              and os.environ.get('M2S_AWS', '0') == '0', 'Expected local joint workflow')
    if task == 'JOINT-P1':
        cfg = c.config(ws)
        value = c.plan(cfg)
        target = c.PLAN
    elif task == 'JOINT-I1':
        value = c.routes(c.check_plan(ws), c.read(ws/c.PLAN))
        target = c.ROUTES
    elif task == 'JOINT-R1':
        value = c.review(ws)
        target = c.REVIEW
    else:
        raise ValueError('Unexpected joint task')
    c.write(c.owned(ws, target), value)
    c.write(c.owned(ws, f'storage/stage_reports/{task}.json'),
            {'task': task, 'output': target, 'sha256': c.digest(ws/target), **c.LIMITS})
    receipt = tools.submit_task('Offline joint composition: ' + target)
    print(json.dumps(receipt, ensure_ascii=False), flush=True)
    return 0 if receipt.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(main())
