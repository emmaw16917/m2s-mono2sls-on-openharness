from __future__ import annotations

"""In-task runner for the M1-single-on-Fargate experiment.

The Fargate task runs Immich server + Postgres + Valkey + ML + this harness in
one 8 vCPU / 16 GB task.  The harness wakes the server, loads the same 2,020
assets as the 2026-11-24 M1-single run, executes one warmup + three measured
AI batches, then uploads /results to S3 and exits.  The harness container is
the only essential container, so the task stops when this process exits.
"""

import json
import os
import time
from argparse import Namespace
from pathlib import Path

import boto3
import requests

from . import harness_agent


def wait_http(url: str, timeout_s: int = 600) -> None:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            r = requests.get(url, timeout=5)
            if r.status_code < 500:
                return
            last = f"HTTP {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(2)
    raise RuntimeError(f"timeout waiting for {url}: {last}")


def upload_results(bucket: str, prefix: str, task_arn: str) -> None:
    s3 = boto3.client("s3")
    root = Path(os.environ.get("RESULTS_DIR", "/results"))
    count = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        key = f"{prefix.rstrip('/')}/{path.relative_to(root).as_posix()}"
        s3.upload_file(str(path), bucket, key)
        count += 1
    s3.put_object(
        Bucket=bucket,
        Key=f"{prefix.rstrip('/')}/fargate-task.json",
        Body=json.dumps({"task_arn": task_arn, "uploaded_files": count}, indent=2).encode("utf-8"),
        ContentType="application/json",
    )
    print(f"uploaded {count} result files to s3://{bucket}/{prefix}")


def main() -> None:
    task_arn = os.environ.get("ECS_TASK_ARN", "unknown")
    bucket = os.environ["RESULTS_BUCKET"]
    prefix = os.environ.get("RESULTS_PREFIX", "results/")
    started = time.time()
    wait_http("http://127.0.0.1:2283/api/server/ping", 600)
    wait_http("http://127.0.0.1:3003/ping", 600)
    harness_agent.mode_admin(Namespace())
    # Match the 2026-11-24 M1-single dataset: 20 smoke + 2,000 COCO = 2,020.
    harness_agent.mode_dataset(Namespace(smoke=True, smoke_count=20, force=False))
    harness_agent.mode_upload(Namespace(count=20, timeout=3600))
    harness_agent.mode_dataset(Namespace(smoke=False, force=True))
    harness_agent.mode_upload(Namespace(count=2000, timeout=7200))
    harness_agent.mode_config(Namespace(ml_url="http://127.0.0.1:3003"))
    harness_agent.mode_run(Namespace(variant="single", run_id="warmup", timeout=7200, warmup=True))
    for i in range(1, 4):
        harness_agent.mode_run(Namespace(variant="single", run_id=f"run-{i}", timeout=7200, warmup=False))
    ended = time.time()
    result = {
        "task_arn": task_arn,
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "ended_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ended)),
        "seconds": round(ended - started, 3),
        "count": "smoke20+full2000",
    }
    (Path(os.environ.get("RESULTS_DIR", "/results")) / "fargate.json").write_text(
        json.dumps(result, indent=2), encoding="utf-8"
    )
    upload_results(bucket, prefix, task_arn)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
