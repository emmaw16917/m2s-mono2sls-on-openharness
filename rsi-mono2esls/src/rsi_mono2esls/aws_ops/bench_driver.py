"""A-OPT-1 / A-OPT-3 / E-OPT-1: Built-in Concurrent Fixture Helper, Standard Point Runner & Batch Sweep Driver.

Replaces repetitive per-run LLM-written `_ops/tools/*.py` scripts with a single deterministic engine
shared across A4 calibration ladders, E_INIT diagnostic sweeps, and E_FULL 8-point sweeps.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from rsi_mono2esls.aws_ops.async_canary import run_async_canary_probe
from rsi_mono2esls.aws_ops.in_region_loadgen import (
    collect_asg_1m_cpu_metrics,
    collect_cwagent_memory_metrics,
    run_adaptive_steady_load,
    run_event_driven_burst_load,
    run_in_region_open_loop_load,
)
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


def build_subprocess_reset_hook(reset_cmd: str, cwd: Path | None = None, timeout_s: float = 300.0) -> Callable[[str], None]:
    """V3-OPT-5: Wrap a shell command (supporting `{label}` placeholder & `RSI_LOAD_POINT` env var) as a point reset hook."""
    def _hook(label: str) -> None:
        cmd = reset_cmd.replace("{label}", label)
        env = dict(os.environ)
        env["RSI_LOAD_POINT"] = label
        subprocess.run(cmd, shell=True, cwd=str(cwd) if cwd else None, env=env, check=True, timeout=timeout_s)

    return _hook


def _padded_utc_window(raw_load: dict[str, Any], pad_s: int = 60) -> tuple[str | None, str | None]:
    ws_s = raw_load.get("window_start_utc")
    we_s = raw_load.get("window_end_utc")
    if not ws_s or not we_s:
        return ws_s, we_s
    try:
        dt_s = datetime.fromisoformat(str(ws_s).replace("Z", "+00:00"))
        dt_e = datetime.fromisoformat(str(we_s).replace("Z", "+00:00"))
        if dt_s.tzinfo is None:
            dt_s = dt_s.replace(tzinfo=timezone.utc)
        if dt_e.tzinfo is None:
            dt_e = dt_e.replace(tzinfo=timezone.utc)
        return (dt_s - timedelta(seconds=pad_s)).isoformat(), (dt_e + timedelta(seconds=pad_s)).isoformat()
    except Exception:
        return str(ws_s), str(we_s)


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
    burst_baseline_rps: float | None = None,
    burst_canary_duration_s: float | None = None,
    min_samples_per_category: int | None = None,
    canary_specs: list[Any] | None = None,
    canary_render_hook: Callable[[str, float, float], list[Any]] | None = None,
    canary_runner: Callable[[str, list[Any], float], dict[str, Any]] | None = None,
    asg_name: str | None = None,
    cw_namespace: str | None = None,
    cpu_collector: Callable[..., dict[str, Any]] | None = None,
    mem_collector: Callable[..., dict[str, Any]] | None = None,
    reset_hook: Callable[[str], None] | None = None,
    render_hook: Callable[[str, float, float], Any] | None = None,
    load_runner: Callable[[str, float, float, list[dict[str, Any]]], dict[str, Any]] | None = None,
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
        else float(duration_s)
    )

    def _exec_main_load() -> dict[str, Any]:
        if load_runner is not None:
            return load_runner(point_label, target_rps, duration_s, active_scenarios)
        if point_label.upper() == "BURST" and adaptive:
            return run_event_driven_burst_load(
                run_tag=run_tag,
                base_url=base_url,
                baseline_rps=burst_baseline_rps or max(1.0, target_rps * 0.5),
                peak_rps=target_rps,
                scenarios=active_scenarios,
                region=region,
            )
        if adaptive:
            return run_adaptive_steady_load(
                run_tag=run_tag,
                base_url=base_url,
                target_rps=target_rps,
                scenarios=active_scenarios,
                region=region,
                min_samples_per_category=min_samples_per_category or 200,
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
        c_runner = canary_runner or (lambda url, specs, dur: run_async_canary_probe(url, specs, dur))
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
    if canary_res is not None:
        result["async_canary"] = canary_res
        result["q2_canary_requests_total"] = int(canary_res.get("q2_canary_requests_total", 0))

    if asg_name:
        win_s, win_e = _padded_utc_window(raw)
        c_fn = cpu_collector or collect_asg_1m_cpu_metrics
        headroom: dict[str, Any] = {
            "asg_cpu": c_fn(asg_name=asg_name, region=region, start_utc=win_s, end_utc=win_e),
        }
        if cw_namespace:
            m_fn = mem_collector or collect_cwagent_memory_metrics
            headroom["cwagent_memory"] = m_fn(
                asg_name=asg_name,
                cw_namespace=cw_namespace,
                region=region,
                start_utc=win_s,
                end_utc=win_e,
            )
        result["host_headroom"] = headroom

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
    burst_canary_duration_s: float | None = None,
    min_samples_per_category: int | None = None,
    canary_specs: list[Any] | None = None,
    canary_render_hook: Callable[[str, float, float], list[Any]] | None = None,
    canary_runner: Callable[[str, list[Any], float], dict[str, Any]] | None = None,
    asg_name: str | None = None,
    cw_namespace: str | None = None,
    cpu_collector: Callable[..., dict[str, Any]] | None = None,
    mem_collector: Callable[..., dict[str, Any]] | None = None,
    reset_cmd: str | None = None,
    reset_cwd: Path | None = None,
    reuse_from_points: dict[str, dict[str, Any]] | None = None,
    reset_hook: Callable[[str], None] | None = None,
    render_hook: Callable[[str, float, float], Any] | None = None,
    load_runner: Callable[[str, float, float, list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A-OPT-3 / E-OPT-1 / V3-OPT-5: Batch-execute a full ladder or 8-point E_FULL sweep in one deterministic call.

    When ``reuse_from_points`` is supplied (e.g., winner had 0 kept D-local rounds so `tuned == init`),
    matching points are reused verbatim without re-running AWS load windows!
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    reusable = reuse_from_points or {}
    effective_reset = reset_hook or (build_subprocess_reset_hook(reset_cmd, cwd=reset_cwd) if reset_cmd else None)

    results: dict[str, Any] = {}
    reused_labels: list[str] = []
    executed_labels: list[str] = []

    for label, rps in points:
        pt_file = out_dir / label / "point.json"
        if label in reusable:
            pt_file.parent.mkdir(parents=True, exist_ok=True)
            cached = dict(reusable[label])
            cached["reused_from_e_init"] = True
            pt_file.write_text(json.dumps(cached, ensure_ascii=False, indent=2), encoding="utf-8")
            results[label] = cached
            reused_labels.append(label)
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
            burst_canary_duration_s=burst_canary_duration_s,
            min_samples_per_category=min_samples_per_category,
            canary_specs=canary_specs,
            canary_render_hook=canary_render_hook,
            canary_runner=canary_runner,
            asg_name=asg_name,
            cw_namespace=cw_namespace,
            cpu_collector=cpu_collector,
            mem_collector=mem_collector,
            reset_hook=effective_reset,
            render_hook=render_hook,
            load_runner=load_runner,
            out_path=pt_file,
        )
        results[label] = res
        executed_labels.append(label)

    summary = {
        "run_tag": run_tag,
        "points_total": len(points),
        "executed_points": executed_labels,
        "reused_points": reused_labels,
        "results": results,
    }
    (out_dir / "sweep_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
