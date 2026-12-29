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

def _parse_cold_header(headers_obj):
    if not headers_obj:
        return None
    val = headers_obj.get("X-RSI-Cold-Start")
    if val is None:
        return None
    cleaned = str(val).strip().lower()
    if cleaned in ("1", "true", "yes", "cold"):
        return True
    if cleaned in ("0", "false", "no", "warm"):
        return False
    return None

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
    is_cold = None
    try:
        with urllib.request.urlopen(req, timeout=float(req_spec.get("timeout_s", 15.0))) as resp:
            status = resp.status
            is_cold = _parse_cold_header(resp.headers)
            resp.read()
            if status >= 500:
                err = True
    except urllib.error.HTTPError as exc:
        status = exc.code
        is_cold = _parse_cold_header(getattr(exc, "headers", None))
        err = status >= 500
    except Exception:
        err = True
    dur_ms = (time.perf_counter() - t0) * 1000.0
    return req_spec["category_id"], dur_ms, err, status, is_cold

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
    for cid, dur, err, _st, is_cold in records:
        by_cat.setdefault(cid, []).append((dur, err, is_cold))

    def _cap_samples(sorted_vals, cap=20000):
        m = len(sorted_vals)
        if m <= cap:
            return [round(v, 1) for v in sorted_vals]
        step = m / float(cap)
        return [round(sorted_vals[min(m - 1, int(i * step))], 1) for i in range(cap)]

    out_cats = {}
    for s in scenarios:
        cid = s["category_id"]
        items = by_cat.get(cid, [])
        if not items:
            out_cats[cid] = {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "error_rate": 0.0, "throughput_rps": 0.0, "count": 0}
            continue
        durs = sorted(x[0] for x in items)
        errs = sum(1 for x in items if x[1])
        warm_durs = sorted(x[0] for x in items if x[2] is False)
        cold_durs = sorted(x[0] for x in items if x[2] is True)
        n = len(durs)
        tagged_n = len(warm_durs) + len(cold_durs)
        # D-OPT-3 & V2-OPT-1: Return per-shard overall, warm, and cold samples for exact global percentile merge
        cat_out = {
            "p50_ms": round(durs[n // 2], 3),
            "p95_ms": round(durs[min(n - 1, max(0, math.ceil(0.95 * n) - 1))], 3),
            "p99_ms": round(durs[min(n - 1, max(0, math.ceil(0.99 * n) - 1))], 3),
            "error_rate": round(errs / n, 6),
            "errors": errs,
            "throughput_rps": round(n / elapsed, 3),
            "count": n,
            "samples_ms": _cap_samples(durs, 20000),
        }
        if tagged_n > 0:
            cat_out["warm_count"] = len(warm_durs)
            cat_out["cold_count"] = len(cold_durs)
            cat_out["tagged_count"] = tagged_n
            cat_out["cold_start_rate"] = round(len(cold_durs) / tagged_n, 6)
            if warm_durs:
                wn = len(warm_durs)
                cat_out["p99_warm_ms"] = round(warm_durs[min(wn - 1, max(0, math.ceil(0.99 * wn) - 1))], 3)
                cat_out["warm_samples_ms"] = _cap_samples(warm_durs, 15000)
            if cold_durs:
                cn = len(cold_durs)
                cat_out["p99_cold_ms"] = round(cold_durs[min(cn - 1, max(0, math.ceil(0.99 * cn) - 1))], 3)
                cat_out["cold_samples_ms"] = _cap_samples(cold_durs, 5000)
        out_cats[cid] = cat_out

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


def _percentile(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if q <= 0.5:
        return float(sorted_vals[n // 2])
    idx = min(n - 1, max(0, math.ceil(q * n) - 1))
    return float(sorted_vals[idx])


def _cap_samples(vals: list[float], max_n: int) -> list[float]:
    if len(vals) <= max_n:
        return vals
    step = len(vals) / float(max_n)
    return [vals[int(i * step)] for i in range(max_n)]


def merge_shard_category_metrics(
    shard_results: list[dict[str, Any]],
    category_ids: list[str],
    elapsed_s: float,
    *,
    min_samples_for_p99: int | None = None,
    preserve_samples: bool = False,
) -> dict[str, dict[str, Any]]:
    """D-OPT-3: Merge per-shard latency samples to compute true global p50/p95/p99 (instead of max(shard p99))."""
    seen: list[str] = []
    for cid in category_ids:
        if cid not in seen:
            seen.append(cid)

    merged_cats: dict[str, dict[str, Any]] = {}
    for cid in seen:
        parts = [
            r["categories"][cid]
            for r in shard_results
            if cid in (r.get("categories") or {}) and int(r["categories"][cid].get("count", 0)) > 0
        ]
        if not parts:
            entry: dict[str, Any] = {
                "p50_ms": 0.0,
                "p95_ms": 0.0,
                "p99_ms": 0.0,
                "error_rate": 0.0,
                "throughput_rps": 0.0,
                "count": 0,
            }
            if min_samples_for_p99 is not None and min_samples_for_p99 > 0:
                entry["insufficient_samples"] = True
            merged_cats[cid] = entry
            continue

        cnt = sum(int(p["count"]) for p in parts)
        errs = sum(
            int(p["errors"]) if "errors" in p else round(float(p.get("error_rate", 0.0)) * int(p["count"]))
            for p in parts
        )

        all_samples: list[float] = []
        has_all_samples = all(isinstance(p.get("samples_ms"), list) and len(p["samples_ms"]) > 0 for p in parts)
        if has_all_samples:
            for p in parts:
                all_samples.extend(float(v) for v in p["samples_ms"])
            all_samples.sort()
            p50 = _percentile(all_samples, 0.50)
            p95 = _percentile(all_samples, 0.95)
            p99 = _percentile(all_samples, 0.99)
            agg_mode = "exact_merged_samples"
        else:
            # Backward-compatible fallback if an older shard payload lacks samples_ms
            p50 = sum(float(p["p50_ms"]) * int(p["count"]) for p in parts) / cnt
            p95 = max(float(p["p95_ms"]) for p in parts)
            p99 = max(float(p["p99_ms"]) for p in parts)
            agg_mode = "fallback_max_shard"

        entry = {
            "p50_ms": round(p50, 3),
            "p95_ms": round(p95, 3),
            "p99_ms": round(p99, 3),
            "error_rate": round(errs / cnt, 6),
            "throughput_rps": round(cnt / max(elapsed_s, 0.001), 3),
            "count": cnt,
            "aggregation": agg_mode,
        }
        # V2-OPT-1: Merge warm vs cold sample distributions across shards when X-RSI-Cold-Start headers are present
        warm_samples: list[float] = []
        cold_samples: list[float] = []
        warm_cnt = 0
        cold_cnt = 0
        tagged_cnt = 0
        for p in parts:
            ws = p.get("warm_samples_ms")
            cs = p.get("cold_samples_ms")
            if isinstance(ws, list):
                warm_samples.extend(float(v) for v in ws)
            if isinstance(cs, list):
                cold_samples.extend(float(v) for v in cs)
            wc = int(p.get("warm_count", len(ws) if isinstance(ws, list) else 0))
            cc = int(p.get("cold_count", len(cs) if isinstance(cs, list) else 0))
            tc = int(p.get("tagged_count", wc + cc))
            warm_cnt += wc
            cold_cnt += cc
            tagged_cnt += tc

        if tagged_cnt > 0:
            entry["warm_count"] = warm_cnt
            entry["cold_count"] = cold_cnt
            entry["tagged_count"] = tagged_cnt
            entry["cold_start_rate"] = round(cold_cnt / tagged_cnt, 6)
            if warm_samples:
                warm_samples.sort()
                entry["p99_warm_ms"] = round(_percentile(warm_samples, 0.99), 3)
            else:
                warm_vals = [float(p["p99_warm_ms"]) for p in parts if p.get("p99_warm_ms") is not None]
                if warm_vals:
                    entry["p99_warm_ms"] = round(max(warm_vals), 3)
            if cold_samples:
                cold_samples.sort()
                entry["p99_cold_ms"] = round(_percentile(cold_samples, 0.99), 3)
            else:
                cold_vals = [float(p["p99_cold_ms"]) for p in parts if p.get("p99_cold_ms") is not None]
                if cold_vals:
                    entry["p99_cold_ms"] = round(max(cold_vals), 3)

        if min_samples_for_p99 is not None:
            entry["insufficient_samples"] = cnt < min_samples_for_p99
        if preserve_samples and all_samples:
            entry["samples_ms"] = _cap_samples(all_samples, 50000)
            if warm_samples:
                entry["warm_samples_ms"] = _cap_samples(warm_samples, 40000)
            if cold_samples:
                entry["cold_samples_ms"] = _cap_samples(cold_samples, 10000)
        merged_cats[cid] = entry

    return merged_cats


def _parse_utc_iso(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def run_in_region_open_loop_load(
    run_tag: str,
    base_url: str,
    target_rps: float,
    duration_s: float,
    scenarios: list[dict[str, Any]],
    region: str = "us-east-1",
    *,
    min_samples_for_p99: int | None = None,
    include_samples: bool = False,
    max_shard_retries: int = 3,
    lambda_client: Any | None = None,
) -> dict[str, Any]:
    """Drive an open-loop constant-arrival-rate load point from inside `us-east-1`.

    Automatically fans out across multiple concurrent probe Lambda invocations when `target_rps > 80`
    so a single Python GIL / thread pool never bottlenecks arrival accuracy.
    Uses D-OPT-3 exact sample merge across shards for global p50/p95/p99.
    V10.5: Enables TCP keepalive + per-shard retries on transient connection/DNS/read-timeout errors
    so a single dropped NAT/proxy socket never discards an entire multi-slice load point.
    """
    import concurrent.futures
    import time as _time
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import ConnectionClosedError, EndpointConnectionError, ReadTimeoutError

    cat_ids = [s["category_id"] for s in scenarios]
    win_start = datetime.now(timezone.utc)
    if target_rps <= 0:
        return {
            "total_sent": 0,
            "elapsed_s": duration_s,
            "achieved_total_rps": 0.0,
            "window_start_utc": win_start.isoformat(),
            "window_end_utc": win_start.isoformat(),
            "categories": merge_shard_category_metrics([], cat_ids, duration_s, min_samples_for_p99=min_samples_for_p99),
        }

    fn_name = ensure_in_region_probe(run_tag, region=region) if lambda_client is None else f"rsi-loadprobe-{run_tag}"
    shards = max(1, min(10, math.ceil(target_rps / 80.0)))
    per_shard_rps = target_rps / shards

    def _make_lam() -> Any:
        if lambda_client is not None:
            return lambda_client
        return boto3.client(
            "lambda",
            region_name=region,
            config=BotoConfig(
                read_timeout=max(330, int(duration_s + 90)),
                connect_timeout=30,
                tcp_keepalive=True,
                retries={"max_attempts": 1},
            ),
        )

    def _invoke_shard(shard_idx: int) -> dict[str, Any]:
        payload = json.dumps({
            "base_url": base_url,
            "target_rps": per_shard_rps,
            "duration_s": duration_s,
            "scenarios": scenarios,
        }).encode("utf-8")
        attempts = max(1, int(max_shard_retries) + 1)
        last_exc: Exception | None = None
        for att in range(1, attempts + 1):
            try:
                resp = _make_lam().invoke(FunctionName=fn_name, Payload=payload)
                return json.loads(resp["Payload"].read().decode("utf-8"))
            except (ConnectionClosedError, EndpointConnectionError, ReadTimeoutError, OSError) as exc:
                last_exc = exc
                if att >= attempts:
                    raise
                _time.sleep(min(20.0, 5.0 * att))
        assert last_exc is not None
        raise last_exc

    win_start = datetime.now(timezone.utc)
    with concurrent.futures.ThreadPoolExecutor(max_workers=shards) as pool:
        shard_results = [f.result() for f in [pool.submit(_invoke_shard, i) for i in range(shards)]]
    win_end = datetime.now(timezone.utc)

    total_sent = sum(int(r.get("total_sent", 0)) for r in shard_results)
    elapsed_s = max(float(r.get("elapsed_s", duration_s)) for r in shard_results)
    merged_cats = merge_shard_category_metrics(
        shard_results,
        cat_ids,
        elapsed_s,
        min_samples_for_p99=min_samples_for_p99,
        preserve_samples=include_samples,
    )

    return {
        "probe_function": fn_name,
        "shards": shards,
        "target_rps": target_rps,
        "achieved_total_rps": round(total_sent / max(elapsed_s, 0.001), 3),
        "total_sent": total_sent,
        "elapsed_s": round(elapsed_s, 3),
        "window_start_utc": win_start.isoformat(),
        "window_end_utc": win_end.isoformat(),
        "categories": merged_cats,
    }


def run_adaptive_steady_load(
    run_tag: str,
    base_url: str,
    target_rps: float,
    scenarios: list[dict[str, Any]],
    *,
    region: str = "us-east-1",
    slice_s: float = 60.0,
    min_samples_per_category: int = 200,
    min_aligned_cw_buckets: int = 2,
    min_duration_s: float = 120.0,
    max_duration_s: float = 300.0,
    convergence_rel_tol: float = 0.05,
    skip_warmup_slices: int = 0,
    window_runner: Any | None = None,
) -> dict[str, Any]:
    """A-OPT-5: Adaptive steady-state load runner with CW 1-min bucket alignment & convergence stopping.

    Stops early once ALL hold:
      1. elapsed >= min_duration_s and aligned CloudWatch buckets >= min_aligned_cw_buckets;
      2. every category reaches >= min_samples_per_category;
      3. p99 across consecutive slices converges within `convergence_rel_tol`.
    Hard-stops at `max_duration_s`, marking still-undersampled categories `insufficient_samples=True`.
    """
    runner = window_runner or (
        lambda rps, dur: run_in_region_open_loop_load(
            run_tag, base_url, rps, dur, scenarios, region=region, include_samples=True
        )
    )
    cat_ids = list(dict.fromkeys(s["category_id"] for s in scenarios))

    slices: list[dict[str, Any]] = []
    measured_slices: list[dict[str, Any]] = []
    prev_p99: dict[str, float] | None = None
    elapsed_total = 0.0
    stop_reason = "max_duration_reached"
    steady_start_utc: str | None = None
    steady_end_utc: str | None = None

    max_slices = max(1, math.ceil(max_duration_s / max(slice_s, 1.0)))
    for idx in range(max_slices):
        res = runner(target_rps, slice_s)
        slices.append(res)
        elapsed_total += float(res.get("elapsed_s", slice_s))

        if idx < skip_warmup_slices:
            continue
        measured_slices.append(res)
        if steady_start_utc is None:
            steady_start_utc = res.get("window_start_utc") or datetime.now(timezone.utc).isoformat()
        steady_end_utc = res.get("window_end_utc") or datetime.now(timezone.utc).isoformat()

        steady_elapsed = sum(float(s.get("elapsed_s", slice_s)) for s in measured_slices)
        agg_cats = merge_shard_category_metrics(
            measured_slices, cat_ids, steady_elapsed, min_samples_for_p99=min_samples_per_category
        )
        cur_p99 = {cid: float(agg_cats[cid]["p99_ms"]) for cid in cat_ids}

        buckets_ok = len(measured_slices) >= min_aligned_cw_buckets and steady_elapsed >= min_duration_s
        samples_ok = all(not agg_cats[cid].get("insufficient_samples", False) for cid in cat_ids)
        converged = False
        if prev_p99 is not None:
            deltas = [
                abs(cur_p99[cid] - prev_p99[cid]) / max(prev_p99[cid], 1.0)
                for cid in cat_ids
                if agg_cats[cid].get("count", 0) > 0
            ]
            converged = bool(deltas) and max(deltas) <= convergence_rel_tol

        prev_p99 = cur_p99
        if buckets_ok and samples_ok and converged:
            stop_reason = "converged_and_sampled"
            break
        if elapsed_total >= max_duration_s:
            stop_reason = "max_duration_reached"
            break

    use_slices = measured_slices or slices
    steady_elapsed = sum(float(s.get("elapsed_s", slice_s)) for s in use_slices)
    total_sent = sum(int(s.get("total_sent", 0)) for s in use_slices)
    merged_cats = merge_shard_category_metrics(
        use_slices, cat_ids, steady_elapsed, min_samples_for_p99=min_samples_per_category
    )
    return {
        "mode": "adaptive_steady",
        "stop_reason": stop_reason,
        "slices_executed": len(slices),
        "measured_cw_buckets": len(use_slices),
        "target_rps": target_rps,
        "achieved_total_rps": round(total_sent / max(steady_elapsed, 0.001), 3),
        "total_sent": total_sent,
        "elapsed_s": round(steady_elapsed, 3),
        "window_start_utc": steady_start_utc,
        "window_end_utc": steady_end_utc,
        "categories": merged_cats,
    }


def run_event_driven_burst_load(
    run_tag: str,
    base_url: str,
    baseline_rps: float,
    peak_rps: float,
    scenarios: list[dict[str, Any]],
    *,
    region: str = "us-east-1",
    slice_s: float = 60.0,
    peak_max_s: float = 480.0,
    cooldown_max_s: float = 600.0,
    convergence_rel_tol: float = 0.05,
    window_runner: Any | None = None,
    capacity_probe: Any | None = None,
) -> dict[str, Any]:
    """A-OPT-5: Event-driven BURST state machine (pre-steady -> peak until scaled+stable -> cooldown until baseline)."""
    runner = window_runner or (
        lambda rps, dur: run_in_region_open_loop_load(
            run_tag, base_url, rps, dur, scenarios, region=region, include_samples=True
        )
    )
    cat_ids = list(dict.fromkeys(s["category_id"] for s in scenarios))

    baseline_cap = int((capacity_probe() or {}).get("running", 1)) if capacity_probe else 1
    pre_res = runner(baseline_rps, slice_s)
    win_start_utc = pre_res.get("window_start_utc") or datetime.now(timezone.utc).isoformat()

    # Peak phase: run until scaling settled & p99 stable across 2 consecutive slices, or peak_max_s
    peak_slices: list[dict[str, Any]] = []
    peak_stop_reason = "peak_max_reached"
    prev_peak_p99: dict[str, float] | None = None
    stable_streak = 0
    for _ in range(max(1, math.ceil(peak_max_s / max(slice_s, 1.0)))):
        res = runner(peak_rps, slice_s)
        peak_slices.append(res)
        cap_state = (capacity_probe() or {}) if capacity_probe else {"desired": baseline_cap, "running": baseline_cap}
        scaled_settled = int(cap_state.get("desired", 1)) == int(cap_state.get("running", 1))
        cur_p99 = {cid: float((res.get("categories") or {}).get(cid, {}).get("p99_ms", 0.0)) for cid in cat_ids}
        if prev_peak_p99 is not None and scaled_settled:
            deltas = [abs(cur_p99[cid] - prev_peak_p99[cid]) / max(prev_peak_p99[cid], 1.0) for cid in cat_ids]
            if deltas and max(deltas) <= convergence_rel_tol:
                stable_streak += 1
            else:
                stable_streak = 0
        prev_peak_p99 = cur_p99
        if stable_streak >= 1 and len(peak_slices) >= 2:
            peak_stop_reason = "scaled_and_stable"
            break

    # Cooldown phase: run until active capacity returns to baseline_cap or cooldown_max_s
    cool_slices: list[dict[str, Any]] = []
    cool_stop_reason = "cooldown_max_reached"
    for _ in range(max(1, math.ceil(cooldown_max_s / max(slice_s, 1.0)))):
        res = runner(baseline_rps, slice_s)
        cool_slices.append(res)
        if capacity_probe:
            cap_state = capacity_probe() or {}
            if int(cap_state.get("running", baseline_cap)) <= baseline_cap:
                cool_stop_reason = "returned_to_baseline_capacity"
                break
        elif len(cool_slices) >= 2:
            cool_stop_reason = "serverless_instant_cooldown"
            break

    all_slices = [pre_res, *peak_slices, *cool_slices]
    win_end_utc = all_slices[-1].get("window_end_utc") or datetime.now(timezone.utc).isoformat()
    total_elapsed = sum(float(s.get("elapsed_s", slice_s)) for s in all_slices)
    total_sent = sum(int(s.get("total_sent", 0)) for s in all_slices)
    merged_cats = merge_shard_category_metrics(all_slices, cat_ids, total_elapsed)

    return {
        "mode": "event_driven_burst",
        "peak_stop_reason": peak_stop_reason,
        "cooldown_stop_reason": cool_stop_reason,
        "peak_slices": len(peak_slices),
        "cooldown_slices": len(cool_slices),
        "baseline_rps": baseline_rps,
        "peak_rps": peak_rps,
        "achieved_total_rps": round(total_sent / max(total_elapsed, 0.001), 3),
        "total_sent": total_sent,
        "elapsed_s": round(total_elapsed, 3),
        "window_start_utc": win_start_utc,
        "window_end_utc": win_end_utc,
        "categories": merged_cats,
    }


def collect_asg_1m_cpu_metrics(
    asg_name: str,
    lookback_minutes: int = 10,
    region: str = "us-east-1",
    *,
    start_utc: str | None = None,
    end_utc: str | None = None,
) -> dict[str, Any]:
    """Fetch 1-minute AWS/EC2 CPUUtilization series for an Auto Scaling Group (C7 / C-OPT-2)."""
    import boto3

    cw = boto3.client("cloudwatch", region_name=region)
    end_t = _parse_utc_iso(end_utc) if end_utc else datetime.now(timezone.utc)
    start_t = _parse_utc_iso(start_utc) if start_utc else (end_t - timedelta(minutes=max(2, lookback_minutes)))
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
        "start_utc": start_t.isoformat(),
        "end_utc": end_t.isoformat(),
        "datapoint_count": len(pts),
        "cpu_avg_1m_pct": [round(float(p["Average"]), 2) for p in pts],
        "cpu_max_1m_pct": [round(float(p["Maximum"]), 2) for p in pts],
    }


def collect_cwagent_memory_metrics(
    asg_name: str,
    cw_namespace: str = "RSI/Baseline",
    lookback_minutes: int = 10,
    region: str = "us-east-1",
    *,
    start_utc: str | None = None,
    end_utc: str | None = None,
) -> dict[str, Any]:
    """V3-OPT-5: Fetch 1-minute CloudWatch Agent memory metrics (`mem_used_percent` / `mem_free`) for an ASG."""
    import boto3

    cw = boto3.client("cloudwatch", region_name=region)
    end_t = _parse_utc_iso(end_utc) if end_utc else datetime.now(timezone.utc)
    start_t = _parse_utc_iso(start_utc) if start_utc else (end_t - timedelta(minutes=max(2, lookback_minutes)))

    def _fetch(metric_name: str) -> list[dict[str, Any]]:
        resp = cw.get_metric_statistics(
            Namespace=cw_namespace,
            MetricName=metric_name,
            Dimensions=[{"Name": "AutoScalingGroupName", "Value": asg_name}],
            StartTime=start_t,
            EndTime=end_t,
            Period=60,
            Statistics=["Average", "Maximum"],
        )
        return sorted(resp.get("Datapoints") or [], key=lambda d: d["Timestamp"])

    used_pts = _fetch("mem_used_percent")
    free_pts = _fetch("mem_free")
    used_pct = [round(float(p["Average"]), 2) for p in used_pts]
    free_ratio = [round(max(0.0, min(1.0, (100.0 - u) / 100.0)), 4) for u in used_pct]
    return {
        "asg_name": asg_name,
        "cw_namespace": cw_namespace,
        "start_utc": start_t.isoformat(),
        "end_utc": end_t.isoformat(),
        "datapoint_count": len(used_pts),
        "mem_used_1m_pct": used_pct,
        "mem_free_ratio_1m": free_ratio,
        "mem_free_bytes_1m": [round(float(p["Average"]), 1) for p in free_pts],
        "min_mem_free_ratio_1m": min(free_ratio) if free_ratio else None,
    }


def collect_lambda_reports_from_cloudwatch(
    function_names: list[str],
    lookback_minutes: int = 10,
    region: str = "us-east-1",
    *,
    start_utc: str | None = None,
    end_utc: str | None = None,
) -> dict[str, Any]:
    """Fetch and parse real CloudWatch Logs `REPORT` lines for Lambda functions with exact UTC window support (C-OPT-2)."""
    import boto3

    logs = boto3.client("logs", region_name=region)
    if start_utc:
        start_ms = int(_parse_utc_iso(start_utc).timestamp() * 1000)
    else:
        start_ms = int((time.time() - lookback_minutes * 60) * 1000)
    end_ms = int(_parse_utc_iso(end_utc).timestamp() * 1000) if end_utc else None

    per_fn: dict[str, Any] = {}
    all_lines: list[str] = []

    for fn in function_names:
        group = f"/aws/lambda/{fn}"
        fn_lines: list[str] = []
        try:
            paginator = logs.get_paginator("filter_log_events")
            kwargs: dict[str, Any] = {
                "logGroupName": group,
                "startTime": start_ms,
                "filterPattern": "REPORT RequestId",
            }
            if end_ms is not None:
                kwargs["endTime"] = end_ms
            for page in paginator.paginate(**kwargs):
                for ev in page.get("events") or []:
                    msg = str(ev.get("message") or "")
                    fn_lines.append(msg)
                    all_lines.append(msg)
        except Exception as exc:
            per_fn[fn] = {"error": str(exc), "invocations": 0}
            continue
        per_fn[fn] = parse_lambda_report_lines(fn_lines).to_dict()

    agg = parse_lambda_report_lines(all_lines).to_dict()
    return {
        "start_utc": start_utc,
        "end_utc": end_utc,
        "aggregate": agg,
        "by_function": per_fn,
    }
