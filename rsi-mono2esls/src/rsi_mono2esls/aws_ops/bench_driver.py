"""A-OPT-1 / A-OPT-3 / E-OPT-1: Built-in Concurrent Fixture Helper, Standard Point Runner & Batch Sweep Driver.

Replaces repetitive per-run LLM-written `_ops/tools/*.py` scripts with a single deterministic engine
shared across A4 calibration ladders, E_INIT diagnostic sweeps, and E_FULL 8-point sweeps.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from rsi_mono2esls.aws_ops.async_canary import run_async_canary_probe, scale_canary_specs_for_point
from rsi_mono2esls.aws_ops.in_region_loadgen import (
    collect_asg_1m_cpu_metrics,
    collect_cwagent_memory_metrics,
    run_adaptive_steady_load,
    run_event_driven_burst_load,
    run_in_region_async_canary_probe,
    run_in_region_open_loop_load,
)
from rsi_mono2esls.config_loader import load_prices
from rsi_mono2esls.metrics.k6_parser import evaluate_k6_categories
from rsi_mono2esls.schemas import CalibrationReport


def normalize_cw_1m_cpu_bucket(
    cpu_avg_bucket_pct: float,
    idle_floor_pct: float,
    overlap_ratio: float,
) -> float:
    """A-OPT-1: Normalize a 1-minute CloudWatch CPU bucket partially overlapped by a load window.

    Formula validated in ecommerce-live-01 A4:
      U = (cpu_avg_bucket - (1 - overlap) * idle_floor) / overlap
    """
    ov = max(0.05, min(1.0, float(overlap_ratio)))
    val = (float(cpu_avg_bucket_pct) - (1.0 - ov) * float(idle_floor_pct)) / ov
    return round(max(0.0, min(100.0, val)), 4)


def populate_fixture_pool_concurrent(
    factory_fn: Callable[[int], Any],
    count: int,
    *,
    max_workers: int = 16,
) -> dict[str, Any]:
    """A-OPT-3: Build N single-use fixture orders/tokens concurrently instead of serially (~10x faster)."""
    if count <= 0:
        return {"requested": 0, "created": [], "failed": 0, "errors": []}

    created: list[Any] = []
    errors: list[str] = []
    workers = max(1, min(int(max_workers), count))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(factory_fn, idx): idx for idx in range(count)}
        for fut in concurrent.futures.as_completed(futs):
            try:
                created.append(fut.result())
            except Exception as exc:
                errors.append(f"idx={futs[fut]}: {exc}")

    return {
        "requested": count,
        "created": created,
        "created_count": len(created),
        "failed": len(errors),
        "errors": errors[:10],
    }


def build_subprocess_reset_hook(
    reset_cmd: str,
    cwd: Path | None = None,
    timeout_s: float = 900.0,
    *,
    run_tag: str = "",
    points_rps_map: dict[str, float] | None = None,
    default_duration_s: float = 240.0,
) -> Callable[[str], None]:
    """V3-OPT-5 / V11.1 / V11.2: Wrap a shell command (supporting `{label}`, `{rps}`, `{target_rps}`, `{duration}`
    placeholders & `RSI_LOAD_POINT` / `RSI_TARGET_RPS` / `RSI_DURATION_S` / `RSI_FORCE_RESET` / `RSI_RUN_TAG` env vars)
    as a point reset hook. Strips `RSI_FRESH_TTL` so stale cache wrappers can never silently skip resets."""
    rps_lookup = dict(points_rps_map or {})
    eff_timeout = max(600.0, float(timeout_s))

    def _hook(label: str) -> None:
        pt_rps = float(rps_lookup.get(label, 1.0))
        eff_rps_str = f"{max(0.1, pt_rps):.3f}" if pt_rps > 0 else "1.0"
        pt_dur = 45.0 if label.upper() == "L0" else max(30.0, float(default_duration_s))
        eff_dur_str = str(int(pt_dur))
        cmd = (
            reset_cmd.replace("{label}", label)
            .replace("{rps}", eff_rps_str)
            .replace("{target_rps}", eff_rps_str)
            .replace("{duration}", eff_dur_str)
        )
        env = dict(os.environ)
        env.pop("RSI_FRESH_TTL", None)
        env["RSI_FORCE_RESET"] = "1"
        if run_tag:
            env["RSI_RUN_TAG"] = str(run_tag)
        env["RSI_LOAD_POINT"] = label
        env["RSI_TARGET_RPS"] = str(pt_rps)
        env["RSI_DURATION_S"] = eff_dur_str
        subprocess.run(cmd, shell=True, cwd=str(cwd) if cwd else None, env=env, check=True, timeout=eff_timeout)

    return _hook


def _padded_utc_window(
    raw_load: dict[str, Any],
    pad_s: int = 60,
    *,
    pad_before_s: int = 15,
    pad_after_s: int = 45,
) -> tuple[str | None, str | None]:
    """V10.5: Asymmetric window padding (default -15s / +45s) avoids pulling pre-window fixture spikes
    into the first 1-2 CloudWatch 1-min buckets while still capturing the tail bucket."""
    ws_s = raw_load.get("window_start_utc")
    we_s = raw_load.get("window_end_utc")
    if not ws_s or not we_s:
        return ws_s, we_s
    before = pad_before_s if pad_s == 60 else pad_s
    after = pad_after_s if pad_s == 60 else pad_s
    try:
        dt_s = datetime.fromisoformat(str(ws_s).replace("Z", "+00:00"))
        dt_e = datetime.fromisoformat(str(we_s).replace("Z", "+00:00"))
        if dt_s.tzinfo is None:
            dt_s = dt_s.replace(tzinfo=timezone.utc)
        if dt_e.tzinfo is None:
            dt_e = dt_e.replace(tzinfo=timezone.utc)
        return (dt_s - timedelta(seconds=before)).isoformat(), (dt_e + timedelta(seconds=after)).isoformat()
    except Exception:
        return str(ws_s), str(we_s)


def enable_asg_detailed_monitoring(asg_name: str, region: str = "us-east-1") -> list[str]:
    """V10.5: Best-effort enable 1-min EC2 DetailedMonitoring on all InService ASG instances."""
    try:
        import boto3

        asg = boto3.client("autoscaling", region_name=region)
        groups = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name]).get("AutoScalingGroups") or []
        if not groups:
            return []
        iids = [i["InstanceId"] for i in (groups[0].get("Instances") or []) if i.get("LifecycleState") == "InService"]
        if iids:
            boto3.client("ec2", region_name=region).monitor_instances(InstanceIds=iids)
        return iids
    except Exception:
        return []


def make_asg_capacity_probe(asg_name: str, region: str = "us-east-1") -> Callable[[], dict[str, Any]]:
    """V11: Live ASG + ALB capacity probe for event-driven BURST scale-out & cooldown tracking."""
    def _probe() -> dict[str, Any]:
        try:
            import boto3

            asg = boto3.client("autoscaling", region_name=region)
            groups = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name]).get("AutoScalingGroups") or []
            if not groups:
                return {"desired": 1, "running": 1, "max_capacity": 1}
            g = groups[0]
            instances = g.get("Instances") or []
            in_svc = sum(
                1
                for inst in instances
                if inst.get("LifecycleState") == "InService" and inst.get("HealthStatus") == "Healthy"
            )
            tg_arns = list(g.get("TargetGroupARNs") or [])
            if tg_arns:
                elb = boto3.client("elbv2", region_name=region)
                tg_counts = []
                for arn in tg_arns:
                    desc = elb.describe_target_health(TargetGroupArn=arn).get("TargetHealthDescriptions") or []
                    tg_counts.append(sum(1 for d in desc if (d.get("TargetHealth") or {}).get("State") == "healthy"))
                if tg_counts:
                    in_svc = min(in_svc, min(tg_counts))
            return {
                "desired": int(g.get("DesiredCapacity", 1)),
                "running": max(0, in_svc),
                "max_capacity": int(g.get("MaxSize", 4)),
            }
        except Exception:
            return {"desired": 1, "running": 1, "max_capacity": 4}

    return _probe


def prescale_asg_for_steady_overload(
    asg_name: str,
    min_healthy: int = 2,
    *,
    region: str = "us-east-1",
) -> dict[str, Any]:
    """V11: Deterministically pre-scale M-asg DesiredCapacity >= min_healthy for steady L6_15x/L6_20x.

    Steady L6 measures multi-instance horizontal capacity (cold scale-out lag is measured separately by BURST).
    Pre-setting DesiredCapacity eliminates the 3-minute TargetTracking alarm lag that caused 4/7 suites to time out at 420s.
    """
    try:
        import boto3

        asg = boto3.client("autoscaling", region_name=region)
        groups = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name]).get("AutoScalingGroups") or []
        if not groups:
            return {"prescaled": False, "reason": "asg_not_found"}
        g = groups[0]
        cur_des = int(g.get("DesiredCapacity", 1))
        max_sz = int(g.get("MaxSize", max(cur_des, min_healthy)))
        want = min(max_sz, max(cur_des, int(min_healthy)))
        if want > cur_des:
            asg.set_desired_capacity(AutoScalingGroupName=asg_name, DesiredCapacity=want, HonorCooldown=False)
            return {"prescaled": True, "previous_desired": cur_des, "new_desired": want}
        return {"prescaled": False, "previous_desired": cur_des, "new_desired": cur_des}
    except Exception as exc:
        return {"prescaled": False, "reason": f"{type(exc).__name__}: {exc}"}


def reset_asg_to_single_instance(
    asg_name: str,
    *,
    region: str = "us-east-1",
    timeout_s: float = 180.0,
    poll_s: float = 10.0,
) -> dict[str, Any]:
    """V10.8.1: Scale M-asg back down to DesiredCapacity=1 before BURST so BURST always measures
    honest cold 1->2 scale-out lag instead of inheriting warm instances from L6_15x."""
    import boto3

    asg = boto3.client("autoscaling", region_name=region)
    start = time.monotonic()
    groups = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name]).get("AutoScalingGroups") or []
    if not groups:
        return {"ok": False, "reason": "asg_not_found", "in_service": 0, "desired": 0}
    g = groups[0]
    cur_desired = int(g.get("DesiredCapacity", 1))
    cur_in_svc = sum(1 for i in (g.get("Instances") or []) if i.get("LifecycleState") == "InService")
    if cur_desired <= 1 and cur_in_svc <= 1:
        return {"ok": True, "scaled_down": False, "in_service": cur_in_svc, "desired": cur_desired, "elapsed_s": 0.0}
    try:
        asg.set_desired_capacity(AutoScalingGroupName=asg_name, DesiredCapacity=1, HonorCooldown=False)
    except Exception as exc:
        return {"ok": False, "reason": f"set_desired_failed:{type(exc).__name__}", "in_service": cur_in_svc, "desired": cur_desired}
    while True:
        groups = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name]).get("AutoScalingGroups") or []
        g = groups[0] if groups else {}
        in_svc = sum(1 for i in (g.get("Instances") or []) if i.get("LifecycleState") == "InService")
        des = int(g.get("DesiredCapacity", 0))
        elapsed = time.monotonic() - start
        if in_svc == 1 and des == 1:
            return {"ok": True, "scaled_down": True, "in_service": in_svc, "desired": des, "elapsed_s": round(elapsed, 2)}
        if elapsed >= timeout_s:
            return {"ok": False, "scaled_down": True, "timed_out": True, "in_service": in_svc, "desired": des, "elapsed_s": round(elapsed, 2)}
        time.sleep(min(poll_s, max(0.0, timeout_s - elapsed)))


def wait_for_asg_healthy(
    asg_name: str,
    *,
    min_healthy: int = 2,
    region: str = "us-east-1",
    timeout_s: float = 360.0,
    poll_s: float = 15.0,
    probe_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """V10.1-STAGE-A: Wait until ASG (and attached ALB target groups) reach >= min_healthy & settled.

    Never raises on timeout so DB-bound apps that cannot hit the CPU scale-out threshold still record
    their honest observed ``in_service_healthy`` count.
    """
    def _default_probe() -> dict[str, Any]:
        import boto3

        asg_cli = boto3.client("autoscaling", region_name=region)
        groups = asg_cli.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name]).get("AutoScalingGroups") or []
        if not groups:
            return {"in_service_healthy": 0, "desired": 0, "total_instances": 0, "target_healthy": None}
        g = groups[0]
        instances = g.get("Instances") or []
        in_svc_healthy = sum(
            1
            for inst in instances
            if inst.get("LifecycleState") == "InService" and inst.get("HealthStatus") == "Healthy"
        )
        desired = int(g.get("DesiredCapacity", 0))
        tg_arns = list(g.get("TargetGroupARNs") or [])
        target_healthy: int | None = None
        if tg_arns:
            elb = boto3.client("elbv2", region_name=region)
            counts: list[int] = []
            for arn in tg_arns:
                desc = elb.describe_target_health(TargetGroupArn=arn).get("TargetHealthDescriptions") or []
                counts.append(sum(1 for d in desc if (d.get("TargetHealth") or {}).get("State") == "healthy"))
            target_healthy = min(counts) if counts else 0
        return {
            "in_service_healthy": in_svc_healthy,
            "desired": desired,
            "total_instances": len(instances),
            "target_healthy": target_healthy,
        }

    fn = probe_fn or _default_probe
    start = time.monotonic()
    last: dict[str, Any] = {"in_service_healthy": 0, "desired": 0, "total_instances": 0, "target_healthy": None}
    while True:
        last = dict(fn())
        in_svc = int(last.get("in_service_healthy", 0))
        desired = int(last.get("desired", 0))
        total_inst = int(last.get("total_instances", in_svc))
        tg_ok = last.get("target_healthy") is None or int(last["target_healthy"]) >= min_healthy
        settled = total_inst == desired and in_svc == desired
        if in_svc >= min_healthy and tg_ok and settled:
            return {
                "ok": True,
                "timed_out": False,
                "settled": True,
                "min_healthy_required": int(min_healthy),
                "elapsed_s": round(time.monotonic() - start, 2),
                **last,
            }
        elapsed = time.monotonic() - start
        if elapsed >= timeout_s:
            return {
                "ok": False,
                "timed_out": True,
                "settled": settled,
                "min_healthy_required": int(min_healthy),
                "elapsed_s": round(elapsed, 2),
                **last,
            }
        sleep_for = min(max(0.0, poll_s), max(0.0, timeout_s - elapsed))
        if sleep_for > 0:
            time.sleep(sleep_for)


def collect_rds_1m_cpu_metrics(
    *,
    rds_instance_id: str,
    region: str = "us-east-1",
    start_utc: str,
    end_utc: str,
) -> dict[str, Any]:
    """V10.4: Collect 1-min AWS/RDS CPUUtilization for an RDS DB instance."""
    import boto3

    cw = boto3.client("cloudwatch", region_name=region)
    resp = cw.get_metric_statistics(
        Namespace="AWS/RDS",
        MetricName="CPUUtilization",
        Dimensions=[{"Name": "DBInstanceIdentifier", "Value": rds_instance_id}],
        StartTime=start_utc,
        EndTime=end_utc,
        Period=60,
        Statistics=["Average", "Maximum"],
    )
    pts = sorted(resp.get("Datapoints") or [], key=lambda d: d["Timestamp"])
    return {
        "rds_instance_id": rds_instance_id,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "avg_1m_pct": [round(float(d.get("Average", 0.0)), 2) for d in pts],
        "max_1m_pct": [round(float(d.get("Maximum", 0.0)), 2) for d in pts],
    }


def _parse_utc_dt(ts_val: Any) -> datetime | None:
    if isinstance(ts_val, datetime):
        return ts_val if ts_val.tzinfo is not None else ts_val.replace(tzinfo=timezone.utc)
    if not ts_val:
        return None
    try:
        dt = datetime.fromisoformat(str(ts_val).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _sum_cw_metric_prorated(
    cw_client: Any,
    *,
    namespace: str,
    metric_name: str,
    dimensions: list[dict[str, str]],
    start_utc: str,
    end_utc: str,
    statistic: str = "Sum",
) -> float:
    """V11.3: Fetch 1-min CloudWatch metric datapoints and prorate boundary buckets strictly to [start_utc, end_utc].

    Matches `benchmarks/scripts/evaluate_baseline.py:_sum_cw_metric_prorated` 1:1 so M-asg and Serverless
    baselines share identical DynamoDB/ALB accounting with zero pre-window reset spillover.
    """
    dt_s = _parse_utc_dt(start_utc)
    dt_e = _parse_utc_dt(end_utc)
    if dt_s is not None and dt_e is not None and dt_e > dt_s:
        q_start: Any = dt_s.replace(second=0, microsecond=0)
        q_end: Any = (dt_e + timedelta(minutes=2)).replace(second=0, microsecond=0)
    else:
        q_start, q_end = start_utc, end_utc
    try:
        resp = cw_client.get_metric_statistics(
            Namespace=namespace,
            MetricName=metric_name,
            Dimensions=dimensions,
            StartTime=q_start,
            EndTime=q_end,
            Period=60,
            Statistics=[statistic],
        )
    except Exception:
        return 0.0

    total = 0.0
    for dp in resp.get("Datapoints") or []:
        val = float(dp.get(statistic) or 0.0)
        ts = _parse_utc_dt(dp.get("Timestamp"))
        if ts is not None and dt_s is not None and dt_e is not None and dt_e > dt_s:
            b_end = ts + timedelta(seconds=60)
            ov_s = max(0.0, (min(dt_e, b_end) - max(dt_s, ts)).total_seconds())
            if ov_s > 0:
                total += val * (ov_s / 60.0)
        else:
            total += val
    return total


def collect_dynamodb_consumed_capacity(
    *,
    table_names: list[str],
    region: str = "us-east-1",
    start_utc: str,
    end_utc: str,
    total_sent: int = 0,
    prices: dict[str, Any] | None = None,
    cw_client: Any | None = None,
    ddb_client: Any | None = None,
    gsis_by_table: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """V10.7 / V11.3: Collect AWS/DynamoDB ConsumedReadCapacityUnits / ConsumedWriteCapacityUnits (Sum)
    across BOTH base tables AND all GSIs, prorated strictly to [start_utc, end_utc] (aligned 1:1 with
    `benchmarks/scripts/evaluate_baseline.py`), and compute on-demand variable cost from `prices_us_east_1.json`.
    """
    clean_tables = [t.strip() for t in table_names if t and t.strip()]
    if not clean_tables:
        return {"tables": {}, "gsis": {}, "total_rru": 0.0, "total_wru": 0.0, "dynamodb_var_cost_usd": 0.0, "per_request_var_cost_usd": 0.0}

    if cw_client is None:
        import boto3

        cw = boto3.client("cloudwatch", region_name=region)
        ddb = ddb_client or boto3.client("dynamodb", region_name=region)
    else:
        cw = cw_client
        ddb = ddb_client

    p = prices or load_prices()
    rru_rate = float(p["dynamodb"]["on_demand_rru_per_million"])
    wru_rate = float(p["dynamodb"]["on_demand_wru_per_million"])

    resolved_gsis: dict[str, list[str]] = {}
    for tname in clean_tables:
        if gsis_by_table is not None and tname in gsis_by_table:
            resolved_gsis[tname] = [str(g) for g in gsis_by_table[tname] if g]
        elif ddb is not None:
            try:
                desc = ddb.describe_table(TableName=tname).get("Table") or {}
                resolved_gsis[tname] = [str(g["IndexName"]) for g in (desc.get("GlobalSecondaryIndexes") or []) if g.get("IndexName")]
            except Exception:
                resolved_gsis[tname] = []
        else:
            resolved_gsis[tname] = []

    by_table: dict[str, dict[str, Any]] = {}
    total_rru = 0.0
    total_wru = 0.0
    for tname in clean_tables:
        base_dims = [{"Name": "TableName", "Value": tname}]
        t_rru = _sum_cw_metric_prorated(
            cw, namespace="AWS/DynamoDB", metric_name="ConsumedReadCapacityUnits",
            dimensions=base_dims, start_utc=start_utc, end_utc=end_utc,
        )
        t_wru = _sum_cw_metric_prorated(
            cw, namespace="AWS/DynamoDB", metric_name="ConsumedWriteCapacityUnits",
            dimensions=base_dims, start_utc=start_utc, end_utc=end_utc,
        )
        gsi_detail: dict[str, dict[str, float]] = {}
        for gsi in resolved_gsis.get(tname, []):
            g_dims = [{"Name": "TableName", "Value": tname}, {"Name": "GlobalSecondaryIndexName", "Value": gsi}]
            g_rru = _sum_cw_metric_prorated(
                cw, namespace="AWS/DynamoDB", metric_name="ConsumedReadCapacityUnits",
                dimensions=g_dims, start_utc=start_utc, end_utc=end_utc,
            )
            g_wru = _sum_cw_metric_prorated(
                cw, namespace="AWS/DynamoDB", metric_name="ConsumedWriteCapacityUnits",
                dimensions=g_dims, start_utc=start_utc, end_utc=end_utc,
            )
            gsi_detail[gsi] = {"rru": round(g_rru, 2), "wru": round(g_wru, 2)}
            t_rru += g_rru
            t_wru += g_wru
        entry: dict[str, Any] = {"rru": round(t_rru, 2), "wru": round(t_wru, 2)}
        if gsi_detail:
            entry["gsis"] = gsi_detail
        by_table[tname] = entry
        total_rru += t_rru
        total_wru += t_wru

    var_cost = (total_rru / 1_000_000.0) * rru_rate + (total_wru / 1_000_000.0) * wru_rate
    per_req = (var_cost / float(total_sent)) if total_sent > 0 else 0.0
    return {
        "pricing_source": "config/prices_us_east_1.json",
        "prorated": True,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "tables": by_table,
        "gsis": resolved_gsis,
        "total_rru": round(total_rru, 2),
        "total_wru": round(total_wru, 2),
        "on_demand_rru_per_million": rru_rate,
        "on_demand_wru_per_million": wru_rate,
        "dynamodb_var_cost_usd": round(var_cost, 6),
        "per_request_var_cost_usd": round(per_req, 9),
    }


def _alb_cw_dimension(alb_arn_or_dim: str) -> str:
    s = str(alb_arn_or_dim or "").strip()
    if ":loadbalancer/" in s:
        return s.split(":loadbalancer/", 1)[1]
    return s


def collect_alb_lcu_usage(
    *,
    alb_dimensions: list[str],
    region: str = "us-east-1",
    start_utc: str,
    end_utc: str,
    total_sent: int = 0,
    prices: dict[str, Any] | None = None,
    cw_client: Any | None = None,
) -> dict[str, Any]:
    """V11.3: Collect prorated AWS/ApplicationELB `ConsumedLCUs` (LCU-hours) across ALB dimensions."""
    dims = [_alb_cw_dimension(d) for d in alb_dimensions if str(d or "").strip()]
    if not dims:
        return {"albs": {}, "total_lcu_hours": 0.0, "alb_lcu_var_cost_usd": 0.0, "per_request_var_cost_usd": 0.0}
    if cw_client is None:
        import boto3

        cw = boto3.client("cloudwatch", region_name=region)
    else:
        cw = cw_client

    p = prices or load_prices()
    lcu_rate = float((p.get("alb") or {}).get("lcu_hourly", 0.008))
    by_alb: dict[str, float] = {}
    total_lcu_hours = 0.0
    for dim in dims:
        # ConsumedLCUs Average over each 1-min bucket * (ov_s / 60) gives LCU-minutes -> /60 gives LCU-hours
        lcu_minutes = _sum_cw_metric_prorated(
            cw,
            namespace="AWS/ApplicationELB",
            metric_name="ConsumedLCUs",
            dimensions=[{"Name": "LoadBalancer", "Value": dim}],
            start_utc=start_utc,
            end_utc=end_utc,
            statistic="Average",
        )
        lcu_hrs = lcu_minutes / 60.0
        by_alb[dim] = round(lcu_hrs, 6)
        total_lcu_hours += lcu_hrs

    var_cost = total_lcu_hours * lcu_rate
    per_req = (var_cost / float(total_sent)) if total_sent > 0 else 0.0
    return {
        "pricing_source": "config/prices_us_east_1.json",
        "start_utc": start_utc,
        "end_utc": end_utc,
        "albs": by_alb,
        "total_lcu_hours": round(total_lcu_hours, 6),
        "lcu_hourly_usd": lcu_rate,
        "alb_lcu_var_cost_usd": round(var_cost, 6),
        "per_request_var_cost_usd": round(per_req, 9),
    }


_FIXTURE_POLLUTION_STATUS_CODES = frozenset({"400", "404", "409", "410", "422"})


def detect_fixture_pollution(
    point_res: dict[str, Any],
    prior_results: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    """V11.2: Detect stale/exhausted one-shot fixture pollution (e.g. skipped post_warmup_reset).

    Flags a non-BURST steady point when >=2 categories exhibit >=25% error rate dominated (>=80%) by
    4xx client/missing-state status codes (`400/404/409/410/422`, NOT 5xx/0 saturation), while those
    same categories were clean (<=5% error rate) at an earlier steady point (`L1..L4`).
    """
    lbl = str(point_res.get("label") or "").upper()
    if lbl in ("L0", "BURST"):
        return None
    cats = ((point_res.get("load") or {}).get("categories") or {}) if isinstance(point_res.get("load"), dict) else {}
    if not isinstance(cats, dict) or not cats:
        return None

    polluted: list[tuple[str, float]] = []
    for cid, cm in cats.items():
        if not isinstance(cm, dict):
            continue
        cnt = int(cm.get("count") or 0)
        er = float(cm.get("error_rate") or 0.0)
        if cnt < 5 or er < 0.25:
            continue
        codes = cm.get("error_status_counts") or {}
        if not isinstance(codes, dict) or not codes:
            continue
        tot_err = sum(int(v or 0) for v in codes.values())
        client_4xx = sum(int(v or 0) for k, v in codes.items() if str(k) in _FIXTURE_POLLUTION_STATUS_CODES)
        if tot_err > 0 and (client_4xx / tot_err) >= 0.80:
            polluted.append((str(cid), er))

    if len(polluted) < 2:
        return None

    if prior_results:
        had_clean_earlier = False
        for plbl in ("L1", "L2", "L3", "L4"):
            pr = prior_results.get(plbl)
            if not isinstance(pr, dict):
                continue
            pcats = ((pr.get("load") or {}).get("categories") or {}) if isinstance(pr.get("load"), dict) else {}
            if any(
                cid in pcats
                and int((pcats[cid] or {}).get("count") or 0) >= 5
                and (
                    float((pcats[cid] or {}).get("error_rate")) <= 0.05
                    if (pcats[cid] or {}).get("error_rate") is not None
                    else False
                )
                for cid, _ in polluted
            ):
                had_clean_earlier = True
                break
        if not had_clean_earlier:
            return None

    summary_items = ", ".join(f"{cid}={er*100:.1f}%" for cid, er in sorted(polluted, key=lambda x: -x[1])[:4])
    return (
        f"[V11.2-FIXTURE-POLLUTION] {lbl or 'point'} has {len(polluted)} categories with >=25% 4xx "
        f"(stale/consumed fixtures, not 5xx saturation): {summary_items}"
    )


def _is_reusable_point_json(pt_file: Path, label: str, target_rps: float) -> dict[str, Any] | None:
    """V10.6 / V11.2: Return parsed point.json if it is a complete, non-polluted checkpoint for ``(label, target_rps)``."""
    if not pt_file.is_file():
        return None
    try:
        data = json.loads(pt_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or str(data.get("label") or "") != label:
        return None
    if data.get("fixture_pollution_warning"):
        return None
    try:
        prev_rps = float(data.get("target_rps"))
    except (TypeError, ValueError):
        return None
    tol = max(0.01, 0.01 * max(abs(float(target_rps)), 1.0))
    if abs(prev_rps - float(target_rps)) > tol:
        return None
    load = data.get("load")
    if not isinstance(load, dict):
        return None
    cats = load.get("categories")
    if float(target_rps) > 0.0 and (not isinstance(cats, dict) or not cats):
        return None
    return data


def _collect_point_telemetry(
    result: dict[str, Any],
    *,
    raw: dict[str, Any],
    region: str = "us-east-1",
    asg_name: str | None = None,
    cw_namespace: str | None = None,
    rds_instance_id: str | None = None,
    dynamodb_tables: list[str] | None = None,
    alb_dimensions: list[str] | None = None,
    cpu_collector: Callable[..., dict[str, Any]] | None = None,
    mem_collector: Callable[..., dict[str, Any]] | None = None,
    db_cpu_collector: Callable[..., dict[str, Any]] | None = None,
    dynamodb_collector: Callable[..., dict[str, Any]] | None = None,
    alb_lcu_collector: Callable[..., dict[str, Any]] | None = None,
    settle_delay_s: float = 0.0,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """V11 / V11.3: Collect 1-min CloudWatch EC2/CWAgent/RDS/DynamoDB(+GSI)/ALB-LCU telemetry into ``result``."""
    if not (asg_name or rds_instance_id or dynamodb_tables or alb_dimensions):
        return result
    if settle_delay_s > 0.0:
        time.sleep(float(settle_delay_s))
    win_s, win_e = _padded_utc_window(raw)
    headroom: dict[str, Any] = {}
    if asg_name:
        c_fn = cpu_collector or collect_asg_1m_cpu_metrics
        headroom["asg_cpu"] = c_fn(asg_name=asg_name, region=region, start_utc=win_s, end_utc=win_e)
        if cw_namespace:
            m_fn = mem_collector or collect_cwagent_memory_metrics
            headroom["cwagent_memory"] = m_fn(
                asg_name=asg_name,
                cw_namespace=cw_namespace,
                region=region,
                start_utc=win_s,
                end_utc=win_e,
            )
    if rds_instance_id:
        db_fn = db_cpu_collector or collect_rds_1m_cpu_metrics
        db_metrics = db_fn(rds_instance_id=rds_instance_id, region=region, start_utc=win_s, end_utc=win_e)
        headroom["rds_cpu"] = db_metrics
        headroom["db_cpu_1m_pct"] = db_metrics.get("avg_1m_pct") or []
    if dynamodb_tables:
        # V11.3: Pass exact active [window_start_utc, window_end_utc] (NOT -15s/+45s padded window)
        # so pre-point reset/seed WRUs never leak into prorated DynamoDB variable cost!
        exact_s = str(raw.get("window_start_utc") or win_s or "")
        exact_e = str(raw.get("window_end_utc") or win_e or "")
        ddb_fn = dynamodb_collector or collect_dynamodb_consumed_capacity
        ddb_metrics = ddb_fn(
            table_names=list(dynamodb_tables),
            region=region,
            start_utc=exact_s,
            end_utc=exact_e,
            total_sent=int(raw.get("total_sent") or 0),
        )
        result["dynamodb_usage"] = ddb_metrics
        result["per_request_var_cost_usd"] = float(ddb_metrics.get("per_request_var_cost_usd", 0.0))
    if alb_dimensions:
        exact_s = str(raw.get("window_start_utc") or win_s or "")
        exact_e = str(raw.get("window_end_utc") or win_e or "")
        alb_fn = alb_lcu_collector or collect_alb_lcu_usage
        alb_metrics = alb_fn(
            alb_dimensions=list(alb_dimensions),
            region=region,
            start_utc=exact_s,
            end_utc=exact_e,
            total_sent=int(raw.get("total_sent") or 0),
        )
        result["alb_lcu_usage"] = alb_metrics
        result["per_request_var_cost_usd"] = round(
            float(result.get("per_request_var_cost_usd") or 0.0) + float(alb_metrics.get("per_request_var_cost_usd") or 0.0),
            9,
        )
    if headroom:
        result["host_headroom"] = headroom
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_p = out_path.with_suffix(".json.tmp")
        tmp_p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_p.replace(out_path)
    return result


def run_standard_load_point(
    *,
    run_tag: str,
    point_label: str,
    base_url: str,
    target_rps: float,
    scenarios: list[dict[str, Any]],
    calibration: CalibrationReport | None = None,
    region: str = "us-east-1",
    duration_s: float = 60.0,
    adaptive: bool = False,
    adaptive_max_duration_s: float | None = None,
    convergence_rel_tol: float | None = None,
    skip_warmup_slices: int = 0,
    warmup_slice_s: float | None = None,
    min_healthy_instances: int | None = None,
    scale_wait_timeout_s: float = 420.0,
    asg_waiter: Callable[[str, int], dict[str, Any]] | None = None,
    warmup_runner: Callable[[float, float, list[dict[str, Any]]], Any] | None = None,
    burst_baseline_rps: float | None = None,
    burst_canary_duration_s: float | None = None,
    burst_capacity_probe: Callable[[], dict[str, Any]] | None = None,
    min_samples_per_category: int | None = None,
    canary_specs: list[Any] | None = None,
    canary_render_hook: Callable[[str, float, float], list[Any]] | None = None,
    canary_runner: Callable[[str, list[Any], float], dict[str, Any]] | None = None,
    in_region_canary: bool = True,
    asg_name: str | None = None,
    cw_namespace: str | None = None,
    rds_instance_id: str | None = None,
    dynamodb_tables: list[str] | None = None,
    alb_dimensions: list[str] | None = None,
    cpu_collector: Callable[..., dict[str, Any]] | None = None,
    mem_collector: Callable[..., dict[str, Any]] | None = None,
    db_cpu_collector: Callable[..., dict[str, Any]] | None = None,
    dynamodb_collector: Callable[..., dict[str, Any]] | None = None,
    alb_lcu_collector: Callable[..., dict[str, Any]] | None = None,
    reset_hook: Callable[[str], None] | None = None,
    render_hook: Callable[[str, float, float], Any] | None = None,
    load_runner: Callable[[str, float, float, list[dict[str, Any]]], dict[str, Any]] | None = None,
    defer_cw_collection: bool = False,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """A-OPT-1 / V2-OPT-2 / V6-OPT-1: Execute one standardized load point.

    Flow: reset -> render (scenarios + optional fresh canary_specs/trigger_pool) ->
    concurrent open-loop load + async canary -> SLO eval -> save.
    ``render_hook`` may return either ``scenarios`` (list) or ``(scenarios, canary_specs)`` (2-tuple).
    """
    if reset_hook is not None:
        reset_hook(point_label)
    active_scenarios = scenarios
    active_canaries = canary_specs
    if render_hook is not None:
        rendered = render_hook(point_label, target_rps, duration_s)
        if isinstance(rendered, tuple) and len(rendered) == 2:
            active_scenarios, active_canaries = rendered
        else:
            active_scenarios = rendered
    if canary_render_hook is not None:
        active_canaries = canary_render_hook(point_label, target_rps, duration_s)

    effective_canary_duration_s = (
        float(burst_canary_duration_s)
        if point_label.upper() == "BURST" and burst_canary_duration_s is not None
        else (240.0 if point_label.upper() == "BURST" and adaptive else float(duration_s))
    )

    scale_readiness: dict[str, Any] | None = None
    if asg_name and cpu_collector is None:
        enable_asg_detailed_monitoring(str(asg_name), region=region)
    if point_label.upper() == "BURST" and asg_name and load_runner is None and asg_waiter is None:
        # V10.8.1: Ensure BURST always starts cold from 1 instance (never inherits 2 warm instances from L6_15x)
        scale_readiness = reset_asg_to_single_instance(str(asg_name), region=region, timeout_s=180.0)
    if min_healthy_instances is not None and min_healthy_instances > 0 and (asg_name or asg_waiter):
        # V10.8 + V11: Pre-scale DesiredCapacity on live AWS for steady L6 and drive concurrent warmup traffic
        # while polling until ASG/ALB reaches >= min_healthy, then re-reset DB so L6 measures clean state!
        import threading

        prescale_meta: dict[str, Any] = {}
        if asg_waiter is None and load_runner is None and asg_name and int(min_healthy_instances) >= 2:
            prescale_meta = prescale_asg_for_steady_overload(
                str(asg_name), min_healthy=int(min_healthy_instances), region=region
            )

        def _drive_scale_wait(wait_fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
            should_warmup = (
                int(min_healthy_instances) >= 2
                and float(target_rps) > 0.0
                and bool(active_scenarios)
                and (warmup_runner is not None or load_runner is None)
            )
            if not should_warmup:
                res = dict(wait_fn())
                res.setdefault("warmup_traffic_sent", False)
                res.setdefault("warmup_slices", 0)
                return res

            stop_ev = threading.Event()
            slice_counter = [0]

            def _warmup_loop() -> None:
                while not stop_ev.is_set():
                    try:
                        if warmup_runner is not None:
                            warmup_runner(float(target_rps), 30.0, active_scenarios)
                        else:
                            run_in_region_open_loop_load(
                                run_tag=run_tag,
                                base_url=base_url,
                                target_rps=float(target_rps),
                                duration_s=30.0,
                                scenarios=active_scenarios,
                                region=region,
                                min_samples_for_p99=None,
                            )
                        slice_counter[0] += 1
                    except Exception:
                        stop_ev.wait(5.0)

            t_warm = threading.Thread(target=_warmup_loop, daemon=True)
            t_warm.start()
            try:
                res = dict(wait_fn())
            finally:
                stop_ev.set()
                t_warm.join(timeout=45.0)
            res["warmup_traffic_sent"] = True
            res["warmup_slices"] = slice_counter[0]
            return res

        if asg_waiter is not None:
            scale_readiness = _drive_scale_wait(lambda: asg_waiter(asg_name or "", int(min_healthy_instances)))
        else:
            quick = wait_for_asg_healthy(
                str(asg_name),
                min_healthy=int(min_healthy_instances),
                region=region,
                timeout_s=0.0,
            )
            if quick.get("ok"):
                quick["warmup_traffic_sent"] = False
                quick["warmup_slices"] = 0
                scale_readiness = quick
            else:
                scale_readiness = _drive_scale_wait(
                    lambda: wait_for_asg_healthy(
                        str(asg_name),
                        min_healthy=int(min_healthy_instances),
                        region=region,
                        timeout_s=float(scale_wait_timeout_s),
                    )
                )
            if prescale_meta:
                scale_readiness["prescale"] = prescale_meta

        # V11: Re-reset DB & reload rendered pools AFTER warmup traffic mutated tables/consumed one-shot fixtures!
        if (
            scale_readiness
            and scale_readiness.get("warmup_traffic_sent")
            and reset_hook is not None
            and asg_waiter is None
        ):
            reset_hook(point_label)
            if render_hook is not None:
                rendered_post = render_hook(point_label, target_rps, duration_s)
                if isinstance(rendered_post, tuple) and len(rendered_post) == 2:
                    active_scenarios, active_canaries = rendered_post
                else:
                    active_scenarios = rendered_post
            if canary_render_hook is not None:
                active_canaries = canary_render_hook(point_label, target_rps, duration_s)
            scale_readiness["post_warmup_reset"] = True

    if active_canaries and canary_runner is None:
        active_canaries = scale_canary_specs_for_point(
            active_canaries,
            point_label=point_label,
            target_rps=target_rps,
            duration_s=effective_canary_duration_s,
        )

    def _resolve_burst_baseline() -> float:
        if burst_baseline_rps is not None and float(burst_baseline_rps) > 0.0:
            return float(burst_baseline_rps)
        if calibration is not None and float(calibration.load_points_rps.get("L2", 0.0)) > 0.0:
            return float(calibration.load_points_rps["L2"])
        # Canonical L2 / L6_15x ratio = 0.40 / 1.50
        return round(max(1.0, float(target_rps) * (0.40 / 1.50)), 3)

    def _exec_main_load() -> dict[str, Any]:
        if load_runner is not None:
            return load_runner(point_label, target_rps, duration_s, active_scenarios)
        if float(target_rps) <= 0.0:
            # V10.6: Idle point (L0) never needs a 240s adaptive convergence loop
            idle_dur = min(float(duration_s), 45.0)
            return run_in_region_open_loop_load(
                run_tag=run_tag,
                base_url=base_url,
                target_rps=0.0,
                duration_s=idle_dur,
                scenarios=active_scenarios,
                region=region,
                min_samples_for_p99=None,
            )
        if point_label.upper() == "BURST" and adaptive:
            cap_probe = burst_capacity_probe or (
                make_asg_capacity_probe(str(asg_name), region=region) if asg_name else None
            )
            return run_event_driven_burst_load(
                run_tag=run_tag,
                base_url=base_url,
                baseline_rps=_resolve_burst_baseline(),
                peak_rps=target_rps,
                scenarios=active_scenarios,
                region=region,
                capacity_probe=cap_probe,
            )
        if adaptive:
            extra_kw: dict[str, Any] = {}
            if adaptive_max_duration_s is not None:
                extra_kw["max_duration_s"] = float(adaptive_max_duration_s)
            if convergence_rel_tol is not None:
                extra_kw["convergence_rel_tol"] = float(convergence_rel_tol)
            if warmup_slice_s is not None:
                extra_kw["warmup_slice_s"] = float(warmup_slice_s)
            eff_min_samples = min_samples_per_category or (30 if point_label.upper() == "L1" else 100)
            return run_adaptive_steady_load(
                run_tag=run_tag,
                base_url=base_url,
                target_rps=target_rps,
                scenarios=active_scenarios,
                region=region,
                min_samples_per_category=eff_min_samples,
                skip_warmup_slices=max(0, int(skip_warmup_slices)),
                **extra_kw,
            )
        return run_in_region_open_loop_load(
            run_tag=run_tag,
            base_url=base_url,
            target_rps=target_rps,
            duration_s=duration_s,
            scenarios=active_scenarios,
            region=region,
            min_samples_for_p99=min_samples_per_category,
        )

    canary_res: dict[str, Any] | None = None
    if active_canaries:
        if canary_runner is not None:
            c_runner = canary_runner
        elif in_region_canary and load_runner is None:
            c_runner = lambda url, specs, dur: run_in_region_async_canary_probe(run_tag, url, specs, dur, region=region)
        else:
            c_runner = lambda url, specs, dur: run_async_canary_probe(url, specs, dur)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pair_pool:
            main_fut = pair_pool.submit(_exec_main_load)
            canary_fut = pair_pool.submit(c_runner, base_url, active_canaries, effective_canary_duration_s)
            raw = main_fut.result()
            canary_res = canary_fut.result()
    else:
        raw = _exec_main_load()

    if canary_res is not None:
        cats_map = raw.setdefault("categories", {})
        for cid, cmetrics in (canary_res.get("by_category") or {}).items():
            target_cat = cats_map.setdefault(
                cid,
                {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "error_rate": 0.0, "throughput_rps": 0.0, "count": 0},
            )
            if cmetrics.get("async_completion_p50_s") is not None:
                target_cat["async_completion_p50_s"] = cmetrics["async_completion_p50_s"]
            if cmetrics.get("async_completion_p95_s") is not None:
                target_cat["async_completion_p95_s"] = cmetrics["async_completion_p95_s"]
            if cmetrics.get("async_completion_p99_s") is not None:
                target_cat["async_completion_p99_s"] = cmetrics["async_completion_p99_s"]
                target_cat["async_p99_s"] = cmetrics["async_completion_p99_s"]
            if cmetrics.get("async_completion_rate") is not None:
                target_cat["async_completion_rate"] = cmetrics["async_completion_rate"]

    result: dict[str, Any] = {
        "label": point_label,
        "target_rps": target_rps,
        "load": raw,
    }
    if scale_readiness is not None:
        result["asg_scale_readiness"] = scale_readiness
    if canary_res is not None:
        result["async_canary"] = canary_res
        result["q2_canary_requests_total"] = int(canary_res.get("q2_canary_requests_total", 0))

    if not defer_cw_collection and (asg_name or rds_instance_id or dynamodb_tables or alb_dimensions):
        _collect_point_telemetry(
            result,
            raw=raw,
            region=region,
            asg_name=asg_name,
            cw_namespace=cw_namespace,
            rds_instance_id=rds_instance_id,
            dynamodb_tables=dynamodb_tables,
            alb_dimensions=alb_dimensions,
            cpu_collector=cpu_collector,
            mem_collector=mem_collector,
            db_cpu_collector=db_cpu_collector,
            dynamodb_collector=dynamodb_collector,
            alb_lcu_collector=alb_lcu_collector,
            settle_delay_s=0.0,
            out_path=None,
        )

    if calibration is not None:
        slos = (
            calibration.burst_slos_anchored_l4
            if point_label.upper() == "BURST"
            else calibration.steady_slos_by_point.get(point_label, calibration.burst_slos_anchored_l4)
        )
        all_ok, eval_rows = evaluate_k6_categories(
            raw.get("categories") or {}, slos, min_samples_per_category=min_samples_per_category
        )
        result["all_slo_passed"] = all_ok
        result["category_results"] = [r.model_dump() for r in eval_rows]

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    return result


def run_bench_sweep(
    *,
    run_tag: str,
    base_url: str,
    points: list[tuple[str, float]],
    scenarios: list[dict[str, Any]],
    out_dir: Path,
    calibration: CalibrationReport | None = None,
    region: str = "us-east-1",
    duration_s: float = 60.0,
    adaptive: bool = False,
    adaptive_max_duration_s: float | None = None,
    convergence_rel_tol: float | None = None,
    skip_warmup_slices: int = 0,
    warmup_slice_s: float | None = None,
    min_healthy_by_point: dict[str, int] | None = None,
    scale_wait_timeout_s: float = 420.0,
    asg_waiter: Callable[[str, int], dict[str, Any]] | None = None,
    warmup_runner: Callable[[float, float, list[dict[str, Any]]], Any] | None = None,
    burst_baseline_rps: float | None = None,
    burst_canary_duration_s: float | None = None,
    burst_capacity_probe: Callable[[], dict[str, Any]] | None = None,
    min_samples_per_category: int | None = None,
    canary_specs: list[Any] | None = None,
    canary_render_hook: Callable[[str, float, float], list[Any]] | None = None,
    canary_runner: Callable[[str, list[Any], float], dict[str, Any]] | None = None,
    in_region_canary: bool = True,
    asg_name: str | None = None,
    cw_namespace: str | None = None,
    rds_instance_id: str | None = None,
    dynamodb_tables: list[str] | None = None,
    alb_dimensions: list[str] | None = None,
    cpu_collector: Callable[..., dict[str, Any]] | None = None,
    mem_collector: Callable[..., dict[str, Any]] | None = None,
    db_cpu_collector: Callable[..., dict[str, Any]] | None = None,
    dynamodb_collector: Callable[..., dict[str, Any]] | None = None,
    alb_lcu_collector: Callable[..., dict[str, Any]] | None = None,
    reset_cmd: str | None = None,
    reset_cwd: Path | None = None,
    reset_timeout_s: float = 900.0,
    reuse_from_points: dict[str, dict[str, Any]] | None = None,
    resume_existing: bool = False,
    overlap_cw_collection: bool = False,
    cw_settle_delay_s: float | None = None,
    reset_hook: Callable[[str], None] | None = None,
    render_hook: Callable[[str, float, float], Any] | None = None,
    load_runner: Callable[[str, float, float, list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A-OPT-3 / E-OPT-1 / V3-OPT-5 / V10.6 / V11: Batch-execute a full ladder or 8-point E_FULL sweep.

    When ``reuse_from_points`` is supplied (e.g., winner had 0 kept D-local rounds so `tuned == init`),
    matching points are reused verbatim without re-running AWS load windows!
    When ``resume_existing=True``, already-completed on-disk ``point.json`` files matching ``(label, target_rps)``
    are skipped idempotently and ``sweep_checkpoint.json`` is updated after every single point.
    When ``overlap_cw_collection=True``, 1-min CloudWatch/DynamoDB metric queries for point N are pipelined
    in the background while point N+1 resets and runs, eliminating tail-bucket wait time between points.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    reusable = reuse_from_points or {}
    pts_rps_map = {lbl: float(r) for lbl, r in points}
    eff_reset_dur = float(adaptive_max_duration_s or (240.0 if adaptive else duration_s))
    effective_reset = reset_hook or (
        build_subprocess_reset_hook(
            reset_cmd,
            cwd=reset_cwd,
            timeout_s=float(reset_timeout_s),
            run_tag=run_tag,
            points_rps_map=pts_rps_map,
            default_duration_s=eff_reset_dur,
        )
        if reset_cmd
        else None
    )

    results: dict[str, Any] = {}
    reused_labels: list[str] = []
    executed_labels: list[str] = []
    ckpt_path = out_dir / "sweep_checkpoint.json"
    has_telemetry_targets = bool(asg_name or rds_instance_id or dynamodb_tables or alb_dimensions)
    use_cw_pipeline = bool(overlap_cw_collection and has_telemetry_targets)
    all_live_collectors = (
        cpu_collector is None and mem_collector is None and db_cpu_collector is None and dynamodb_collector is None
    )
    eff_settle_s = (
        float(cw_settle_delay_s)
        if cw_settle_delay_s is not None
        else (15.0 if (use_cw_pipeline and all_live_collectors and load_runner is None) else 0.0)
    )

    def _write_checkpoint() -> None:
        ckpt_path.write_text(
            json.dumps(
                {
                    "run_tag": run_tag,
                    "points_total": len(points),
                    "completed_points": list(results.keys()),
                    "executed_points": executed_labels,
                    "reused_points": reused_labels,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    cw_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2) if use_cw_pipeline else None
    cw_futures: list[tuple[str, concurrent.futures.Future[dict[str, Any]]]] = []
    try:
        for label, rps in points:
            pt_file = out_dir / label / "point.json"
            if label in reusable:
                pt_file.parent.mkdir(parents=True, exist_ok=True)
                cached = dict(reusable[label])
                cached["reused_from_e_init"] = True
                pt_file.write_text(json.dumps(cached, ensure_ascii=False, indent=2), encoding="utf-8")
                results[label] = cached
                reused_labels.append(label)
                _write_checkpoint()
                continue

            if resume_existing:
                existing = _is_reusable_point_json(pt_file, label, rps)
                if existing is not None:
                    results[label] = existing
                    reused_labels.append(label)
                    _write_checkpoint()
                    continue

            res = run_standard_load_point(
                run_tag=run_tag,
                point_label=label,
                base_url=base_url,
                target_rps=rps,
                scenarios=scenarios,
                calibration=calibration,
                region=region,
                duration_s=duration_s,
                adaptive=adaptive,
                adaptive_max_duration_s=adaptive_max_duration_s,
                convergence_rel_tol=convergence_rel_tol,
                skip_warmup_slices=skip_warmup_slices,
                warmup_slice_s=warmup_slice_s,
                min_healthy_instances=(min_healthy_by_point or {}).get(label),
                scale_wait_timeout_s=scale_wait_timeout_s,
                asg_waiter=asg_waiter,
                warmup_runner=warmup_runner,
                burst_baseline_rps=burst_baseline_rps,
                burst_canary_duration_s=burst_canary_duration_s,
                burst_capacity_probe=burst_capacity_probe,
                min_samples_per_category=min_samples_per_category,
                canary_specs=canary_specs,
                canary_render_hook=canary_render_hook,
                canary_runner=canary_runner,
                in_region_canary=in_region_canary,
                asg_name=asg_name,
                cw_namespace=cw_namespace,
                rds_instance_id=rds_instance_id,
                dynamodb_tables=dynamodb_tables,
                alb_dimensions=alb_dimensions,
                cpu_collector=cpu_collector,
                mem_collector=mem_collector,
                db_cpu_collector=db_cpu_collector,
                dynamodb_collector=dynamodb_collector,
                alb_lcu_collector=alb_lcu_collector,
                reset_hook=effective_reset,
                render_hook=render_hook,
                load_runner=load_runner,
                defer_cw_collection=use_cw_pipeline,
                out_path=pt_file,
            )
            poll_warn = detect_fixture_pollution(res, results)
            if poll_warn and effective_reset is not None:
                # V11.2: Auto-retry once on detected 4xx fixture pollution (e.g. skipped post-warmup reset)
                res_retry = run_standard_load_point(
                    run_tag=run_tag,
                    point_label=label,
                    base_url=base_url,
                    target_rps=rps,
                    scenarios=scenarios,
                    calibration=calibration,
                    region=region,
                    duration_s=duration_s,
                    adaptive=adaptive,
                    adaptive_max_duration_s=adaptive_max_duration_s,
                    convergence_rel_tol=convergence_rel_tol,
                    skip_warmup_slices=skip_warmup_slices,
                    warmup_slice_s=warmup_slice_s,
                    min_healthy_instances=(min_healthy_by_point or {}).get(label),
                    scale_wait_timeout_s=scale_wait_timeout_s,
                    asg_waiter=asg_waiter,
                    warmup_runner=warmup_runner,
                    burst_baseline_rps=burst_baseline_rps,
                    burst_canary_duration_s=burst_canary_duration_s,
                    burst_capacity_probe=burst_capacity_probe,
                    min_samples_per_category=min_samples_per_category,
                    canary_specs=canary_specs,
                    canary_render_hook=canary_render_hook,
                    canary_runner=canary_runner,
                    in_region_canary=in_region_canary,
                    asg_name=asg_name,
                    cw_namespace=cw_namespace,
                    rds_instance_id=rds_instance_id,
                    dynamodb_tables=dynamodb_tables,
                    cpu_collector=cpu_collector,
                    mem_collector=mem_collector,
                    db_cpu_collector=db_cpu_collector,
                    dynamodb_collector=dynamodb_collector,
                    reset_hook=effective_reset,
                    render_hook=render_hook,
                    load_runner=load_runner,
                    defer_cw_collection=use_cw_pipeline,
                    out_path=pt_file,
                )
                res_retry["fixture_pollution_retried"] = True
                res = res_retry
                poll_warn = detect_fixture_pollution(res, results)
            if poll_warn:
                res["fixture_pollution_warning"] = poll_warn
                pt_file.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
            results[label] = res
            executed_labels.append(label)
            _write_checkpoint()
            if cw_pool is not None:
                fut = cw_pool.submit(
                    _collect_point_telemetry,
                    res,
                    raw=res.get("load") or {},
                    region=region,
                    asg_name=asg_name,
                    cw_namespace=cw_namespace,
                    rds_instance_id=rds_instance_id,
                    dynamodb_tables=dynamodb_tables,
                    alb_dimensions=alb_dimensions,
                    cpu_collector=cpu_collector,
                    mem_collector=mem_collector,
                    db_cpu_collector=db_cpu_collector,
                    dynamodb_collector=dynamodb_collector,
                    alb_lcu_collector=alb_lcu_collector,
                    settle_delay_s=eff_settle_s,
                    out_path=pt_file,
                )
                cw_futures.append((label, fut))

        for lbl, fut in cw_futures:
            results[lbl] = fut.result()
    finally:
        if cw_pool is not None:
            cw_pool.shutdown(wait=True)

    summary = {
        "run_tag": run_tag,
        "points_total": len(points),
        "executed_points": executed_labels,
        "reused_points": reused_labels,
        "results": results,
    }
    (out_dir / "sweep_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
