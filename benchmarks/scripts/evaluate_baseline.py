#!/usr/bin/env python
"""Unified Black-Box Evaluator for M-asg / Mono2SLS / Agent-Base / Agent-Perf / Ours.

Evaluates ANY live AWS deployment using the EXACT SAME frozen benchmark artifacts from a
reference rsi-mono2esls run (`tests/functional/`, `storage/workload_profile.json`,
`storage/calibration_report.json`, and `loadtest/prepare_point.py`) — without modifying
a single file inside the reference run directory.

Usage examples:
  # 1) Evaluate Agent-Perf from its baseline_summary.json against frozen ecommerce-live-03 artifacts
  python benchmarks/scripts/evaluate_baseline.py \
      --ref-run rsi-mono2esls/runs/ecommerce-live-03 \
      --summary benchmarks/isolated/agent-perf-ecommerce/workspace/baseline_summary.json \
      --points L1,L4,L6_15x,BURST --duration-s 60

  # 2) Evaluate any custom endpoint (e.g., Mono2SLS or manual stack)
  python benchmarks/scripts/evaluate_baseline.py \
      --ref-run rsi-mono2esls/runs/ecommerce-live-03 \
      --method mono2sls --run-tag mono2sls-ecommerce \
      --base-url https://xxxx.execute-api.us-east-1.amazonaws.com \
      --stack-names my-stack-1 --points L1,L4,L6_15x,BURST --continue-on-func-fail

  # 3) Generate side-by-side paper comparison table across evaluated methods
  python benchmarks/scripts/evaluate_baseline.py \
      --compare benchmarks/results/agent-base-ecommerce benchmarks/results/agent-perf-ecommerce \
      --out-dir benchmarks/results/comparison-ecommerce
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BENCH_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BENCH_ROOT.parent
RSI_SRC = REPO_ROOT / "rsi-mono2esls" / "src"
if str(RSI_SRC) not in sys.path:
    sys.path.insert(0, str(RSI_SRC))

from rsi_mono2esls.aws_ops.async_canary import run_async_canary_probe, scale_canary_specs_for_point  # noqa: E402
from rsi_mono2esls.aws_ops.in_region_loadgen import (  # noqa: E402
    collect_lambda_reports_from_cloudwatch,
    run_adaptive_steady_load,
    run_event_driven_burst_load,
    run_in_region_async_canary_probe,
    run_in_region_open_loop_load,
)
from rsi_mono2esls.config_loader import load_defaults, load_prices  # noqa: E402
from rsi_mono2esls.cost.calculator import compute_hourly_cost_from_usage  # noqa: E402
from rsi_mono2esls.cost.inflection import fit_linear_cost_curve, solve_cost_inflection  # noqa: E402
from rsi_mono2esls.metrics.k6_parser import evaluate_k6_categories  # noqa: E402
from rsi_mono2esls.schemas import CalibrationReport, WorkloadProfile  # noqa: E402


# --------------------------------------------------------------------------- Functional Gate (C3)

def run_functional_gate(
    ref_run: Path,
    base_url: str,
    out_dir: Path,
    *,
    timeout_s: float = 900.0,
    auth_mode: str = "",
    envelope_mode: str = "",
) -> dict[str, Any]:
    """Run the frozen reference run's black-box functional suite against `base_url` without mutating `ref_run`."""
    func_dir = ref_run / "tests" / "functional"
    runner_py = func_dir / "run_functional.py"
    runner_tests_py = func_dir / "run_tests.py"
    runner_all_py = func_dir / "run_all.py"
    runner_cjs = func_dir / "run.cjs"
    t0 = time.time()
    env = {**os.environ, "BASE_URL": base_url.rstrip("/"), "PYTHONUTF8": "1"}
    if auth_mode:
        env["RSI_AUTH_MODE"] = auth_mode
        env["AUTH_MODE"] = auth_mode
    if envelope_mode:
        env["RSI_ENVELOPE_MODE"] = envelope_mode
        env["ENVELOPE_MODE"] = envelope_mode

    def _build_py_cmd(script: Path) -> list[str]:
        out_dir.mkdir(parents=True, exist_ok=True)
        c = [sys.executable, str(script), "--base-url", base_url.rstrip("/")]
        txt = script.read_text(encoding="utf-8", errors="ignore")
        if "--json-out" in txt:
            c.extend(["--json-out", str(out_dir / "functional_report.json")])
        elif "--out" in txt:
            c.extend(["--out", str(out_dir / "functional_report.json")])
        if "--coverage-out" in txt:
            c.extend(["--coverage-out", str(out_dir / "functional_coverage.json")])
        if auth_mode and "--auth-mode" in txt:
            c.extend(["--auth-mode", auth_mode])
        if envelope_mode and "--envelope-mode" in txt:
            c.extend(["--envelope-mode", envelope_mode])
        return c

    if runner_py.is_file():
        cmd = _build_py_cmd(runner_py)
    elif runner_tests_py.is_file():
        cmd = _build_py_cmd(runner_tests_py)
    elif runner_all_py.is_file():
        cmd = _build_py_cmd(runner_all_py)
    elif runner_cjs.is_file():
        cmd = ["node", str(runner_cjs), "--base-url", base_url.rstrip("/")]
    elif func_dir.is_dir():
        cmd = [sys.executable, "-m", "pytest", str(func_dir), "-q"]
    else:
        return {
            "executed": False,
            "passed": False,
            "error": f"No functional test suite found under {func_dir}",
            "passed_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "total_count": 0,
            "duration_s": 0.0,
        }

    proc = subprocess.run(
        cmd,
        cwd=str(ref_run),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    elapsed = round(time.time() - t0, 2)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "functional_stdout.log").write_text(proc.stdout, encoding="utf-8")
    (out_dir / "functional_stderr.log").write_text(proc.stderr, encoding="utf-8")

    # V11.3: Prefer structured JSON report (--json-out) first, then fall back to stdout/stderr regexes
    passed_cnt, failed_cnt, skipped_cnt, total_cnt = 0, 0, 0, 0
    tiers: dict[str, dict[str, int]] = {}
    json_rep_path = out_dir / "functional_report.json"
    if json_rep_path.is_file():
        try:
            jrep = json.loads(json_rep_path.read_text(encoding="utf-8"))
            if isinstance(jrep, dict):
                summ = jrep.get("summary") if isinstance(jrep.get("summary"), dict) else jrep
                if "passed" in summ or "total" in summ:
                    passed_cnt = int(summ.get("passed") or 0)
                    failed_cnt = int(summ.get("failed") or 0)
                    skipped_cnt = int(summ.get("skipped") or 0)
                    total_cnt = int(summ.get("total") or (passed_cnt + failed_cnt + skipped_cnt))
                raw_tiers = summ.get("tiers") or jrep.get("tiers")
                if isinstance(raw_tiers, dict):
                    for tk, tv in raw_tiers.items():
                        if isinstance(tv, dict):
                            tiers[str(tk)] = {
                                "pass": int(tv.get("pass") or tv.get("passed") or 0),
                                "fail": int(tv.get("fail") or tv.get("failed") or 0),
                                "skip": int(tv.get("skip") or tv.get("skipped") or 0),
                            }
                elif isinstance(jrep.get("results"), list) and not tiers:
                    for item in jrep["results"]:
                        if not isinstance(item, dict):
                            continue
                        tname = str(item.get("tier") or "")
                        if tname in ("L-Core", "L-Sec", "L-Strict"):
                            b = tiers.setdefault(tname, {"pass": 0, "fail": 0, "skip": 0})
                            st_v = str(item.get("status") or "").lower()
                            if st_v in ("pass", "passed") or item.get("passed") is True:
                                b["pass"] += 1
                            elif st_v in ("skip", "skipped"):
                                b["skip"] += 1
                            else:
                                b["fail"] += 1
        except Exception:
            pass

    combined = proc.stdout + "\n" + proc.stderr
    if total_cnt == 0:
        m_tests_py = re.search(
            r"(\d+)\s+PASS\s*/\s*(\d+)\s+FAIL\s*/\s*(\d+)\s+SKIP\s+of\s+(\d+)",
            combined,
        )
        m_kv = re.search(r"passed=(\d+)\s+failed=(\d+)(?:\s+skipped=(\d+))?", combined, re.I)
        m_ratio = re.search(r"(\d+)\s*/\s*(\d+)\s*(?:PASS|passed|pass)", combined, re.I)
        m_pf = re.search(r"(\d+)\s+passed(?:,\s*(\d+)\s+failed)?", combined, re.I)
        if m_tests_py:
            passed_cnt = int(m_tests_py.group(1))
            failed_cnt = int(m_tests_py.group(2))
            skipped_cnt = int(m_tests_py.group(3))
            total_cnt = int(m_tests_py.group(4))
        elif m_kv:
            passed_cnt = int(m_kv.group(1))
            failed_cnt = int(m_kv.group(2))
            skipped_cnt = int(m_kv.group(3) or 0)
            total_cnt = passed_cnt + failed_cnt + skipped_cnt
        elif m_ratio:
            passed_cnt, total_cnt = int(m_ratio.group(1)), int(m_ratio.group(2))
            failed_cnt = max(0, total_cnt - passed_cnt)
        elif m_pf:
            passed_cnt = int(m_pf.group(1))
            failed_cnt = int(m_pf.group(2) or 0)
            total_cnt = passed_cnt + failed_cnt

    if not tiers:
        for m_tier in re.finditer(r"^\s*(L-(?:Core|Sec|Strict))\s+pass=(\d+)\s+fail=(\d+)\s+skip=(\d+)", combined, re.M):
            tiers[m_tier.group(1)] = {
                "pass": int(m_tier.group(2)),
                "fail": int(m_tier.group(3)),
                "skip": int(m_tier.group(4)),
            }
    if not tiers:
        mark_map = {"+": "pass", "!": "fail", "x": "fail", "-": "skip", "PASS": "pass", "FAIL": "fail", "SKIP": "skip"}
        for m_case in re.finditer(r"^\[([+!\-x]|PASS|FAIL|SKIP)\]\s+(L-(?:Core|Sec|Strict))\s+", combined, re.M):
            bucket = tiers.setdefault(m_case.group(2), {"pass": 0, "fail": 0, "skip": 0})
            bucket[mark_map[m_case.group(1)]] += 1

    result = {
        "executed": True,
        "command": cmd,
        "returncode": proc.returncode,
        "passed": proc.returncode == 0,
        "passed_count": passed_cnt,
        "failed_count": failed_cnt,
        "skipped_count": skipped_cnt,
        "total_count": total_cnt,
        "pass_rate": round(passed_cnt / total_cnt, 4) if total_cnt > 0 else (1.0 if proc.returncode == 0 else 0.0),
        "tiers": tiers,
        "duration_s": elapsed,
        "stdout_tail": proc.stdout[-2500:],
        "stderr_tail": proc.stderr[-1000:],
    }
    (out_dir / "functional_gate.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


# --------------------------------------------------------------------------- AWS Topology Discovery & Cost Collection

def discover_target_aws_resources(
    *,
    stack_names: list[str],
    tag_key: str = "benchmark:run",
    tag_value: str = "",
    region: str = "us-east-1",
    boto_session: Any = None,
) -> dict[str, Any]:
    """Auto-discover live AWS resources belonging to a baseline via CFN stacks and/or resource tags."""
    import boto3

    sess = boto_session or boto3.Session(region_name=region)
    cf = sess.client("cloudformation", region_name=region)
    lam = sess.client("lambda", region_name=region)
    ddb = sess.client("dynamodb", region_name=region)
    ecs = sess.client("ecs", region_name=region)
    tagging = sess.client("resourcegroupstaggingapi", region_name=region)

    lambda_fns: set[str] = set()
    ddb_tables: set[str] = set()
    sqs_urls: set[str] = set()
    apigw_rest_ids: set[str] = set()
    apigw_http_ids: set[str] = set()
    alb_arns: set[str] = set()
    nlb_arns: set[str] = set()
    nat_ids: set[str] = set()
    vpce_ids: set[str] = set()
    ecs_service_arns: set[str] = set()
    rds_ids: set[str] = set()

    for sname in stack_names:
        if not sname.strip():
            continue
        paginator = cf.get_paginator("list_stack_resources")
        try:
            for page in paginator.paginate(StackName=sname.strip()):
                for r in page.get("StackResourceSummaries") or []:
                    rtype = str(r.get("ResourceType") or "")
                    pid = str(r.get("PhysicalResourceId") or "")
                    if not pid:
                        continue
                    if rtype == "AWS::Lambda::Function":
                        lambda_fns.add(pid)
                    elif rtype == "AWS::DynamoDB::Table":
                        ddb_tables.add(pid)
                    elif rtype == "AWS::SQS::Queue":
                        sqs_urls.add(pid)
                    elif rtype == "AWS::ApiGateway::RestApi":
                        apigw_rest_ids.add(pid)
                    elif rtype == "AWS::ApiGatewayV2::Api":
                        apigw_http_ids.add(pid)
                    elif rtype == "AWS::ElasticLoadBalancingV2::LoadBalancer":
                        if ":loadbalancer/net/" in pid:
                            nlb_arns.add(pid)
                        else:
                            alb_arns.add(pid)
                    elif rtype == "AWS::EC2::NatGateway":
                        nat_ids.add(pid)
                    elif rtype == "AWS::EC2::VPCEndpoint":
                        vpce_ids.add(pid)
                    elif rtype == "AWS::ECS::Service":
                        ecs_service_arns.add(pid)
                    elif rtype in ("AWS::RDS::DBInstance", "AWS::DocDB::DBInstance"):
                        rds_ids.add(pid)
        except Exception:
            pass

    if tag_value:
        try:
            paginator = tagging.get_paginator("get_resources")
            for page in paginator.paginate(TagFilters=[{"Key": tag_key, "Values": [tag_value]}]):
                for item in page.get("ResourceTagMappingList") or []:
                    arn = str(item.get("ResourceARN") or "")
                    if ":function:" in arn:
                        lambda_fns.add(arn.split(":function:", 1)[1].split(":", 1)[0])
                    elif ":table/" in arn:
                        ddb_tables.add(arn.rsplit(":table/", 1)[1])
                    elif ":sqs:" in arn:
                        parts = arn.split(":")
                        if len(parts) >= 6:
                            sqs_urls.add(f"https://sqs.{parts[3]}.amazonaws.com/{parts[4]}/{parts[5]}")
                    elif ":loadbalancer/net/" in arn:
                        nlb_arns.add(arn)
                    elif ":loadbalancer/app/" in arn:
                        alb_arns.add(arn)
                    elif ":natgateway/" in arn:
                        nat_ids.add(arn.rsplit("/", 1)[1])
                    elif ":service/" in arn and ":ecs:" in arn:
                        ecs_service_arns.add(arn)
        except Exception:
            pass

    # Inspect Lambda Provisioned Concurrency & SQS ESMs
    pc_gb_total = 0.0
    sqs_esm_count = 0
    fn_meta: dict[str, dict[str, Any]] = {}
    for fn in sorted(lambda_fns):
        mem_mb = 512
        try:
            cfg = lam.get_function_configuration(FunctionName=fn)
            mem_mb = int(cfg.get("MemorySize") or 512)
            fn_meta[fn] = {"memory_mb": mem_mb, "arch": (cfg.get("Architectures") or ["x86_64"])[0]}
        except Exception:
            fn_meta[fn] = {"memory_mb": mem_mb, "arch": "unknown"}
        try:
            pcs = lam.list_provisioned_concurrency_configs(FunctionName=fn).get("ProvisionedConcurrencyConfigs") or []
            for pc in pcs:
                alloc = int(pc.get("AllocatedProvisionedConcurrentExecutions") or pc.get("RequestedProvisionedConcurrentExecutions") or 0)
                pc_gb_total += alloc * (mem_mb / 1024.0)
        except Exception:
            pass
        try:
            esms = lam.list_event_source_mappings(FunctionName=fn).get("EventSourceMappings") or []
            for esm in esms:
                if ":sqs:" in str(esm.get("EventSourceArn") or "") and str(esm.get("State") or "").lower() in ("enabled", "enabling"):
                    sqs_esm_count += 1
        except Exception:
            pass

    # Inspect DynamoDB GSIs per table
    ddb_gsis: dict[str, list[str]] = {}
    for tbl in sorted(ddb_tables):
        try:
            desc = ddb.describe_table(TableName=tbl).get("Table") or {}
            ddb_gsis[tbl] = [str(g["IndexName"]) for g in (desc.get("GlobalSecondaryIndexes") or []) if g.get("IndexName")]
        except Exception:
            ddb_gsis[tbl] = []

    # Inspect ECS Fargate running vCPU / GB
    fargate_vcpu_total = 0.0
    fargate_gb_total = 0.0
    for sarn in sorted(ecs_service_arns):
        try:
            # arn:aws:ecs:region:acct:service/<cluster>/<service>
            tail = sarn.split(":service/", 1)[1]
            cluster, svc_name = tail.split("/", 1) if "/" in tail else ("default", tail)
            svcs = ecs.describe_services(cluster=cluster, services=[svc_name]).get("services") or []
            for s in svcs:
                if str(s.get("status") or "").upper() != "ACTIVE":
                    continue
                cnt = int(s.get("runningCount") or s.get("desiredCount") or 0)
                td_arn = s.get("taskDefinition")
                if cnt > 0 and td_arn:
                    td = ecs.describe_task_definition(taskDefinition=td_arn).get("taskDefinition") or {}
                    cpu_units = float(td.get("cpu") or 256)
                    mem_mb = float(td.get("memory") or 512)
                    fargate_vcpu_total += cnt * (cpu_units / 1024.0)
                    fargate_gb_total += cnt * (mem_mb / 1024.0)
        except Exception:
            pass

    # Determine dominant API Gateway type
    apigw_kind = "none"
    if apigw_rest_ids and not apigw_http_ids:
        apigw_kind = "rest"
    elif apigw_http_ids and not apigw_rest_ids:
        apigw_kind = "http"
    elif apigw_rest_ids and apigw_http_ids:
        apigw_kind = "mixed_rest_http"

    return {
        "lambda_functions": sorted(lambda_fns),
        "lambda_meta": fn_meta,
        "lambda_pc_gb_total": round(pc_gb_total, 4),
        "sqs_esm_count": sqs_esm_count,
        "dynamodb_tables": sorted(ddb_tables),
        "dynamodb_gsis": ddb_gsis,
        "sqs_queues": sorted(sqs_urls),
        "apigw_rest_ids": sorted(apigw_rest_ids),
        "apigw_http_ids": sorted(apigw_http_ids),
        "apigw_kind": apigw_kind,
        "alb_count": len(alb_arns),
        "alb_arns": sorted(alb_arns),
        "nlb_count": len(nlb_arns),
        "nat_gateway_count": len(nat_ids),
        "vpce_count": len(vpce_ids),
        "fargate_vcpu_total": round(fargate_vcpu_total, 4),
        "fargate_gb_total": round(fargate_gb_total, 4),
        "rds_instances": sorted(rds_ids),
    }


def estimate_topology_fixed_floor_hourly_usd(topology: dict[str, Any]) -> float:
    """Compute steady-state hourly fixed cost floor F_n from discovered live AWS topology."""
    p = load_prices()
    sn = p.get("storage_network") or {}
    mo = p.get("messaging_orchestration") or {}
    f_n = 0.0
    f_n += float(topology.get("lambda_pc_gb_total", 0.0)) * 3600.0 * float(p["lambda_event"]["provisioned_arm64_gb_second"])
    f_n += float(topology.get("alb_count", 0)) * float(p["alb"]["hourly"])
    f_n += float(topology.get("nlb_count", 0)) * float((p.get("nlb") or {}).get("hourly", 0.0225))
    f_n += float(topology.get("nat_gateway_count", 0)) * float(sn.get("nat_gateway_hourly", 0.045))
    f_n += float(topology.get("vpce_count", 0)) * float(sn.get("vpc_interface_endpoint_az_hourly", 0.01))
    f_n += float(topology.get("fargate_vcpu_total", 0.0)) * float(p["fargate"]["arm64_vcpu_per_hour"])
    f_n += float(topology.get("fargate_gb_total", 0.0)) * float(p["fargate"]["arm64_gb_per_hour"])
    f_n += float(topology.get("sqs_esm_count", 0)) * float(mo.get("sqs_esm_idle_hourly", 0.018))
    return round(f_n, 6)


def _sum_cw_metric_prorated(
    cw_client: Any,
    *,
    namespace: str,
    metric_name: str,
    dimensions: list[dict[str, str]],
    win_start: datetime,
    win_end: datetime,
) -> float:
    """Fetch 1-minute CloudWatch Sum datapoints and prorate boundary buckets by overlap fraction (A-OPT-1)."""
    q_start = win_start.replace(second=0, microsecond=0)
    q_end = (win_end + timedelta(minutes=2)).replace(second=0, microsecond=0)
    try:
        resp = cw_client.get_metric_statistics(
            Namespace=namespace,
            MetricName=metric_name,
            Dimensions=dimensions,
            StartTime=q_start,
            EndTime=q_end,
            Period=60,
            Statistics=["Sum"],
        )
    except Exception:
        return 0.0

    total = 0.0
    for dp in resp.get("Datapoints") or []:
        ts = dp.get("Timestamp")
        if ts is None:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        b_end = ts + timedelta(seconds=60)
        ov_s = max(0.0, (min(win_end, b_end) - max(win_start, ts)).total_seconds())
        if ov_s > 0:
            total += float(dp.get("Sum") or 0.0) * (ov_s / 60.0)
    return total


def collect_window_usage_and_cost(
    topology: dict[str, Any],
    *,
    window_start_utc: str,
    window_end_utc: str,
    total_sent: int,
    q2_canary_requests: int,
    active_elapsed_s: float | None = None,
    region: str = "us-east-1",
) -> dict[str, Any]:
    """Collect real CloudWatch REPORT + DynamoDB + SQS + ALB LCU usage for a load window and compute Q2 cost.

    V11.3: Separates wall-clock fixed cost (`win_sec`) from active-load variable cost (`active_elapsed_s`)
    so inter-slice gaps in `adaptive_steady` never artificially dilute Serverless variable/unit cost by ~15%!
    """
    import boto3

    dt_s = datetime.fromisoformat(window_start_utc.replace("Z", "+00:00"))
    dt_e = datetime.fromisoformat(window_end_utc.replace("Z", "+00:00"))
    win_sec = max(1.0, (dt_e - dt_s).total_seconds())
    win_hr = win_sec / 3600.0
    eff_var_sec = (
        float(active_elapsed_s)
        if (active_elapsed_s is not None and 0.0 < float(active_elapsed_s) < win_sec)
        else win_sec
    )

    # Wait briefly for CloudWatch REPORT & 1-min metric ingestion
    time.sleep(20)
    report_end = (dt_e + timedelta(seconds=30)).isoformat()

    lambda_summary: dict[str, Any] = {}
    if topology.get("lambda_functions"):
        lambda_summary = collect_lambda_reports_from_cloudwatch(
            function_names=topology["lambda_functions"],
            region=region,
            start_utc=dt_s.isoformat(),
            end_utc=report_end,
        )

    cw = boto3.client("cloudwatch", region_name=region)
    ddb_rru, ddb_wru = 0.0, 0.0
    for tbl in topology.get("dynamodb_tables") or []:
        ddb_rru += _sum_cw_metric_prorated(
            cw,
            namespace="AWS/DynamoDB",
            metric_name="ConsumedReadCapacityUnits",
            dimensions=[{"Name": "TableName", "Value": tbl}],
            win_start=dt_s,
            win_end=dt_e,
        )
        ddb_wru += _sum_cw_metric_prorated(
            cw,
            namespace="AWS/DynamoDB",
            metric_name="ConsumedWriteCapacityUnits",
            dimensions=[{"Name": "TableName", "Value": tbl}],
            win_start=dt_s,
            win_end=dt_e,
        )
        for gsi in (topology.get("dynamodb_gsis") or {}).get(tbl, []):
            dims = [{"Name": "TableName", "Value": tbl}, {"Name": "GlobalSecondaryIndexName", "Value": gsi}]
            ddb_rru += _sum_cw_metric_prorated(
                cw, namespace="AWS/DynamoDB", metric_name="ConsumedReadCapacityUnits", dimensions=dims, win_start=dt_s, win_end=dt_e
            )
            ddb_wru += _sum_cw_metric_prorated(
                cw, namespace="AWS/DynamoDB", metric_name="ConsumedWriteCapacityUnits", dimensions=dims, win_start=dt_s, win_end=dt_e
            )

    sqs_reqs = 0.0
    for qurl in topology.get("sqs_queues") or []:
        qname = qurl.rstrip("/").rsplit("/", 1)[-1]
        for mname in ("NumberOfMessagesSent", "NumberOfMessagesReceived", "NumberOfMessagesDeleted"):
            sqs_reqs += _sum_cw_metric_prorated(
                cw,
                namespace="AWS/SQS",
                metric_name=mname,
                dimensions=[{"Name": "QueueName", "Value": qname}],
                win_start=dt_s,
                win_end=dt_e,
            )

    # V11.3: Symmetrically collect AWS/ApplicationELB ConsumedLCUs for ALB-backed baselines
    alb_lcu_hours = 0.0
    for arn in topology.get("alb_arns") or []:
        dim_val = str(arn).split(":loadbalancer/", 1)[1] if ":loadbalancer/" in str(arn) else str(arn)
        if not dim_val:
            continue
        q_s = dt_s.replace(second=0, microsecond=0)
        q_e = (dt_e + timedelta(minutes=2)).replace(second=0, microsecond=0)
        try:
            resp = cw.get_metric_statistics(
                Namespace="AWS/ApplicationELB",
                MetricName="ConsumedLCUs",
                Dimensions=[{"Name": "LoadBalancer", "Value": dim_val}],
                StartTime=q_s,
                EndTime=q_e,
                Period=60,
                Statistics=["Average"],
            )
            lcu_min = 0.0
            for dp in resp.get("Datapoints") or []:
                ts = dp.get("Timestamp")
                if ts is None:
                    continue
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                b_end = ts + timedelta(seconds=60)
                ov_s = max(0.0, (min(dt_e, b_end) - max(dt_s, ts)).total_seconds())
                if ov_s > 0:
                    lcu_min += float(dp.get("Average") or 0.0) * (ov_s / 60.0)
            alb_lcu_hours += lcu_min / 60.0
        except Exception:
            pass

    agg = lambda_summary.get("aggregate") or {}
    fixed_usage: dict[str, Any] = {
        "lambda_pc_arm64_gb_seconds": float(topology.get("lambda_pc_gb_total") or 0.0) * win_sec,
        "fargate_arm64_vcpu_seconds": float(topology.get("fargate_vcpu_total") or 0.0) * win_sec,
        "fargate_arm64_gb_seconds": float(topology.get("fargate_gb_total") or 0.0) * win_sec,
        "alb_hours": float(topology.get("alb_count") or 0) * win_hr,
        "nlb_hours": float(topology.get("nlb_count") or 0) * win_hr,
        "nat_gateway_hours": float(topology.get("nat_gateway_count") or 0) * win_hr,
        "vpc_interface_endpoint_az_hours": float(topology.get("vpce_count") or 0) * win_hr,
        "loadgen_hours": 0.0,
    }
    var_usage: dict[str, Any] = {
        "lambda_event_requests": int(agg.get("invocations") or 0),
        "lambda_event_arm64_gb_seconds": float(agg.get("total_billed_gb_seconds") or 0.0),
        "alb_lcu_hours": round(alb_lcu_hours, 6),
        "dynamodb_rru": round(ddb_rru, 3),
        "dynamodb_wru": round(ddb_wru, 3),
        "sqs_requests": round(sqs_reqs, 3),
        "canary_http_requests": int(q2_canary_requests),
    }
    apigw_kind = topology.get("apigw_kind", "http")
    if apigw_kind == "rest":
        var_usage["apigw_rest_requests"] = int(total_sent)
    elif apigw_kind in ("http", "mixed_rest_http"):
        var_usage["apigw_http_requests"] = int(total_sent)

    usage = {**fixed_usage, **var_usage}
    bd_fixed = compute_hourly_cost_from_usage(fixed_usage, window_seconds=win_sec)
    bd_var = compute_hourly_cost_from_usage(var_usage, window_seconds=eff_var_sec)
    merged_comp: dict[str, float] = {}
    for k, v in bd_fixed.component_hourly_usd.items():
        merged_comp[k] = round(merged_comp.get(k, 0.0) + float(v), 6)
    for k, v in bd_var.component_hourly_usd.items():
        merged_comp[k] = round(merged_comp.get(k, 0.0) + float(v), 6)
    included_total = round(bd_fixed.included_total_hourly_usd + bd_var.included_total_hourly_usd, 6)
    excluded_total = round(bd_fixed.excluded_observability_hourly_usd + bd_var.excluded_observability_hourly_usd, 6)
    return {
        "window_seconds": round(win_sec, 3),
        "active_elapsed_seconds": round(eff_var_sec, 3),
        "usage": usage,
        "lambda_reports": lambda_summary,
        "fixed_hourly_usd": round(bd_fixed.included_total_hourly_usd, 6),
        "variable_hourly_usd": round(bd_var.included_total_hourly_usd, 6),
        "included_total_hourly_usd": included_total,
        "excluded_observability_hourly_usd": excluded_total,
        "component_hourly_usd": merged_comp,
        "excluded_details_hourly_usd": {
            k: round(float(v), 6)
            for k, v in {**bd_fixed.excluded_details_hourly_usd, **bd_var.excluded_details_hourly_usd}.items()
        },
    }


# --------------------------------------------------------------------------- Sandboxed Point Prep

def prepare_point_in_sandbox(
    ref_run: Path,
    sandbox_dir: Path,
    *,
    base_url: str,
    label: str,
    target_rps: float,
    duration_s: float,
    pool_size: int | None = None,
    skip_reset: bool = False,
    table_map: dict[str, str] | None = None,
    run_tag: str = "",
    auth_mode: str = "",
    envelope_mode: str = "",
) -> tuple[Path, Path]:
    """Copy `<ref_run>/loadtest` & `workload_profile.json` into `sandbox_dir` and run `prepare_point.py` cleanly.

    V11.3: Never hardcodes `--pool-size 24` (matches M-asg `stage-a4-auto` exact CLI so traffic mix stays
    100% symmetric across baselines!), propagates `RSI_TABLE_MAP_JSON` / `RSI_RUN_TAG` / `RSI_FORCE_RESET=1`,
    and strips `RSI_FRESH_TTL`.
    """
    lt_dst = sandbox_dir / "loadtest"
    st_dst = sandbox_dir / "storage"
    if not lt_dst.is_dir():
        shutil.copytree(ref_run / "loadtest", lt_dst, ignore=shutil.ignore_patterns("__pycache__", "scenarios_*.json", "canary_specs_*.json", "point_manifest_*.json", "rendered"))
    st_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ref_run / "storage" / "workload_profile.json", st_dst / "workload_profile.json")
    if (ref_run / "seed_data").is_dir() and not (sandbox_dir / "seed_data").is_dir():
        shutil.copytree(ref_run / "seed_data", sandbox_dir / "seed_data")

    prep_py = lt_dst / "prepare_point.py"
    if not prep_py.is_file():
        raise FileNotFoundError(
            f"Missing prepare_point.py in {ref_run / 'loadtest'} "
            "(V6-OPT-4: legacy build_scenarios.py runs must be refreshed via A2+A4 or upgraded to prepare_point.py)"
        )

    out_tmp = sandbox_dir / "loadtest" / "rendered" / label
    out_tmp.mkdir(parents=True, exist_ok=True)
    prep_txt = prep_py.read_text(encoding="utf-8", errors="ignore")
    supports_out_dir = "--out-dir" in prep_txt

    cmd = [
        sys.executable,
        str(prep_py),
        "--base-url",
        base_url.rstrip("/"),
        "--label",
        label,
        "--target-rps",
        str(target_rps),
        "--duration",
        str(duration_s),
    ]
    if pool_size is not None and int(pool_size) > 0:
        cmd.extend(["--pool-size", str(int(pool_size))])
    if supports_out_dir:
        cmd.extend(["--out-dir", str(out_tmp)])
    if skip_reset:
        cmd.append("--skip-reset")
    if auth_mode and "--auth-mode" in prep_txt:
        cmd.extend(["--auth-mode", auth_mode])
    if envelope_mode and "--envelope-mode" in prep_txt:
        cmd.extend(["--envelope-mode", envelope_mode])

    env = dict(os.environ)
    env.pop("RSI_FRESH_TTL", None)
    if not skip_reset:
        env["RSI_FORCE_RESET"] = "1"
    if run_tag:
        env["RSI_RUN_TAG"] = str(run_tag)
    if table_map:
        env["RSI_TABLE_MAP_JSON"] = json.dumps(table_map, ensure_ascii=False)
    if auth_mode:
        env["RSI_AUTH_MODE"] = auth_mode
        env["AUTH_MODE"] = auth_mode
    if envelope_mode:
        env["RSI_ENVELOPE_MODE"] = envelope_mode
        env["ENVELOPE_MODE"] = envelope_mode

    proc = subprocess.run(cmd, cwd=str(sandbox_dir), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
    if proc.returncode != 0:
        raise RuntimeError(f"prepare_point.py failed for {label} (rc={proc.returncode}):\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")
    if supports_out_dir and (out_tmp / f"scenarios_{label}.json").is_file():
        return out_tmp / f"scenarios_{label}.json", out_tmp / f"canary_specs_{label}.json"
    return lt_dst / f"scenarios_{label}.json", lt_dst / f"canary_specs_{label}.json"


# --------------------------------------------------------------------------- Report & Multi-Method Comparison

def render_eval_markdown(summary: dict[str, Any]) -> str:
    lines = [
        f"# Unified Black-Box Evaluation Report — `{summary['method']}` (`{summary['run_tag']}`)",
        "",
        f"- **App**: `{summary['app_id']}` | **Method**: `{summary['method']}` | **Region**: `{summary['region']}`",
        f"- **Base URL**: `{summary['base_url']}`",
        f"- **Reference Frozen Benchmark**: `{summary['ref_run']}`",
        f"- **Fixed Hourly Floor ($F_n$)**: `${summary['fixed_hourly_floor_usd']:.6f}/h` | **APIGW**: `{summary['topology'].get('apigw_kind')}` | **Lambdas**: `{len(summary['topology'].get('lambda_functions', []))}` | **Fargate vCPU**: `{summary['topology'].get('fargate_vcpu_total', 0)}`",
        "",
        "## 1. Functional Equivalence Gate (Frozen C3 Suite)",
        "",
    ]
    fg = summary.get("functional_gate") or {}
    if fg.get("executed"):
        lines.append(
            f"- **Status**: `{'PASS' if fg.get('passed') else 'FAIL'}` — "
            f"**{fg.get('passed_count', 0)}/{fg.get('total_count', 0)}** ({fg.get('pass_rate', 0.0):.1%}), "
            f"wall time `{fg.get('duration_s', 0)}s`"
        )
    else:
        lines.append(f"- **Status**: Skipped (`{fg.get('reason', 'skipped')}`)")

    lines.extend([
        "",
        "## 2. Per-Load-Point Performance & Cost Summary",
        "",
        "| Point | Target RPS | Achieved RPS | Error Rate | SLO Pass | Worst SLO Ratio | Bottleneck Category | Included Cost ($/h) | Unit Outcome Cost ($) | Async Comp Rate |",
        "|---|---:|---:|---:|---|---:|---|---:|---:|---:|",
    ])
    for lbl, pt in (summary.get("points") or {}).items():
        slo_str = f"{pt['slo_passed_count']}/{pt['slo_total_count']} ({'PASS' if pt['all_slo_passed'] else 'FAIL'})"
        async_r = f"{pt['min_async_completion_rate']:.2%}" if pt.get("min_async_completion_rate") is not None else "-"
        lines.append(
            f"| {lbl} | {pt['target_rps']:.2f} | {pt['achieved_rps']:.2f} | {pt['overall_error_rate']:.4%} | "
            f"{slo_str} | {pt['worst_slo_ratio']:.3f} | `{pt['bottleneck_category']}` | "
            f"${pt['included_total_hourly_usd']:.4f} | ${pt['unit_outcome_cost_usd']:.6f} | {async_r} |"
        )

    inf = summary.get("inflection") or {}
    if inf:
        lines.extend([
            "",
            "## 3. Cost Inflection vs Monolith (`M-asg`)",
            "",
            f"- **Status**: `{inf.get('status')}` | **$R^*$**: `{inf.get('r_star_rps')} rps` | **$u^*$**: `{inf.get('u_star_pct')}%` | **$h_{{breakeven}}$**: `{inf.get('h_breakeven_hours_per_day')} h/day`",
            f"- **$F_M$**: `${inf.get('f_m_hourly_usd')}/h` vs **$F_n$**: `${inf.get('f_n_hourly_usd')}/h` | **$v_n$**: `${inf.get('v_n_per_req_usd')}/req`",
        ])
    lines.append("")
    return "\n".join(lines)


def build_comparison_report(eval_dirs: list[Path], out_dir: Path) -> dict[str, Any]:
    """Aggregate multiple `eval_summary.json` files into a side-by-side paper comparison table."""
    rows: list[dict[str, Any]] = []
    for d in eval_dirs:
        p = d / "eval_summary.json" if d.is_dir() else d
        if not p.is_file():
            raise FileNotFoundError(f"Missing eval_summary.json: {p}")
        s = json.loads(p.read_text(encoding="utf-8"))
        pts = s.get("points") or {}
        l4 = pts.get("L4") or next(iter(pts.values()), {})
        burst = pts.get("BURST") or {}
        fg = s.get("functional_gate") or {}
        inf = s.get("inflection") or {}
        rows.append(
            {
                "method": s.get("method"),
                "run_tag": s.get("run_tag"),
                "func_pass_rate": fg.get("pass_rate"),
                "func_passed": fg.get("passed"),
                "fixed_floor_hourly_usd": s.get("fixed_hourly_floor_usd"),
                "l4_all_slo_passed": l4.get("all_slo_passed"),
                "l4_slo_passed_ratio": f"{l4.get('slo_passed_count', 0)}/{l4.get('slo_total_count', 0)}",
                "l4_worst_slo_ratio": l4.get("worst_slo_ratio"),
                "l4_error_rate": l4.get("overall_error_rate"),
                "l4_hourly_cost_usd": l4.get("included_total_hourly_usd"),
                "l4_unit_outcome_cost_usd": l4.get("unit_outcome_cost_usd"),
                "burst_all_slo_passed": burst.get("all_slo_passed") if burst else None,
                "burst_worst_slo_ratio": burst.get("worst_slo_ratio") if burst else None,
                "r_star_rps": inf.get("r_star_rps"),
                "h_breakeven_hours_per_day": inf.get("h_breakeven_hours_per_day"),
            }
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    md_lines = [
        "# Side-by-Side Cross-Method Evaluation Comparison",
        "",
        "| Method | Run Tag | Func Pass | $F_n$ ($/h) | L4 SLO Pass | L4 Worst Ratio | L4 Err Rate | L4 Cost ($/h) | L4 $/Outcome | BURST Worst Ratio | $R^*$ (rps) | $h_{be}$ (h/d) |",
        "|---|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        fp = f"{r['func_pass_rate']:.1%}" if r["func_pass_rate"] is not None else "-"
        fn = f"${r['fixed_floor_hourly_usd']:.4f}" if r["fixed_floor_hourly_usd"] is not None else "-"
        l4w = f"{r['l4_worst_slo_ratio']:.3f}" if r["l4_worst_slo_ratio"] is not None else "-"
        l4e = f"{r['l4_error_rate']:.3%}" if r["l4_error_rate"] is not None else "-"
        l4c = f"${r['l4_hourly_cost_usd']:.4f}" if r["l4_hourly_cost_usd"] is not None else "-"
        l4u = f"${r['l4_unit_outcome_cost_usd']:.6f}" if r["l4_unit_outcome_cost_usd"] is not None else "-"
        bw = f"{r['burst_worst_slo_ratio']:.3f}" if r["burst_worst_slo_ratio"] is not None else "-"
        rs = f"{r['r_star_rps']:.2f}" if r["r_star_rps"] is not None else "-"
        hb = f"{r['h_breakeven_hours_per_day']:.2f}" if r["h_breakeven_hours_per_day"] is not None else "-"
        md_lines.append(
            f"| `{r['method']}` | `{r['run_tag']}` | {fp} | {fn} | {r['l4_slo_passed_ratio']} | "
            f"{l4w} | {l4e} | {l4c} | {l4u} | {bw} | {rs} | {hb} |"
        )
    md_lines.append("")
    md = "\n".join(md_lines)
    (out_dir / "comparison_table.md").write_text(md, encoding="utf-8")
    payload = {"generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "rows": rows}
    (out_dir / "comparison_table.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


# --------------------------------------------------------------------------- Main Orchestration

def evaluate_deployment(
    *,
    ref_run: Path,
    method: str,
    run_tag: str,
    base_url: str,
    stack_names: list[str],
    out_dir: Path,
    points_spec: str = "L1,L4,L6_15x,BURST",
    duration_s: float = 60.0,
    region: str = "us-east-1",
    tag_key: str = "benchmark:run",
    skip_functional: bool = False,
    continue_on_func_fail: bool = True,
    skip_reset: bool = False,
    pool_size: int | None = None,
    burst_mode: str = "event_driven",
    adaptive: bool = True,
    local_canary: bool = False,
    auth_mode: str = "",
    envelope_mode: str = "",
    min_samples_per_category: int = 30,
    outcomes_per_req_override: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    ref_run = ref_run.resolve()
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    wl = WorkloadProfile.model_validate_json((ref_run / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
    cal = CalibrationReport.model_validate_json((ref_run / "storage" / "calibration_report.json").read_text(encoding="utf-8"))

    # Resolve target load points from frozen calibration_report.json
    if points_spec.strip().lower() == "all":
        point_labels = [k for k in cal.load_points_rps.keys() if k != "L6_20x"] + ["BURST"]
    else:
        point_labels = [p.strip() for p in points_spec.split(",") if p.strip()]

    point_rates: list[tuple[str, float]] = []
    for lbl in point_labels:
        if lbl.upper() == "BURST":
            rps = float(cal.load_points_rps.get("L6_15x", cal.r_max_rps * 1.5))
        elif lbl in cal.load_points_rps:
            rps = float(cal.load_points_rps[lbl])
        else:
            raise ValueError(f"Load point '{lbl}' not found in calibration_report.json ({list(cal.load_points_rps)})")
        point_rates.append((lbl, rps))

    # Outcome conversion ratio from frozen workload_profile.json (always expressed per TOTAL request mix)
    cat_weights = {c.category_id: float(c.weight) for c in wl.categories}
    outcomes_per_req = 1.0
    outcomes_per_req_note = "default_1.0"
    if outcomes_per_req_override is not None:
        outcomes_per_req = max(float(outcomes_per_req_override), 1e-9)
        outcomes_per_req_note = "cli_override"
    elif wl.business_flows:
        # Prefer the core settled/fulfilled/order flow (or the async checkout flow)
        core = next(
            (f for f in wl.business_flows if "settled" in f.outcome_unit or "fulfilled" in f.outcome_unit),
            next(
                (f for f in wl.business_flows if "order" in f.outcome_unit or f.has_async_completion),
                wl.business_flows[0],
            ),
        )
        raw_ratio = max(float(core.outcomes_per_request_mix or 1.0), 1e-9)
        flow_w = sum(cat_weights.get(cid, 0.0) for cid in (core.request_categories or []))
        if 0.0 < flow_w < 0.99 and raw_ratio > flow_w + 1e-6:
            # Guard against flows where outcomes_per_request_mix was normalized within the flow subset
            # (e.g. bookstore-bench-v2 checkout_completion: 0.39 > flow_w=0.18 -> 0.39 * 0.18 = 0.0702)
            outcomes_per_req = round(raw_ratio * flow_w, 6)
            outcomes_per_req_note = f"flow_normalized:{core.flow_id}({raw_ratio}*{flow_w:.4f})"
        else:
            outcomes_per_req = raw_ratio
            outcomes_per_req_note = f"global_mix:{core.flow_id}({raw_ratio},flow_w={flow_w:.4f})"

    if dry_run:
        plan = {
            "dry_run": True,
            "method": method,
            "app_id": wl.app_id,
            "run_tag": run_tag,
            "region": region,
            "base_url": base_url,
            "ref_run": str(ref_run),
            "stack_names": stack_names,
            "planned_points": [{"label": lbl, "target_rps": rps, "duration_s": duration_s} for lbl, rps in point_rates],
            "outcomes_per_request_mix": outcomes_per_req,
            "outcomes_per_request_source": outcomes_per_req_note,
            "categories_count": len(wl.categories),
            "canaries_count": len(wl.async_canary_specs),
        }
        (out_dir / "eval_dry_run.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return plan

    # 1. Functional Gate
    if skip_functional:
        func_gate: dict[str, Any] = {"executed": False, "passed": None, "reason": "skipped_by_flag"}
    else:
        func_gate = run_functional_gate(ref_run, base_url, out_dir, auth_mode=auth_mode, envelope_mode=envelope_mode)
        if not func_gate["passed"] and not continue_on_func_fail:
            raise RuntimeError(f"Functional gate failed ({func_gate['passed_count']}/{func_gate['total_count']}); aborting load sweep.")

    # 2. Discover AWS topology & fixed floor F_n
    topology = discover_target_aws_resources(
        stack_names=stack_names,
        tag_key=tag_key,
        tag_value=run_tag,
        region=region,
    )
    fixed_floor_hourly = estimate_topology_fixed_floor_hourly_usd(topology)

    # 3. Execute frozen open-loop load points + concurrent async canaries + per-point cost collection
    sandbox_dir = out_dir / "_prep_sandbox"
    points_out: dict[str, Any] = {}
    fit_rates: list[float] = []
    fit_hourly_costs: list[float] = []

    l2_burst_base = float(cal.load_points_rps.get("L2") or round(max(1.0, cal.r_max_rps * 0.40), 3))
    # Build logical -> physical DynamoDB table map from discovered target topology for heterogeneous baselines
    discovered_table_map: dict[str, str] = {}
    for phys_t in topology.get("dynamodb_tables") or []:
        discovered_table_map[phys_t] = phys_t
        low_t = phys_t.lower()
        for suffix in ("books", "cart", "orders", "bestsellers", "users", "warehouse", "delivery", "payment", "payments", "products", "items", "bookmarks", "tags", "checks", "pings", "links", "flights", "bookings", "todos"):
            if suffix in low_t and suffix not in discovered_table_map:
                discovered_table_map[suffix] = phys_t

    for lbl, rps in point_rates:
        pt_dir = out_dir / "points" / lbl
        pt_dir.mkdir(parents=True, exist_ok=True)
        is_burst = lbl.upper() == "BURST"
        is_burst_event = is_burst and burst_mode == "event_driven"
        is_burst_3phase = is_burst and burst_mode == "3phase"
        effective_dur_s = 240.0 if is_burst_event else (150.0 if is_burst_3phase else duration_s)
        scen_path, canary_path = prepare_point_in_sandbox(
            ref_run,
            sandbox_dir,
            base_url=base_url,
            label=lbl,
            target_rps=rps,
            duration_s=effective_dur_s,
            pool_size=pool_size,
            skip_reset=skip_reset,
            table_map=discovered_table_map or None,
            run_tag=f"eval-{run_tag}",
            auth_mode=auth_mode,
            envelope_mode=envelope_mode,
        )
        scenarios = json.loads(scen_path.read_text(encoding="utf-8"))
        raw_canaries = json.loads(canary_path.read_text(encoding="utf-8"))
        if isinstance(raw_canaries, dict) and "async_canary_specs" in raw_canaries:
            raw_canaries = raw_canaries["async_canary_specs"]
        canaries = scale_canary_specs_for_point(
            raw_canaries,
            point_label=lbl,
            target_rps=rps,
            duration_s=effective_dur_s,
        )

        def _run_main_window() -> dict[str, Any]:
            if lbl.upper() == "L0" or rps <= 0.0:
                return run_in_region_open_loop_load(
                    run_tag=f"eval-{run_tag}",
                    base_url=base_url,
                    target_rps=0.0,
                    duration_s=min(duration_s, 45.0),
                    scenarios=scenarios,
                    region=region,
                )
            if is_burst_event:
                b_res = run_event_driven_burst_load(
                    run_tag=f"eval-{run_tag}",
                    base_url=base_url,
                    baseline_rps=l2_burst_base,
                    peak_rps=rps,
                    scenarios=scenarios,
                    region=region,
                )
                b_res["achieved_rps"] = b_res.get("achieved_total_rps", 0.0)
                return b_res
            if is_burst_3phase:
                from rsi_mono2esls.aws_ops.in_region_loadgen import merge_shard_category_metrics

                base_rps = l2_burst_base
                phases = [("pre", base_rps, 45.0), ("peak", rps, 60.0), ("fallback", base_rps, 45.0)]
                phase_res: list[dict[str, Any]] = []
                phase_windows: dict[str, list[str]] = {}
                for pname, prps, pdur in phases:
                    pr = run_in_region_open_loop_load(
                        run_tag=f"eval-{run_tag}",
                        base_url=base_url,
                        target_rps=prps,
                        duration_s=pdur,
                        scenarios=scenarios,
                        region=region,
                        include_samples=True,
                    )
                    phase_res.append(pr)
                    phase_windows[pname] = [str(pr.get("window_start_utc") or ""), str(pr.get("window_end_utc") or "")]
                cat_ids = list(dict.fromkeys(s["category_id"] for s in scenarios))
                total_elapsed = sum(float(p.get("elapsed_s") or 0.0) for p in phase_res)
                total_sent = sum(int(p.get("total_sent") or 0) for p in phase_res)
                merged_cats = merge_shard_category_metrics(phase_res, cat_ids, total_elapsed, preserve_samples=False)
                err_num = sum(float(p.get("error_rate_overall") or 0.0) * int(p.get("total_sent") or 0) for p in phase_res)
                return {
                    "mode": "burst_pre45_peak60_fallback45",
                    "phase_windows": phase_windows,
                    "achieved_rps": round(total_sent / max(total_elapsed, 0.001), 3),
                    "total_sent": total_sent,
                    "elapsed_s": round(total_elapsed, 3),
                    "error_rate_overall": round(err_num / max(total_sent, 1), 6),
                    "window_start_utc": phase_res[0].get("window_start_utc"),
                    "window_end_utc": phase_res[-1].get("window_end_utc"),
                    "categories": merged_cats,
                }
            if adaptive and not is_burst:
                a_res = run_adaptive_steady_load(
                    run_tag=f"eval-{run_tag}",
                    base_url=base_url,
                    target_rps=rps,
                    scenarios=scenarios,
                    region=region,
                    warmup_slice_s=30.0,
                    skip_warmup_slices=1,
                    min_samples_per_category=30 if lbl.upper() == "L1" else 100,
                )
                a_res["achieved_rps"] = a_res.get("achieved_total_rps", 0.0)
                return a_res
            o_res = run_in_region_open_loop_load(
                run_tag=f"eval-{run_tag}",
                base_url=base_url,
                target_rps=rps,
                duration_s=duration_s,
                scenarios=scenarios,
                region=region,
            )
            o_res["achieved_rps"] = o_res.get("achieved_total_rps", 0.0)
            return o_res

        def _run_canary_window() -> dict[str, Any]:
            if not canaries:
                return {"by_category": {}, "by_canary": {}, "q2_canary_requests_total": 0}
            if local_canary:
                return run_async_canary_probe(base_url, canaries, effective_dur_s)
            return run_in_region_async_canary_probe(
                f"eval-{run_tag}", base_url, canaries, effective_dur_s, region=region
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pair_pool:
            f_main = pair_pool.submit(_run_main_window)
            f_can = pair_pool.submit(_run_canary_window)
            raw_load = f_main.result()
            canary_res = f_can.result()

        cats_map = raw_load.setdefault("categories", {})
        for cid, cm in (canary_res.get("by_category") or {}).items():
            target_cat = cats_map.setdefault(
                cid, {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "error_rate": 0.0, "throughput_rps": 0.0, "count": 0}
            )
            for k in ("async_completion_p50_s", "async_completion_p95_s", "async_completion_p99_s", "async_completion_rate"):
                if cm.get(k) is not None:
                    target_cat[k] = cm[k]
            if cm.get("async_completion_p99_s") is not None:
                target_cat["async_p99_s"] = cm["async_completion_p99_s"]

        slos = (
            cal.burst_slos_anchored_l4
            if lbl.upper() == "BURST"
            else cal.steady_slos_by_point.get(lbl, cal.burst_slos_anchored_l4)
        )
        all_ok, eval_rows = evaluate_k6_categories(
            cats_map,
            slos,
            min_samples_per_category=min_samples_per_category if min_samples_per_category > 0 else None,
        )

        cost_info = collect_window_usage_and_cost(
            topology,
            window_start_utc=str(raw_load.get("window_start_utc") or datetime.now(timezone.utc).isoformat()),
            window_end_utc=str(raw_load.get("window_end_utc") or datetime.now(timezone.utc).isoformat()),
            total_sent=int(raw_load.get("total_sent") or 0),
            q2_canary_requests=int(canary_res.get("q2_canary_requests_total") or 0),
            active_elapsed_s=float(raw_load.get("elapsed_s") or 0.0) or None,
            region=region,
        )

        achieved_rps = float(raw_load.get("achieved_rps") or 0.0)
        outcomes_per_hr = max(3600.0 * achieved_rps * outcomes_per_req, 1e-9)
        unit_cost = cost_info["included_total_hourly_usd"] / outcomes_per_hr

        worst_row = max(eval_rows, key=lambda r: float(r.slo_ratio or 0.0)) if eval_rows else None
        async_rates = [r.async_completion_rate for r in eval_rows if r.async_completion_rate is not None]
        pt_record = {
            "label": lbl,
            "target_rps": rps,
            "achieved_rps": round(achieved_rps, 3),
            "total_sent": int(raw_load.get("total_sent") or 0),
            "overall_error_rate": float(raw_load.get("error_rate_overall") or 0.0),
            "all_slo_passed": all_ok,
            "slo_passed_count": sum(1 for r in eval_rows if r.slo_passed),
            "slo_total_count": len(eval_rows),
            "worst_slo_ratio": round(float(worst_row.slo_ratio or 0.0), 4) if worst_row else 0.0,
            "bottleneck_category": worst_row.category_id if worst_row else "",
            "min_async_completion_rate": min(async_rates) if async_rates else None,
            "included_total_hourly_usd": cost_info["included_total_hourly_usd"],
            "unit_outcome_cost_usd": round(unit_cost, 9),
            "cost_detail": cost_info,
            "async_canary": canary_res,
            "category_results": [r.model_dump() for r in eval_rows],
            "raw_load": raw_load,
        }
        (pt_dir / "point_result.json").write_text(json.dumps(pt_record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        points_out[lbl] = pt_record

        if lbl.upper() != "BURST" and achieved_rps > 0:
            fit_rates.append(achieved_rps)
            fit_hourly_costs.append(cost_info["included_total_hourly_usd"])

    # 4. Fit C(R) & solve inflection vs M-asg
    inflection: dict[str, Any] = {}
    if len(fit_rates) >= 2:
        f_fit, v_fit = fit_linear_cost_curve(fit_rates, fit_hourly_costs)
        f_eff = max(fixed_floor_hourly, f_fit)
        inflection = solve_cost_inflection(
            f_m_hourly=cal.monolith_hourly_fixed_cost_usd,
            v_m_per_req=cal.monolith_per_request_var_cost_usd,
            f_n_hourly=f_eff,
            v_n_per_req=v_fit,
            calibration=cal,
            defaults=load_defaults(),
        )
    elif len(fit_rates) == 1:
        r0, c0 = fit_rates[0], fit_hourly_costs[0]
        v_est = max(0.0, (c0 - fixed_floor_hourly) / max(3600.0 * r0, 1.0))
        inflection = solve_cost_inflection(
            f_m_hourly=cal.monolith_hourly_fixed_cost_usd,
            v_m_per_req=cal.monolith_per_request_var_cost_usd,
            f_n_hourly=fixed_floor_hourly,
            v_n_per_req=v_est,
            calibration=cal,
            defaults=load_defaults(),
        )

    summary = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "method": method,
        "app_id": wl.app_id,
        "run_tag": run_tag,
        "region": region,
        "base_url": base_url.rstrip("/"),
        "ref_run": str(ref_run),
        "stack_names": stack_names,
        "topology": topology,
        "fixed_hourly_floor_usd": fixed_floor_hourly,
        "functional_gate": func_gate,
        "points": points_out,
        "inflection": inflection,
    }
    (out_dir / "eval_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out_dir / "eval_report.md").write_text(render_eval_markdown(summary), encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Unified black-box evaluator for baseline & Ours deployments.")
    ap.add_argument("--compare", nargs="+", default=None, help="Directories containing eval_summary.json to compare side-by-side")
    ap.add_argument("--ref-run", default="", help="Frozen reference rsi-mono2esls run directory (e.g. rsi-mono2esls/runs/ecommerce-live-03)")
    ap.add_argument("--summary", default="", help="Path to baseline_summary.json emitted by Agent-Base / Agent-Perf")
    ap.add_argument("--method", default="", help="Method label (agent-base | agent-perf | mono2sls | ours)")
    ap.add_argument("--run-tag", default="", help="Run tag / AWS resource tag value")
    ap.add_argument("--base-url", default="", help="Live deployed base URL")
    ap.add_argument("--stack-names", default="", help="Comma-separated CloudFormation stack names")
    ap.add_argument("--tag-key", default="benchmark:run")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--points", default="L1,L4,L6_15x,BURST", help="Comma-separated load points or 'all'")
    ap.add_argument("--duration-s", type=float, default=60.0)
    ap.add_argument("--out-dir", default="")
    ap.add_argument("--skip-functional", action="store_true")
    ap.add_argument("--continue-on-func-fail", action="store_true", default=True)
    ap.add_argument("--allow-reset", action="store_true", help="(Default since V11.3) Reset state between load points for fairness with M-asg")
    ap.add_argument("--skip-reset", action="store_true", help="V11.3: Explicitly opt out of per-point reset (not recommended for paper evaluation)")
    ap.add_argument("--pool-size", type=int, default=None, help="V11.3: Optional explicit --pool-size override (omitted by default to match M-asg exact traffic mix)")
    ap.add_argument("--burst-mode", choices=("event_driven", "3phase", "single"), default="event_driven", help="BURST waveform: event_driven (aligned with M-asg L2->L6_15x), 3phase (45s/60s/45s), or single")
    ap.add_argument("--no-adaptive", action="store_true", help="Disable adaptive steady load convergence and use fixed --duration-s")
    ap.add_argument("--local-canary", action="store_true", help="Run async canaries from local machine instead of us-east-1 Lambda")
    ap.add_argument("--auth-mode", default="", help="Optional auth adapter mode (e.g. custom_jwt, cognito, api_key)")
    ap.add_argument("--envelope-mode", default="", help="Optional response envelope adapter mode")
    ap.add_argument("--min-samples", type=int, default=30, help="V4-OPT-4: Minimum samples per category before marking inconclusive (0 disables)")
    ap.add_argument("--outcomes-per-req", type=float, default=None, help="Optional override for outcomes per total request mix (e.g. 0.07)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if args.compare:
        out = Path(args.out_dir) if args.out_dir else (BENCH_ROOT / "results" / "comparison")
        res = build_comparison_report([Path(p) for p in args.compare], out)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    meta: dict[str, Any] = {}
    if args.summary:
        meta = json.loads(Path(args.summary).read_text(encoding="utf-8"))

    method = args.method or str(meta.get("method") or "baseline")
    run_tag = args.run_tag or str(meta.get("run_tag") or f"{method}-run")
    base_url = args.base_url or str(meta.get("base_url") or "")
    region = args.region or str(meta.get("region") or "us-east-1")
    stacks = (
        [s.strip() for s in args.stack_names.split(",") if s.strip()]
        if args.stack_names
        else [str(s) for s in (meta.get("stack_names") or []) if str(s).strip()]
    )

    if not args.ref_run:
        ap.error("--ref-run is required (unless --compare is used)")
    if not base_url:
        ap.error("--base-url is required (or provide --summary containing base_url)")

    out_dir = Path(args.out_dir) if args.out_dir else (BENCH_ROOT / "results" / run_tag)
    res = evaluate_deployment(
        ref_run=Path(args.ref_run),
        method=method,
        run_tag=run_tag,
        base_url=base_url,
        stack_names=stacks,
        out_dir=out_dir,
        points_spec=args.points,
        duration_s=args.duration_s,
        region=region,
        tag_key=args.tag_key,
        skip_functional=args.skip_functional,
        continue_on_func_fail=args.continue_on_func_fail,
        skip_reset=bool(args.skip_reset),
        pool_size=args.pool_size,
        burst_mode=args.burst_mode,
        adaptive=not args.no_adaptive,
        local_canary=args.local_canary,
        auth_mode=args.auth_mode,
        envelope_mode=args.envelope_mode,
        min_samples_per_category=args.min_samples,
        outcomes_per_req_override=args.outcomes_per_req,
        dry_run=args.dry_run,
    )
    print(json.dumps({k: v for k, v in res.items() if k != "points"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
