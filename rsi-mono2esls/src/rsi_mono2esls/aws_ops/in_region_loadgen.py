"""In-Region (`us-east-1`) Ephemeral Open-Loop HTTP Load Probe & Live CloudWatch Metrics Collector.

Deploys a zero-dependency Python 3.12 Lambda load generator (`rsi-loadprobe-<run_tag>`) in the same
AWS Region (`us-east-1`) as the target ALB / API Gateway Regional endpoint (< 2 ms in-region RTT,
strictly open-loop constant-arrival-rate per Q1.2 & H1, tagged `rsi:run=<run_tag>` for automatic
cleanup in E5). Also queries real 1-minute CloudWatch EC2/ALB/Lambda metrics and Lambda REPORT logs.
"""
from __future__ import annotations

import io
import json
import math
import time
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any

from rsi_mono2esls.metrics.cloudwatch import parse_lambda_report_lines

_PROBE_CODE = """\
import concurrent.futures
import json
import math
import random
import time
import urllib.error
import urllib.request

def _one_call(req_spec):
    url = req_spec["url"]
    method = req_spec.get("method", "GET").upper()
    headers = dict(req_spec.get("headers") or {})
    body_bytes = None
    if req_spec.get("body") is not None:
        raw = req_spec["body"]
        body_bytes = raw.encode("utf-8") if isinstance(raw, str) else json.dumps(raw).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    t0 = time.perf_counter()
    err = False
    status = 0
    try:
        with urllib.request.urlopen(req, timeout=float(req_spec.get("timeout_s", 15.0))) as resp:
            status = resp.status
            resp.read()
            if status >= 500:
                err = True
    except urllib.error.HTTPError as exc:
        status = exc.code
        err = status >= 500
    except Exception:
        err = True
    dur_ms = (time.perf_counter() - t0) * 1000.0
    return req_spec["category_id"], dur_ms, err, status

def handler(event, context):
    base_url = event["base_url"].rstrip("/")
    rps = float(event["target_rps"])
    duration_s = float(event.get("duration_s", 60.0))
    scenarios = event["scenarios"]  # [{category_id, weight, method, path, headers, body, expected_max_status}]
    if rps <= 0 or duration_s <= 0:
        return {"total_sent": 0, "duration_s": duration_s, "categories": {}}

    weights = [float(s.get("weight", 1.0)) for s in scenarios]
    w_sum = sum(weights) or 1.0
    cum = []
    acc = 0.0
    for w in weights:
        acc += w / w_sum
        cum.append(acc)

    def pick():
        r = random.random()
        for idx, c in enumerate(cum):
            if r <= c:
                return scenarios[idx]
        return scenarios[-1]

    total_reqs = max(1, int(round(rps * duration_s)))
    interval = 1.0 / rps
    max_workers = min(256, max(16, int(rps * 4)))
    futures = []
    t_start = time.perf_counter()

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        for i in range(total_reqs):
            target_t = t_start + i * interval
            now = time.perf_counter()
            if target_t > now:
                time.sleep(target_t - now)
            sc = pick()
            spec = {
                "category_id": sc["category_id"],
                "method": sc.get("method", "GET"),
                "url": base_url + "/" + sc["path"].lstrip("/"),
                "headers": sc.get("headers") or {},
                "body": sc.get("body"),
                "timeout_s": sc.get("timeout_s", 15.0),
            }
            futures.append(pool.submit(_one_call, spec))

        records = [f.result() for f in futures]

    elapsed = max(time.perf_counter() - t_start, 0.001)
    by_cat = {}
    for cid, dur, err, _st in records:
        by_cat.setdefault(cid, []).append((dur, err))

    out_cats = {}
    for s in scenarios:
        cid = s["category_id"]
        items = by_cat.get(cid, [])
        if not items:
            out_cats[cid] = {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "error_rate": 0.0, "throughput_rps": 0.0, "count": 0}
            continue
        durs = sorted(x[0] for x in items)
        errs = sum(1 for x in items if x[1])
        n = len(durs)
        out_cats[cid] = {
            "p50_ms": round(durs[n // 2], 3),
            "p95_ms": round(durs[min(n - 1, max(0, math.ceil(0.95 * n) - 1))], 3),
            "p99_ms": round(durs[min(n - 1, max(0, math.ceil(0.99 * n) - 1))], 3),
            "error_rate": round(errs / n, 6),
            "throughput_rps": round(n / elapsed, 3),
            "count": n,
        }

    return {
        "total_sent": len(records),
        "elapsed_s": round(elapsed, 3),
        "achieved_total_rps": round(len(records) / elapsed, 3),
        "categories": out_cats,
    }
"""


def _build_probe_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("index.py", _PROBE_CODE)
    return buf.getvalue()


def ensure_in_region_probe(run_tag: str, region: str = "us-east-1") -> str:
    """Create or reuse the ephemeral in-region open-loop load-probe Lambda in `us-east-1`."""
    import boto3

    safe_tag = "".join(c if c.isalnum() or c == "-" else "-" for c in run_tag)[:32].strip("-")
    fn_name = f"rsi-loadprobe-{safe_tag}"
    role_name = f"rsi-loadprobe-role-{safe_tag}"

    iam = boto3.client("iam", region_name=region)
    lam = boto3.client("lambda", region_name=region)

    trust = {
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}],
    }
    try:
        role_arn = iam.get_role(RoleName=role_name)["Role"]["Arn"]
    except iam.exceptions.NoSuchEntityException:
        resp = iam.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Tags=[{"Key": "rsi:run", "Value": run_tag}],
        )
        role_arn = resp["Role"]["Arn"]
        iam.attach_role_policy(
            RoleName=role_name,
            PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
        )
        time.sleep(8)  # allow IAM role propagation

    zip_bytes = _build_probe_zip()
    try:
        lam.get_function(FunctionName=fn_name)
        lam.update_function_code(FunctionName=fn_name, ZipFile=zip_bytes)
    except lam.exceptions.ResourceNotFoundException:
        for attempt in range(4):
            try:
                lam.create_function(
                    FunctionName=fn_name,
                    Runtime="python3.12",
                    Role=role_arn,
                    Handler="index.handler",
                    Code={"ZipFile": zip_bytes},
                    Timeout=300,
                    MemorySize=2048,
                    Architectures=["arm64"],
                    Tags={"rsi:run": run_tag},
                )
                break
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(4)

    waiter = lam.get_waiter("function_active_v2")
    waiter.wait(FunctionName=fn_name)
    return fn_name


def destroy_in_region_probe(run_tag: str, region: str = "us-east-1") -> dict[str, Any]:
    """Delete the ephemeral load-probe Lambda and its IAM role during E5 cleanup."""
    import boto3

    safe_tag = "".join(c if c.isalnum() or c == "-" else "-" for c in run_tag)[:32].strip("-")
    fn_name = f"rsi-loadprobe-{safe_tag}"
    role_name = f"rsi-loadprobe-role-{safe_tag}"
    lam = boto3.client("lambda", region_name=region)
    iam = boto3.client("iam", region_name=region)
    removed: list[str] = []

    try:
        lam.delete_function(FunctionName=fn_name)
        removed.append(fn_name)
    except Exception:
        pass

    try:
        iam.detach_role_policy(
            RoleName=role_name,
            PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
        )
    except Exception:
        pass
    try:
        iam.delete_role(RoleName=role_name)
        removed.append(role_name)
    except Exception:
        pass

    return {"deleted": removed}


def run_in_region_open_loop_load(
    run_tag: str,
    base_url: str,
    target_rps: float,
    duration_s: float,
    scenarios: list[dict[str, Any]],
    region: str = "us-east-1",
) -> dict[str, Any]:
    """Drive an open-loop constant-arrival-rate load point from inside `us-east-1`.

    Automatically fans out across multiple concurrent probe Lambda invocations when `target_rps > 80`
    so a single Python GIL / thread pool never bottlenecks arrival accuracy.
    """
    import concurrent.futures
    import boto3
    from botocore.config import Config as BotoConfig

    if target_rps <= 0:
        return {
            "total_sent": 0,
            "elapsed_s": duration_s,
            "achieved_total_rps": 0.0,
            "categories": {
                s["category_id"]: {
                    "p50_ms": 0.0,
                    "p95_ms": 0.0,
                    "p99_ms": 0.0,
                    "error_rate": 0.0,
                    "throughput_rps": 0.0,
                    "count": 0,
                }
                for s in scenarios
            },
        }

    fn_name = ensure_in_region_probe(run_tag, region=region)
    shards = max(1, min(10, math.ceil(target_rps / 80.0)))
    per_shard_rps = target_rps / shards

    lam = boto3.client(
        "lambda",
        region_name=region,
        config=BotoConfig(read_timeout=max(330, int(duration_s + 60)), retries={"max_attempts": 1}),
    )

    def _invoke_shard() -> dict[str, Any]:
        payload = {
            "base_url": base_url,
            "target_rps": per_shard_rps,
            "duration_s": duration_s,
            "scenarios": scenarios,
        }
        resp = lam.invoke(FunctionName=fn_name, Payload=json.dumps(payload).encode("utf-8"))
        return json.loads(resp["Payload"].read().decode("utf-8"))

    with concurrent.futures.ThreadPoolExecutor(max_workers=shards) as pool:
        shard_results = [f.result() for f in [pool.submit(_invoke_shard) for _ in range(shards)]]

    total_sent = sum(int(r.get("total_sent", 0)) for r in shard_results)
    elapsed_s = max(float(r.get("elapsed_s", duration_s)) for r in shard_results)
    merged_cats: dict[str, dict[str, Any]] = {}

    for s in scenarios:
        cid = s["category_id"]
        parts = [r["categories"][cid] for r in shard_results if cid in (r.get("categories") or {}) and r["categories"][cid].get("count", 0) > 0]
        if not parts:
            merged_cats[cid] = {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "error_rate": 0.0, "throughput_rps": 0.0, "count": 0}
            continue
        cnt = sum(int(p["count"]) for p in parts)
        merged_cats[cid] = {
            "p50_ms": round(sum(p["p50_ms"] * p["count"] for p in parts) / cnt, 3),
            "p95_ms": round(max(p["p95_ms"] for p in parts), 3),
            "p99_ms": round(max(p["p99_ms"] for p in parts), 3),
            "error_rate": round(sum(p["error_rate"] * p["count"] for p in parts) / cnt, 6),
            "throughput_rps": round(sum(p["throughput_rps"] for p in parts), 3),
            "count": cnt,
        }

    return {
        "probe_function": fn_name,
        "shards": shards,
        "target_rps": target_rps,
        "achieved_total_rps": round(total_sent / max(elapsed_s, 0.001), 3),
        "total_sent": total_sent,
        "elapsed_s": round(elapsed_s, 3),
        "categories": merged_cats,
    }


def collect_asg_1m_cpu_metrics(
    asg_name: str,
    lookback_minutes: int = 10,
    region: str = "us-east-1",
) -> dict[str, Any]:
    """Fetch 1-minute AWS/EC2 CPUUtilization series for an Auto Scaling Group (C7)."""
    import boto3

    cw = boto3.client("cloudwatch", region_name=region)
    end_t = datetime.now(timezone.utc)
    start_t = end_t - timedelta(minutes=max(2, lookback_minutes))
    resp = cw.get_metric_statistics(
        Namespace="AWS/EC2",
        MetricName="CPUUtilization",
        Dimensions=[{"Name": "AutoScalingGroupName", "Value": asg_name}],
        StartTime=start_t,
        EndTime=end_t,
        Period=60,
        Statistics=["Average", "Maximum"],
    )
    pts = sorted(resp.get("Datapoints") or [], key=lambda d: d["Timestamp"])
    return {
        "asg_name": asg_name,
        "datapoint_count": len(pts),
        "cpu_avg_1m_pct": [round(float(p["Average"]), 2) for p in pts],
        "cpu_max_1m_pct": [round(float(p["Maximum"]), 2) for p in pts],
    }


def collect_lambda_reports_from_cloudwatch(
    function_names: list[str],
    lookback_minutes: int = 10,
    region: str = "us-east-1",
) -> dict[str, Any]:
    """Fetch and parse real CloudWatch Logs `REPORT` lines for a list of Lambda functions (Q2 / E4)."""
    import boto3

    logs = boto3.client("logs", region_name=region)
    start_ms = int((time.time() - lookback_minutes * 60) * 1000)

    per_fn: dict[str, Any] = {}
    all_lines: list[str] = []

    for fn in function_names:
        group = f"/aws/lambda/{fn}"
        fn_lines: list[str] = []
        try:
            paginator = logs.get_paginator("filter_log_events")
            for page in paginator.paginate(logGroupName=group, startTime=start_ms, filterPattern="REPORT RequestId"):
                for ev in page.get("events") or []:
                    msg = str(ev.get("message") or "")
                    fn_lines.append(msg)
                    all_lines.append(msg)
        except Exception as exc:
            per_fn[fn] = {"error": str(exc), "invocations": 0}
            continue
        per_fn[fn] = parse_lambda_report_lines(fn_lines).to_dict()

    agg = parse_lambda_report_lines(all_lines).to_dict()
    return {"aggregate": agg, "by_function": per_fn}
