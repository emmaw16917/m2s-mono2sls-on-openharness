"""V2-OPT-2: Low-rate C4-compliant Async Canary Probe for measuring true async completion latency under load.

Runs concurrently alongside the main open-loop load generator at 1-2 rps without interfering with main
arrival-rate control. Every trigger and poll carries ``X-RSI-Canary: 1`` and is accounted separately
under Q2 observability overhead (never polluting workload included cost).
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from rsi_mono2esls.schemas import AsyncCanarySpec

HttpCaller = Callable[[str, str, dict[str, str], Any, float], tuple[int, str]]


def _extract_json_path(obj: Any, path: str) -> Any:
    """Resolve dotted JSON path with optional integer list indices (e.g. 'order.items.0.id')."""
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                idx = int(part)
                cur = cur[idx]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


def _default_http_caller(
    method: str,
    url: str,
    headers: dict[str, str],
    body: Any,
    timeout_s: float,
) -> tuple[int, str]:
    hdrs = dict(headers)
    hdrs["X-RSI-Canary"] = "1"
    data: bytes | None = None
    if body is not None:
        data = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return 0, str(exc)


def _percentile(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if q <= 0.5:
        return float(sorted_vals[n // 2])
    idx = min(n - 1, max(0, math.ceil(q * n) - 1))
    return float(sorted_vals[idx])


def _poll_condition_met(
    spec: AsyncCanarySpec,
    status: int,
    raw_body: str,
    extracted_id: Any,
    baseline_val: float | None,
) -> bool:
    if status != spec.expect_status:
        return False

    need_json = bool(
        spec.expect_json_path
        or spec.expect_json_equals is not None
        or spec.expect_json_contains_id
        or spec.expect_numeric_delta
    )
    if not need_json:
        return True

    try:
        parsed = json.loads(raw_body)
    except Exception:
        return False

    target = _extract_json_path(parsed, spec.expect_json_path) if spec.expect_json_path else parsed

    if spec.expect_json_equals is not None:
        return target == spec.expect_json_equals

    if spec.expect_json_contains_id:
        if extracted_id is None:
            return False
        id_str = str(extracted_id)
        if isinstance(target, list):
            return any(id_str in json.dumps(item, ensure_ascii=False) for item in target)
        return id_str in json.dumps(target, ensure_ascii=False)

    if spec.expect_numeric_delta:
        if target is None or baseline_val is None:
            return False
        try:
            return float(target) > baseline_val
        except (TypeError, ValueError):
            return False

    return target is not None


def _run_single_canary_probe(
    base_url: str,
    spec: AsyncCanarySpec,
    http_caller: HttpCaller,
    sleep_fn: Callable[[float], None],
    clock_fn: Callable[[], float],
) -> dict[str, Any]:
    base = base_url.rstrip("/")
    req_count = 0

    baseline_val: float | None = None
    if spec.expect_numeric_delta and "{id}" not in spec.poll_path_template:
        poll_url0 = base + "/" + spec.poll_path_template.lstrip("/")
        st0, body0 = http_caller(
            spec.poll_method,
            poll_url0,
            {**spec.poll_headers, "X-RSI-Canary": "1"},
            None,
            min(10.0, spec.timeout_s),
        )
        req_count += 1
        if st0 == spec.expect_status:
            try:
                val0 = _extract_json_path(json.loads(body0), spec.expect_json_path) if spec.expect_json_path else json.loads(body0)
                if val0 is not None:
                    baseline_val = float(val0)
            except Exception:
                baseline_val = 0.0
        if baseline_val is None:
            baseline_val = 0.0

    trig_url = base + "/" + spec.trigger_path.lstrip("/")
    t0 = clock_fn()
    trig_status, trig_body = http_caller(
        spec.trigger_method,
        trig_url,
        {**spec.trigger_headers, "X-RSI-Canary": "1"},
        spec.trigger_body,
        min(15.0, spec.timeout_s),
    )
    req_count += 1
    if trig_status < 200 or trig_status >= 300:
        return {
            "completed": False,
            "latency_s": None,
            "requests": req_count,
            "error": f"trigger_status_{trig_status}",
        }

    extracted_id: Any = None
    if spec.extract_id_path:
        try:
            extracted_id = _extract_json_path(json.loads(trig_body), spec.extract_id_path)
        except Exception:
            extracted_id = None
        if extracted_id is None:
            return {
                "completed": False,
                "latency_s": None,
                "requests": req_count,
                "error": f"missing_extract_id:{spec.extract_id_path}",
            }

    poll_path = spec.poll_path_template.replace("{id}", str(extracted_id)) if extracted_id is not None else spec.poll_path_template
    poll_url = base + "/" + poll_path.lstrip("/")
    interval_s = spec.poll_interval_ms / 1000.0
    deadline = t0 + spec.timeout_s

    while True:
        st, body = http_caller(
            spec.poll_method,
            poll_url,
            {**spec.poll_headers, "X-RSI-Canary": "1"},
            None,
            min(10.0, spec.timeout_s),
        )
        req_count += 1
        elapsed = max(0.0, clock_fn() - t0)
        if _poll_condition_met(spec, st, body, extracted_id, baseline_val):
            return {
                "completed": True,
                "latency_s": round(elapsed, 4),
                "requests": req_count,
            }
        if clock_fn() >= deadline:
            return {
                "completed": False,
                "latency_s": None,
                "requests": req_count,
                "error": "timeout",
            }
        remaining = deadline - clock_fn()
        if remaining <= 0:
            return {
                "completed": False,
                "latency_s": None,
                "requests": req_count,
                "error": "timeout",
            }
        sleep_fn(min(interval_s, remaining))


def run_async_canary_probe(
    base_url: str,
    canary_specs: list[AsyncCanarySpec | dict[str, Any]],
    duration_s: float,
    *,
    http_caller: HttpCaller | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    """Run low-rate C4-compliant async canary probes concurrently over ``duration_s``.

    Returns per-category ``async_completion_p50_s / p95_s / p99_s / async_completion_rate`` plus
    ``q2_canary_requests_total`` for Q2 observability cost isolation.
    """
    specs = [
        s if isinstance(s, AsyncCanarySpec) else AsyncCanarySpec.model_validate(s)
        for s in canary_specs
    ]
    if not specs or duration_s <= 0:
        return {"by_category": {}, "by_canary": {}, "q2_canary_requests_total": 0}

    caller = http_caller or _default_http_caller

    def _run_spec_stream(spec: AsyncCanarySpec) -> tuple[AsyncCanarySpec, list[dict[str, Any]]]:
        total_triggers = max(1, int(round(spec.canary_rps * duration_s)))
        interval = 1.0 / spec.canary_rps
        t_start = clock_fn()
        results: list[dict[str, Any]] = []
        max_conc = min(32, max(4, int(math.ceil(spec.canary_rps * min(spec.timeout_s, 10.0)))))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_conc) as pool:
            futs: list[concurrent.futures.Future[dict[str, Any]]] = []
            for idx in range(total_triggers):
                target_t = t_start + idx * interval
                now = clock_fn()
                if target_t > now:
                    sleep_fn(target_t - now)
                futs.append(pool.submit(_run_single_canary_probe, base_url, spec, caller, sleep_fn, clock_fn))
            for fut in futs:
                results.append(fut.result())
        return spec, results

    by_canary: dict[str, dict[str, Any]] = {}
    cat_latencies: dict[str, list[float]] = {}
    cat_triggered: dict[str, int] = {}
    cat_completed: dict[str, int] = {}
    cat_requests: dict[str, int] = {}
    total_q2_reqs = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(specs))) as spec_pool:
        stream_futs = [spec_pool.submit(_run_spec_stream, sp) for sp in specs]
        for fut in stream_futs:
            spec, probes = fut.result()
            lats = sorted(float(p["latency_s"]) for p in probes if p.get("completed") and p.get("latency_s") is not None)
            trig = len(probes)
            comp = len(lats)
            reqs = sum(int(p.get("requests", 0)) for p in probes)
            total_q2_reqs += reqs

            by_canary[spec.canary_id] = {
                "category_id": spec.category_id,
                "triggered_count": trig,
                "completed_count": comp,
                "timeout_count": trig - comp,
                "async_completion_rate": round(comp / trig, 6) if trig else 0.0,
                "async_completion_p50_s": round(_percentile(lats, 0.50), 4) if lats else None,
                "async_completion_p95_s": round(_percentile(lats, 0.95), 4) if lats else None,
                "async_completion_p99_s": round(_percentile(lats, 0.99), 4) if lats else None,
                "canary_http_requests": reqs,
            }

            cid = spec.category_id
            cat_latencies.setdefault(cid, []).extend(lats)
            cat_triggered[cid] = cat_triggered.get(cid, 0) + trig
            cat_completed[cid] = cat_completed.get(cid, 0) + comp
            cat_requests[cid] = cat_requests.get(cid, 0) + reqs

    by_category: dict[str, dict[str, Any]] = {}
    for cid, trig in cat_triggered.items():
        lats = sorted(cat_latencies.get(cid, []))
        comp = cat_completed.get(cid, 0)
        by_category[cid] = {
            "triggered_count": trig,
            "completed_count": comp,
            "timeout_count": trig - comp,
            "async_completion_rate": round(comp / trig, 6) if trig else 0.0,
            "async_completion_p50_s": round(_percentile(lats, 0.50), 4) if lats else None,
            "async_completion_p95_s": round(_percentile(lats, 0.95), 4) if lats else None,
            "async_completion_p99_s": round(_percentile(lats, 0.99), 4) if lats else None,
            "canary_http_requests": cat_requests.get(cid, 0),
        }

    return {
        "by_category": by_category,
        "by_canary": by_canary,
        "q2_canary_requests_total": total_q2_reqs,
    }
