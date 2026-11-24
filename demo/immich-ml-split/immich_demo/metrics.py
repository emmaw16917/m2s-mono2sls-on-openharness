from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import aws_infra, config

REPORT_RE = re.compile(
    r"Duration: ([\d.]+) ms\s+Billed Duration: (\d+) ms\s+Memory Size: (\d+) MB\s+Max Memory Used: (\d+) MB(?:\s+Init Duration: ([\d.]+) ms)?"
)
INIT_REPORT_RE = re.compile(r"INIT_REPORT Init Duration: ([\d.]+) ms Phase: (\w+) Status: (\w+)")


def _logs():
    return aws_infra.session().client("logs", region_name=config.REGION)


def _cw():
    return aws_infra.session().client("cloudwatch", region_name=config.REGION)


def collect_lambda_metrics(
    log_group: str, function_name: str, started: float, ended: float, raw_dir: Path | None = None
) -> dict[str, Any]:
    client = _logs()
    reports: list[dict[str, Any]] = []
    init_reports: list[dict[str, Any]] = []
    raw: list[str] = []
    seen: set[str] = set()
    kwargs = {"logGroupName": log_group, "startTime": int(started * 1000), "endTime": int((ended + 120) * 1000)}
    try:
        for page in client.get_paginator("filter_log_events").paginate(**kwargs):
            for event in page["events"]:
                msg = event["message"].rstrip()
                raw.append(f"{event['timestamp']}\t{event.get('logStreamName','')}\t{msg}")
                if msg.startswith("INIT_REPORT"):
                    m = INIT_REPORT_RE.search(msg)
                    if m:
                        init_reports.append({"duration": float(m[1]), "phase": m[2], "status": m[3]})
                    continue
                if not msg.startswith("REPORT"):
                    continue
                rid = msg.split()[2] if len(msg.split()) > 2 else event["eventId"]
                if rid in seen:
                    continue
                seen.add(rid)
                m = REPORT_RE.search(msg)
                if m:
                    reports.append(
                        {
                            "duration": float(m[1]),
                            "billed": int(m[2]),
                            "memory": int(m[3]),
                            "max_memory": int(m[4]),
                            "init": float(m[5]) if m[5] else None,
                        }
                    )
    except client.exceptions.ResourceNotFoundException:
        pass

    if raw_dir:
        raw_dir.mkdir(parents=True, exist_ok=True)
        (raw_dir / "lambda.log").write_text("\n".join(raw) + "\n", encoding="utf-8")

    warm = [r["duration"] for r in reports if r["init"] is None]
    cold = [r for r in reports if r["init"] is not None]
    gb_s = sum(r["billed"] / 1000 * r["memory"] / 1024 for r in reports)
    invocations = len(reports)

    cw = _cw()
    dims = [{"Name": "FunctionName", "Value": function_name}]
    def metric(name: str, stat: str = "Sum") -> float:
        pts = cw.get_metric_statistics(
            Namespace="AWS/Lambda",
            MetricName=name,
            Dimensions=dims,
            StartTime=datetime.fromtimestamp(started, tz=timezone.utc),
            EndTime=datetime.fromtimestamp(ended + 120, tz=timezone.utc),
            Period=60,
            Statistics=[stat],
        )["Datapoints"]
        return sum(p[stat] for p in pts)

    concurrency_pts = cw.get_metric_statistics(
        Namespace="AWS/Lambda",
        MetricName="ConcurrentExecutions",
        Dimensions=dims,
        StartTime=datetime.fromtimestamp(started, tz=timezone.utc),
        EndTime=datetime.fromtimestamp(ended + 120, tz=timezone.utc),
        Period=60,
        Statistics=["Maximum"],
    )["Datapoints"]

    return {
        "invocations_logs": invocations,
        "warm_n": len(warm),
        "cold_n": len(cold),
        "warm_p50_ms": round(sorted(warm)[int(0.5 * (len(warm) - 1))], 1) if warm else None,
        "warm_p90_ms": round(sorted(warm)[int(0.9 * (len(warm) - 1))], 1) if warm else None,
        "init_p50_ms": round(sorted(r["init"] for r in cold)[len(cold) // 2], 1) if cold else None,
        "init_max_ms": round(max((r["init"] for r in cold), default=0), 1) if cold else None,
        "init_timeout_count": sum(1 for r in init_reports if r["status"] == "timeout"),
        "init_reports": init_reports[:50],
        "lambda_gb_seconds": round(gb_s, 4),
        "max_memory_mb": max((r["max_memory"] for r in reports), default=None),
        "cloudwatch_invocations": metric("Invocations", "Sum"),
        "cloudwatch_errors": metric("Errors", "Sum"),
        "cloudwatch_throttles": metric("Throttles", "Sum"),
        "max_concurrency": max((p["Maximum"] for p in concurrency_pts), default=0),
        "avg_concurrency": (sum(p["Maximum"] for p in concurrency_pts) / len(concurrency_pts)) if concurrency_pts else 0,
    }


def collect_ec2_cpu(instance_id: str, started: float, ended: float) -> dict[str, Any]:
    cw = _cw()
    dims = [{"Name": "InstanceId", "Value": instance_id}]
    pts = cw.get_metric_statistics(
        Namespace="AWS/EC2",
        MetricName="CPUUtilization",
        Dimensions=dims,
        StartTime=datetime.fromtimestamp(started, tz=timezone.utc),
        EndTime=datetime.fromtimestamp(ended + 120, tz=timezone.utc),
        Period=60,
        Statistics=["Average", "Maximum"],
    )["Datapoints"]
    return {
        "avg_cpu": round(sum(p["Average"] for p in pts) / len(pts), 2) if pts else None,
        "max_cpu": round(max((p["Maximum"] for p in pts), default=0), 2) if pts else None,
        "datapoints": len(pts),
    }


def cost_summary(
    baseline_batches: list[dict[str, Any]],
    serverless_metrics: dict[str, Any],
    server_hours: float = 0.0,
    ml_hours: float = 0.0,
    image_gb: float = 5.0,
    serverless_units: int = 0,
) -> dict[str, Any]:
    baseline_ml = ml_hours * config.EC2_C5_XLARGE_HOURLY
    server = server_hours * config.EC2_C5_XLARGE_HOURLY
    gb_s = float(serverless_metrics.get("lambda_gb_seconds", 0))
    invocations = float(serverless_metrics.get("invocations_logs", 0))
    lambda_cost = gb_s * config.LAMBDA_GB_S + invocations * config.LAMBDA_REQUEST
    ebs = (2 * config.EBS_GB) * config.EBS_GP3_GB_MONTH * (max(server_hours, ml_hours) / 730)
    ecr = image_gb * config.ECR_GB_MONTH * (max(server_hours, ml_hours) / 730)
    total = baseline_ml + server + lambda_cost + ebs + ecr
    baseline_units = sum(int(b.get("counts_after", {}).get("asset", 0)) for b in baseline_batches)
    serverless_requests = int(invocations)
    baseline_units = baseline_units or 1
    serverless_units = serverless_units or 1
    return {
        "baseline_ml_usd": round(baseline_ml, 6),
        "server_ec2_usd": round(server, 6),
        "lambda_usd": round(lambda_cost, 6),
        "ebs_usd": round(ebs, 6),
        "ecr_usd": round(ecr, 6),
        "total_usd": round(total, 6),
        "lambda_gb_seconds": gb_s,
        "lambda_invocations": invocations,
        "baseline_units": baseline_units,
        "serverless_units": serverless_units,
        "serverless_predict_requests": serverless_requests,
        "baseline_usd_per_1000_assets": round(baseline_ml / baseline_units * 1000, 6),
        "serverless_usd_per_1000_assets": round(lambda_cost / serverless_units * 1000, 6),
        "prices": {
            "ec2_c5_xlarge_hourly": config.EC2_C5_XLARGE_HOURLY,
            "lambda_gb_s": config.LAMBDA_GB_S,
            "lambda_request": config.LAMBDA_REQUEST,
        },
    }
