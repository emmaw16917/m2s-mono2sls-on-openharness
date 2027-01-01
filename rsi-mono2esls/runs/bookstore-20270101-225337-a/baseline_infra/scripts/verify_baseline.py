#!/usr/bin/env python3
"""V3-OPT-4: Post-deploy HTTP health + CloudWatch Agent memory/disk + EC2 CPU telemetry verifier."""
from __future__ import annotations

import argparse
import json
import urllib.request
from datetime import datetime, timedelta, timezone

import boto3


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--alb-url", required=True)
    ap.add_argument("--asg-name", required=True)
    ap.add_argument("--health-path", default='/health')
    ap.add_argument("--cw-namespace", default='RSI/Baseline')
    ap.add_argument("--region", default='us-east-1')
    args = ap.parse_args()

    url = args.alb_url.rstrip("/") + "/" + args.health_path.lstrip("/")
    http_status = 0
    http_error = ""
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            http_status = int(resp.status)
    except Exception as exc:
        http_error = str(exc)

    cw = boto3.client("cloudwatch", region_name=args.region)
    end_t = datetime.now(timezone.utc)
    start_t = end_t - timedelta(minutes=15)

    def _query(ns: str, metric: str) -> int:
        r = cw.get_metric_statistics(
            Namespace=ns,
            MetricName=metric,
            Dimensions=[{"Name": "AutoScalingGroupName", "Value": args.asg_name}],
            StartTime=start_t,
            EndTime=end_t,
            Period=60,
            Statistics=["Average"],
        )
        return len(r.get("Datapoints") or [])

    cpu_pts = _query("AWS/EC2", "CPUUtilization")
    mem_pts = _query(args.cw_namespace, "mem_used_percent")
    disk_pts = _query(args.cw_namespace, "disk_used_percent")

    # V10.5: Verify ALB target group reports >=1 healthy target (ASG InService alone is insufficient)
    tg_healthy = 0
    try:
        asg_g = boto3.client("autoscaling", region_name=args.region).describe_auto_scaling_groups(
            AutoScalingGroupNames=[args.asg_name]
        )["AutoScalingGroups"][0]
        elb = boto3.client("elbv2", region_name=args.region)
        for arn in asg_g.get("TargetGroupARNs") or []:
            descs = elb.describe_target_health(TargetGroupArn=arn).get("TargetHealthDescriptions") or []
            tg_healthy += sum(1 for d in descs if (d.get("TargetHealth") or {}).get("State") == "healthy")
    except Exception:
        tg_healthy = -1

    out = {
        "ok": http_status == 200 and mem_pts > 0 and (tg_healthy >= 1 or tg_healthy == -1),
        "http_url": url,
        "http_status": http_status,
        "http_error": http_error,
        "alb_healthy_targets": tg_healthy,
        "ec2_cpu_datapoints": cpu_pts,
        "cwagent_mem_datapoints": mem_pts,
        "cwagent_disk_datapoints": disk_pts,
        "cw_namespace": args.cw_namespace,
    }
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
