"""V2-OPT-2: Low-rate C4-compliant Async Canary Probe for measuring true async completion latency under load.

Runs concurrently alongside the main open-loop load generator at 1-2 rps without interfering with main
arrival-rate control. Every trigger and poll carries ``X-RSI-Canary: 1`` and is accounted separately
under Q2 observability overhead (never polluting workload included cost).
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from rsi_mono2esls.schemas import AsyncCanarySpec

HttpCaller = Callable[[str, str, dict[str, str], Any, float], tuple[int, str]]
_UNRENDERED_PLACEHOLDER_RE = re.compile(r"\{\{?[A-Za-z_][A-Za-z0-9_]*\}?\}")
_POOL_OVERRIDE_KEYS = frozenset(
    {
        "trigger_method",
        "trigger_path",
        "trigger_headers",
        "trigger_body",
        "poll_method",
        "poll_path_template",
        "poll_headers",
        "expect_status",
        "expect_json_path",
        "expect_json_equals",
        "extracted_id",
    }
)


def _render_template_value(value: Any, vars_map: dict[str, str]) -> Any:
    """Substitute `{key}` and `{{key}}` placeholders recursively in strings, dicts, and lists."""
    if not vars_map:
        return value
    if isinstance(value, str):
        rendered = value
        for k, v in vars_map.items():
            rendered = rendered.replace(f"{{{{{k}}}}}", v).replace(f"{{{k}}}", v)
        return rendered
    if isinstance(value, dict):
        return {k: _render_template_value(v, vars_map) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_template_value(item, vars_map) for item in value]
    return value


def _materialize_probe_params(
    spec: AsyncCanarySpec,
    pool_item: dict[str, Any] | None,
) -> tuple[AsyncCanarySpec, Any]:
    """Apply one per-trigger fixture pool entry (explicit overrides + `{var}` template substitution)."""
    if not pool_item:
        return spec, None

    vars_map: dict[str, str] = {}
    for k, v in pool_item.items():
        if k in _POOL_OVERRIDE_KEYS:
            continue
        if isinstance(v, (str, int, float, bool)):
            vars_map[str(k)] = str(v)

    updates: dict[str, Any] = {}
    for key in (
        "trigger_method",
        "trigger_path",
        "poll_method",
        "poll_path_template",
        "expect_status",
        "expect_json_path",
        "expect_json_equals",
    ):
        if key in pool_item and pool_item[key] is not None:
            updates[key] = pool_item[key]
    if "trigger_headers" in pool_item and isinstance(pool_item["trigger_headers"], dict):
        updates["trigger_headers"] = {**spec.trigger_headers, **pool_item["trigger_headers"]}
    if "poll_headers" in pool_item and isinstance(pool_item["poll_headers"], dict):
        updates["poll_headers"] = {**spec.poll_headers, **pool_item["poll_headers"]}
    if "trigger_body" in pool_item:
        updates["trigger_body"] = pool_item["trigger_body"]

    # Apply template variable substitution on paths, headers, and body
    eff_trigger_path = _render_template_value(updates.get("trigger_path", spec.trigger_path), vars_map)
    eff_poll_path = _render_template_value(updates.get("poll_path_template", spec.poll_path_template), vars_map)
    eff_trig_headers = _render_template_value(updates.get("trigger_headers", spec.trigger_headers), vars_map)
    eff_poll_headers = _render_template_value(updates.get("poll_headers", spec.poll_headers), vars_map)
    eff_trig_body = _render_template_value(updates.get("trigger_body", spec.trigger_body), vars_map)

    updates.update(
        {
            "trigger_path": eff_trigger_path,
            "poll_path_template": eff_poll_path,
            "trigger_headers": eff_trig_headers,
            "poll_headers": eff_poll_headers,
            "trigger_body": eff_trig_body,
        }
    )
    eff_spec = spec.model_copy(update=updates)

    fallback_id: Any = None
    for id_key in ("extracted_id", "id", "order_id"):
        if pool_item.get(id_key) is not None:
            fallback_id = pool_item[id_key]
            break
    if fallback_id is None and len(vars_map) == 1:
        fallback_id = next(iter(vars_map.values()))
    return eff_spec, fallback_id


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


def _coerce_numeric_metric(val: Any) -> float | None:
    """Coerce a JSON value for expect_numeric_delta: numbers directly, lists via len()."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, list):
        return float(len(val))
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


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
        cur_num = _coerce_numeric_metric(target)
        return cur_num is not None and cur_num > baseline_val

    return target is not None


def _run_single_canary_probe(
    base_url: str,
    spec: AsyncCanarySpec,
    http_caller: HttpCaller,
    sleep_fn: Callable[[float], None],
    clock_fn: Callable[[], float],
    pool_item: dict[str, Any] | None = None,
) -> dict[str, Any]:
    eff_spec, pool_id = _materialize_probe_params(spec, pool_item)
    base = base_url.rstrip("/")
    req_count = 0

    if _UNRENDERED_PLACEHOLDER_RE.search(eff_spec.trigger_path):
        return {
            "completed": False,
            "outcome": "trigger_rejected",
            "latency_s": None,
            "requests": 0,
            "error": "unrendered_trigger_placeholder",
        }

    baseline_val: float | None = None
    can_prepoll = "{id}" not in eff_spec.poll_path_template or (pool_id is not None and not eff_spec.extract_id_path)
    if eff_spec.expect_numeric_delta and can_prepoll:
        pre_path = (
            eff_spec.poll_path_template.replace("{id}", str(pool_id))
            if pool_id is not None and "{id}" in eff_spec.poll_path_template
            else eff_spec.poll_path_template
        )
        poll_url0 = base + "/" + pre_path.lstrip("/")
        st0, body0 = http_caller(
            eff_spec.poll_method,
            poll_url0,
            {**eff_spec.poll_headers, "X-RSI-Canary": "1"},
            None,
            min(10.0, eff_spec.timeout_s),
        )
        req_count += 1
        if st0 == eff_spec.expect_status:
            try:
                val0 = (
                    _extract_json_path(json.loads(body0), eff_spec.expect_json_path)
                    if eff_spec.expect_json_path
                    else json.loads(body0)
                )
                baseline_val = _coerce_numeric_metric(val0)
            except Exception:
                baseline_val = 0.0
        if baseline_val is None:
            baseline_val = 0.0

    trig_url = base + "/" + eff_spec.trigger_path.lstrip("/")
    t0 = clock_fn()
    trig_status, trig_body = http_caller(
        eff_spec.trigger_method,
        trig_url,
        {**eff_spec.trigger_headers, "X-RSI-Canary": "1"},
        eff_spec.trigger_body,
        min(15.0, eff_spec.timeout_s),
    )
    req_count += 1
    if trig_status < 200 or trig_status >= 300:
        return {
            "completed": False,
            "outcome": "trigger_rejected",
            "latency_s": None,
            "requests": req_count,
            "error": f"trigger_status_{trig_status}",
        }

    extracted_id: Any = pool_id
    if eff_spec.extract_id_path:
        try:
            extracted_id = _extract_json_path(json.loads(trig_body), eff_spec.extract_id_path)
        except Exception:
            extracted_id = None
        if extracted_id is None:
            return {
                "completed": False,
                "outcome": "trigger_rejected",
                "latency_s": None,
                "requests": req_count,
                "error": f"missing_extract_id:{eff_spec.extract_id_path}",
            }

    poll_path = (
        eff_spec.poll_path_template.replace("{id}", str(extracted_id))
        if extracted_id is not None
        else eff_spec.poll_path_template
    )
    if _UNRENDERED_PLACEHOLDER_RE.search(poll_path):
        return {
            "completed": False,
            "outcome": "trigger_rejected",
            "latency_s": None,
            "requests": req_count,
            "error": "unrendered_poll_placeholder",
        }
    poll_url = base + "/" + poll_path.lstrip("/")
    interval_s = eff_spec.poll_interval_ms / 1000.0
    deadline = t0 + eff_spec.timeout_s

    while True:
        st, body = http_caller(
            eff_spec.poll_method,
            poll_url,
            {**eff_spec.poll_headers, "X-RSI-Canary": "1"},
            None,
            min(10.0, eff_spec.timeout_s),
        )
        req_count += 1
        elapsed = max(0.0, clock_fn() - t0)
        if _poll_condition_met(eff_spec, st, body, extracted_id, baseline_val):
            return {
                "completed": True,
                "outcome": "completed",
                "latency_s": round(elapsed, 4),
                "requests": req_count,
            }
        if clock_fn() >= deadline:
            return {
                "completed": False,
                "outcome": "timeout",
                "latency_s": None,
                "requests": req_count,
                "error": "timeout",
            }
        remaining = deadline - clock_fn()
        if remaining <= 0:
            return {
                "completed": False,
                "outcome": "timeout",
                "latency_s": None,
                "requests": req_count,
                "error": "timeout",
            }
        sleep_fn(min(interval_s, remaining))


def scale_canary_specs_for_point(
    canary_specs: list[AsyncCanarySpec | dict[str, Any]],
    *,
    point_label: str = "",
    target_rps: float | None = None,
    duration_s: float = 120.0,
    max_total_rps: float = 2.0,
    max_load_share: float = 0.05,
    min_triggers: int = 10,
    max_triggers: int = 40,
    l0_triggers: int = 3,
) -> list[dict[str, Any]]:
    """V11: Enforce per-point Canary rate budget so Canary traffic never overwhelms L0 idle or low-R_max apps.

    - L0 (or target_rps <= 0): lightweight smoke only (<= l0_triggers per canary, <= 0.15 rps each).
    - L1..L6_15x / BURST: caps sum(canary_rps) <= min(max_total_rps, max_load_share * max(target_rps, 10.0))
      and bounds per-canary trigger count to [min_triggers, max_triggers] (respecting explicit smaller max_triggers or trigger_pool).
    """
    if not canary_specs:
        return []
    norm: list[dict[str, Any]] = [
        s.model_dump() if isinstance(s, AsyncCanarySpec) else dict(s)
        for s in canary_specs
    ]
    is_l0 = point_label.strip().upper() == "L0" or (target_rps is not None and float(target_rps) <= 0.0)
    if is_l0:
        out_l0: list[dict[str, Any]] = []
        for sp in norm:
            item = dict(sp)
            cur_max = item.get("max_triggers")
            eff_max = min(int(cur_max), int(l0_triggers)) if cur_max is not None else int(l0_triggers)
            pool = item.get("trigger_pool")
            if isinstance(pool, list) and pool:
                eff_max = min(eff_max, len(pool))
            item["max_triggers"] = max(1, eff_max)
            item["canary_rps"] = round(min(float(item.get("canary_rps", 0.5) or 0.5), max(0.08, eff_max / max(duration_s, 15.0))), 4)
            out_l0.append(item)
        return out_l0

    raw_rates = [max(0.05, float(sp.get("canary_rps", 1.0) or 1.0)) for sp in norm]
    sum_raw = sum(raw_rates)
    eff_target = float(target_rps) if (target_rps is not None and float(target_rps) > 0.0) else 40.0
    budget_rps = min(float(max_total_rps), float(max_load_share) * max(eff_target, 10.0))
    scale = min(1.0, budget_rps / sum_raw) if sum_raw > 0 else 1.0

    out_steady: list[dict[str, Any]] = []
    for sp, r_orig in zip(norm, raw_rates):
        item = dict(sp)
        r_new = max(0.05, round(r_orig * scale, 4))
        planned = max(1, int(round(r_new * max(duration_s, 1.0))))
        bounded = max(min(int(min_triggers), planned), min(int(max_triggers), planned))
        cur_max = item.get("max_triggers")
        if cur_max is not None:
            bounded = min(int(cur_max), bounded)
        pool = item.get("trigger_pool")
        if isinstance(pool, list) and pool:
            bounded = min(bounded, len(pool))
        item["canary_rps"] = r_new
        item["max_triggers"] = max(1, bounded)
        out_steady.append(item)
    return out_steady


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

    def _run_spec_stream(spec: AsyncCanarySpec) -> tuple[AsyncCanarySpec, int, list[dict[str, Any]]]:
        planned_triggers = max(1, int(round(spec.canary_rps * duration_s)))
        total_triggers = min(planned_triggers, len(spec.trigger_pool)) if spec.trigger_pool else planned_triggers
        if spec.max_triggers is not None:
            total_triggers = min(total_triggers, int(spec.max_triggers))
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
                pool_item = spec.trigger_pool[idx] if spec.trigger_pool else None
                futs.append(
                    pool.submit(_run_single_canary_probe, base_url, spec, caller, sleep_fn, clock_fn, pool_item)
                )
            for fut in futs:
                results.append(fut.result())
        return spec, planned_triggers, results

    by_canary: dict[str, dict[str, Any]] = {}
    cat_latencies: dict[str, list[float]] = {}
    cat_triggered: dict[str, int] = {}
    cat_accepted: dict[str, int] = {}
    cat_rejected: dict[str, int] = {}
    cat_timeouts: dict[str, int] = {}
    cat_completed: dict[str, int] = {}
    cat_requests: dict[str, int] = {}
    cat_errors: dict[str, dict[str, int]] = {}
    total_q2_reqs = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(specs))) as spec_pool:
        stream_futs = [spec_pool.submit(_run_spec_stream, sp) for sp in specs]
        for fut in stream_futs:
            spec, planned_triggers, probes = fut.result()
            lats = sorted(float(p["latency_s"]) for p in probes if p.get("completed") and p.get("latency_s") is not None)
            trig = len(probes)
            comp = len(lats)
            rejected = sum(1 for p in probes if p.get("outcome") == "trigger_rejected")
            timeouts = sum(1 for p in probes if p.get("outcome") == "timeout")
            accepted = trig - rejected
            reqs = sum(int(p.get("requests", 0)) for p in probes)
            total_q2_reqs += reqs

            err_counts: dict[str, int] = {}
            for p in probes:
                if not p.get("completed"):
                    ek = str(p.get("error") or "unknown")
                    err_counts[ek] = err_counts.get(ek, 0) + 1

            canary_entry: dict[str, Any] = {
                "category_id": spec.category_id,
                "planned_triggers": planned_triggers,
                "triggered_count": trig,
                "trigger_accepted_count": accepted,
                "trigger_rejected_count": rejected,
                "completed_count": comp,
                "timeout_count": timeouts,
                "async_completion_rate": round(comp / trig, 6) if trig else 0.0,
                "accepted_completion_rate": round(comp / accepted, 6) if accepted else 0.0,
                "async_completion_p50_s": round(_percentile(lats, 0.50), 4) if lats else None,
                "async_completion_p95_s": round(_percentile(lats, 0.95), 4) if lats else None,
                "async_completion_p99_s": round(_percentile(lats, 0.99), 4) if lats else None,
                "canary_http_requests": reqs,
                "pool_capped": bool(spec.trigger_pool and len(spec.trigger_pool) < planned_triggers),
            }
            if err_counts:
                canary_entry["error_breakdown"] = err_counts
            if rejected > 0:
                canary_entry["instrument_warning"] = (
                    f"{rejected}/{trig} triggers rejected before async poll ({err_counts}); "
                    "not counted as async_timeout — supply per-trigger trigger_pool for stateful one-shot edges."
                )
            by_canary[spec.canary_id] = canary_entry

            cid = spec.category_id
            cat_latencies.setdefault(cid, []).extend(lats)
            cat_triggered[cid] = cat_triggered.get(cid, 0) + trig
            cat_accepted[cid] = cat_accepted.get(cid, 0) + accepted
            cat_rejected[cid] = cat_rejected.get(cid, 0) + rejected
            cat_timeouts[cid] = cat_timeouts.get(cid, 0) + timeouts
            cat_completed[cid] = cat_completed.get(cid, 0) + comp
            cat_requests[cid] = cat_requests.get(cid, 0) + reqs
            if err_counts:
                ce = cat_errors.setdefault(cid, {})
                for ek, cnt in err_counts.items():
                    ce[ek] = ce.get(ek, 0) + cnt

    by_category: dict[str, dict[str, Any]] = {}
    for cid, trig in cat_triggered.items():
        lats = sorted(cat_latencies.get(cid, []))
        comp = cat_completed.get(cid, 0)
        accepted = cat_accepted.get(cid, 0)
        rejected = cat_rejected.get(cid, 0)
        timeouts = cat_timeouts.get(cid, 0)
        cat_entry: dict[str, Any] = {
            "triggered_count": trig,
            "trigger_accepted_count": accepted,
            "trigger_rejected_count": rejected,
            "completed_count": comp,
            "timeout_count": timeouts,
            "async_completion_rate": round(comp / trig, 6) if trig else 0.0,
            "accepted_completion_rate": round(comp / accepted, 6) if accepted else 0.0,
            "async_completion_p50_s": round(_percentile(lats, 0.50), 4) if lats else None,
            "async_completion_p95_s": round(_percentile(lats, 0.95), 4) if lats else None,
            "async_completion_p99_s": round(_percentile(lats, 0.99), 4) if lats else None,
            "canary_http_requests": cat_requests.get(cid, 0),
        }
        if cid in cat_errors:
            cat_entry["error_breakdown"] = cat_errors[cid]
        if rejected > 0:
            cat_entry["instrument_warning"] = (
                f"{rejected}/{trig} triggers rejected at trigger HTTP step (accepted_completion_rate="
                f"{cat_entry['accepted_completion_rate']}); check fixture pool or auth tokens."
            )
        by_category[cid] = cat_entry

    # V8-OPT-1: Detect shared bounded-view polling eviction risk (e.g. two canaries competing for Top-20 slots)
    bounded_view_warnings: list[str] = []
    rps_by_poll_target: dict[str, list[AsyncCanarySpec]] = {}
    for sp in specs:
        if "{id}" not in sp.poll_path_template and "{order_id}" not in sp.poll_path_template:
            rps_by_poll_target.setdefault(sp.poll_path_template, []).append(sp)
    for target, group in rps_by_poll_target.items():
        combined_rps = sum(sp.canary_rps for sp in group)
        cap_vals = [sp.bounded_view_capacity for sp in group if sp.bounded_view_capacity is not None]
        if len(group) >= 2 and combined_rps > 0.5:
            bounded_view_warnings.append(
                f"[V8-OPT-1] {len(group)} 条 Canary 共享同一非点查轮询视图 '{target}'，合计速率 {combined_rps:.2f} rps > 0.5 rps，"
                "存在互挤出 Top-K / 有界列表导致假超时的风险；请降至 <= 0.5 rps 或改用按 ID 点查。"
            )
        if cap_vals:
            min_cap = min(cap_vals)
            # Conservative eviction check: combined_rps * observed_or_10s >= 0.5 * capacity
            est_lat = max(
                (
                    (by_canary.get(sp.canary_id, {}).get("async_completion_p99_s") or 10.0)
                    for sp in group
                ),
                default=10.0,
            )
            if combined_rps * est_lat >= 0.5 * min_cap:
                bounded_view_warnings.append(
                    f"[V8-OPT-1] 视图 '{target}' 容量={min_cap}，combined_rps ({combined_rps:.2f}) × p99 ({est_lat:.2f}s) "
                    f"= {combined_rps * est_lat:.1f} >= 0.5×容量，可能触发探针互相挤出。"
                )

    out: dict[str, Any] = {
        "by_category": by_category,
        "by_canary": by_canary,
        "q2_canary_requests_total": total_q2_reqs,
    }
    if bounded_view_warnings:
        out["bounded_view_warnings"] = bounded_view_warnings
    return out
