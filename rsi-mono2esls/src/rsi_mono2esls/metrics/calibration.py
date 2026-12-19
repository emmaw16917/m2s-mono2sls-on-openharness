"""A4 Capacity Calibration, U(R) fitting, R_max solver, and Relative SLO derivation."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from rsi_mono2esls.config_loader import load_defaults
from rsi_mono2esls.schemas import CalibrationReport, CategorySloEntry, WorkloadProfile


@dataclass(frozen=True)
class StepObservation:
    """One open-loop calibration step (>= 10 min steady window at 1-min granularity)."""

    target_rps: float
    achieved_rps: float
    cpu_1m_pct: list[float]
    mem_free_ratio_1m: list[float]          # free_mem / total_mem per 1-min bucket
    disk_io_1m_pct: list[float] | None = None
    net_io_1m_pct: list[float] | None = None
    db_cpu_1m_pct: list[float] | None = None
    error_rate: float = 0.0
    category_p99_ms: dict[str, float] | None = None
    category_async_p99_s: dict[str, float] | None = None


def trim_steady_series(series: list[float], warmup_min: int = 2, cooldown_min: int = 1) -> list[float]:
    """Remove warm-up and cool-down 1-min buckets when series is long enough (Q3.1 / C7)."""
    if len(series) <= warmup_min + cooldown_min + 2:
        return list(series)
    end = len(series) - cooldown_min if cooldown_min > 0 else len(series)
    return list(series[warmup_min:end])


def summarize_1m_utilization(series: list[float], warmup_min: int = 2, cooldown_min: int = 1) -> dict[str, float]:
    """Return mean, p95, and max over the steady-state 1-min window (Q3.1)."""
    trimmed = trim_steady_series(series, warmup_min, cooldown_min)
    if not trimmed:
        raise ValueError("Empty 1-min utilization series")
    ordered = sorted(trimmed)
    idx_95 = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return {
        "mean": sum(trimmed) / len(trimmed),
        "p95": ordered[idx_95],
        "max": ordered[-1],
    }


def check_target_utilization_tolerance(
    series_1m: list[float],
    target_pct: float,
    mean_tol_pp: float = 5.0,
    peak_tol_pp: float = 15.0,
    warmup_min: int = 2,
    cooldown_min: int = 1,
) -> dict[str, Any]:
    """Verify Q3.1 steady-state discipline: mean within +-5 pp and 1-min peak <= target + 15 pp."""
    stats = summarize_1m_utilization(series_1m, warmup_min, cooldown_min)
    mean_ok = abs(stats["mean"] - target_pct) <= mean_tol_pp
    peak_ok = stats["max"] <= target_pct + peak_tol_pp
    return {
        "ok": mean_ok and peak_ok,
        "mean_ok": mean_ok,
        "peak_ok": peak_ok,
        **stats,
    }


def _ols_linear(xs: list[float], ys: list[float]) -> tuple[float, float, float]:
    """Fit y = slope * x + intercept; return (slope, intercept, r_squared)."""
    n = len(xs)
    if n < 2:
        raise ValueError("Need at least 2 points for linear regression")
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-12:
        raise ValueError("Degenerate x values in linear regression")
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 1.0
    return slope, intercept, max(0.0, min(1.0, r2))


def derive_category_slos(
    workload: WorkloadProfile,
    ref_p99_by_cat: dict[str, float],
    ref_async_by_cat: dict[str, float] | None = None,
    defaults: dict[str, Any] | None = None,
) -> list[CategorySloEntry]:
    """Compute per-category relative SLOs: p99_new <= max(k * p99_ref, p99_ref + delta)."""
    cfg = (defaults or load_defaults())["slo"]
    err_max = float(cfg["error_rate_max"])
    crit_k = float(cfg["critical"]["k"])
    crit_d = float(cfg["critical"]["delta_ms"])
    bg_k = float(cfg["background"]["k"])
    bg_d = float(cfg["background"]["delta_ms"])
    k_async = float(cfg["async_equivalence"]["k_async"])
    d_async = float(cfg["async_equivalence"]["delta_async_s"])

    entries: list[CategorySloEntry] = []
    for cat in workload.categories:
        ref_ms = float(ref_p99_by_cat.get(cat.category_id, 50.0))
        k, delta = (crit_k, crit_d) if cat.critical_path else (bg_k, bg_d)
        allowed_ms = max(k * ref_ms, ref_ms + delta)

        ref_a = (ref_async_by_cat or {}).get(cat.category_id)
        allowed_a = max(k_async * ref_a, d_async) if (cat.is_async and ref_a is not None) else None
        entries.append(
            CategorySloEntry(
                category_id=cat.category_id,
                critical_path=cat.critical_path,
                ref_p99_ms=round(ref_ms, 3),
                max_allowed_p99_ms=round(allowed_ms, 3),
                max_error_rate=err_max,
                is_async=cat.is_async,
                ref_async_s=round(ref_a, 3) if ref_a is not None else None,
                max_allowed_async_s=round(allowed_a, 3) if allowed_a is not None else None,
            )
        )
    return entries


def fit_calibration(
    steps: list[StepObservation],
    workload: WorkloadProfile,
    monolith_hourly_fixed_cost_usd: float,
    masg_p99_by_point: dict[str, dict[str, float]] | None = None,
    masg_async_by_point: dict[str, dict[str, float]] | None = None,
    defaults: dict[str, Any] | None = None,
) -> CalibrationReport:
    """Fit U(R), determine R_max, invert load points L0-L6, and generate steady + burst SLOs."""
    cfg = defaults or load_defaults()
    cal_cfg = cfg["calibration"]
    min_mem_headroom = float(cfg["sizing"]["min_memory_headroom"])
    warmup = int(cal_cfg["warmup_trim_min"])
    cooldown = int(cal_cfg["cooldown_trim_min"])

    ordered_steps = sorted(steps, key=lambda s: s.target_rps)
    if len(ordered_steps) < 2:
        raise ValueError("Calibration requires at least 2 load steps")

    # 1. Check Q1.3 memory headroom constraint across all steps
    min_headroom = min(min(trim_steady_series(s.mem_free_ratio_1m, warmup, cooldown)) for s in ordered_steps)
    memory_ok = min_headroom >= min_mem_headroom

    # 2. Identify bottleneck resource (CPU default; switch if disk/net saturates >= 85% before CPU; truncate if DB >= 85% first)
    bottleneck: str = "cpu"
    db_early = False
    for s in ordered_steps:
        cpu_m = summarize_1m_utilization(s.cpu_1m_pct, warmup, cooldown)["mean"]
        disk_m = summarize_1m_utilization(s.disk_io_1m_pct, warmup, cooldown)["mean"] if s.disk_io_1m_pct else 0.0
        net_m = summarize_1m_utilization(s.net_io_1m_pct, warmup, cooldown)["mean"] if s.net_io_1m_pct else 0.0
        db_m = summarize_1m_utilization(s.db_cpu_1m_pct, warmup, cooldown)["mean"] if s.db_cpu_1m_pct else 0.0
        if db_m >= 85.0 and cpu_m < 75.0:
            db_early = True
            bottleneck = "database_truncated"
            break
        if disk_m >= 85.0 and disk_m > cpu_m + 10.0:
            bottleneck = "disk_io"
            break
        if net_m >= 85.0 and net_m > cpu_m + 10.0:
            bottleneck = "network_io"
            break

    def _util_of(step: StepObservation) -> float:
        if bottleneck == "disk_io" and step.disk_io_1m_pct:
            return summarize_1m_utilization(step.disk_io_1m_pct, warmup, cooldown)["mean"]
        if bottleneck == "network_io" and step.net_io_1m_pct:
            return summarize_1m_utilization(step.net_io_1m_pct, warmup, cooldown)["mean"]
        return summarize_1m_utilization(step.cpu_1m_pct, warmup, cooldown)["mean"]

    # 3. Determine L1 reference p99 for core categories & find R_max
    err_limit = float(cal_cfg["rmax_error_rate_max"])
    p99_mult = float(cal_cfg["rmax_p99_mult_max"])
    tp_ratio = float(cal_cfg["rmax_throughput_ratio_min"])
    core_cats = [c.category_id for c in workload.categories if c.critical_path] or [workload.categories[0].category_id]

    low_step = ordered_steps[0]
    base_p99 = low_step.category_p99_ms or {cid: 50.0 for cid in core_cats}

    valid_steps: list[StepObservation] = []
    for s in ordered_steps:
        if db_early and s.db_cpu_1m_pct and summarize_1m_utilization(s.db_cpu_1m_pct, warmup, cooldown)["mean"] >= 90.0:
            break
        err_ok = s.error_rate < err_limit
        tp_ok = s.target_rps <= 0 or (s.achieved_rps >= tp_ratio * s.target_rps)
        cur_p99 = s.category_p99_ms or base_p99
        lat_ok = all(cur_p99.get(cid, 0.0) <= p99_mult * base_p99.get(cid, 50.0) for cid in core_cats)
        if err_ok and tp_ok and lat_ok:
            valid_steps.append(s)
        else:
            break

    if not valid_steps:
        valid_steps = [ordered_steps[0]]

    r_max = valid_steps[-1].achieved_rps

    # Fit U(R) on pre-saturation steps (utilization <= 92%)
    fit_candidates = [s for s in valid_steps if _util_of(s) <= 92.0]
    if len(fit_candidates) < 2:
        fit_candidates = ordered_steps[:2]
    xs = [s.achieved_rps for s in fit_candidates]
    ys = [_util_of(s) for s in fit_candidates]
    slope, intercept, r2 = _ols_linear(xs, ys)
    if slope <= 1e-9:
        slope = max(ys[-1] - ys[0], 1.0) / max(xs[-1] - xs[0], 1.0)

    # 4. Invert R_i = U^-1(u_i) for L0..L5 and L6 multipliers
    load_points_rps: dict[str, float] = {}
    for label, target_u in cal_cfg["load_points"].items():
        u = float(target_u)
        if u <= 0.0:
            load_points_rps[label] = 0.0
        else:
            r_val = max(0.1, (u - intercept) / slope)
            load_points_rps[label] = round(r_val, 3)

    for label, mult in cal_cfg["overload_multipliers"].items():
        load_points_rps[label] = round(float(mult) * r_max, 3)

    # 5. Derive per-point steady SLOs and burst SLO anchored to M-asg steady L4 (§4.1 A4 + V4-OPT-3 anti-self-anchoring)
    p99_table = masg_p99_by_point or {}
    async_table = {pt: dict(v) for pt, v in (masg_async_by_point or {}).items()}
    degraded_overrides: dict[str, Any] = {}

    # V4-OPT-3: Guard against baseline degradation self-anchoring (e.g., M-asg async p99 degrading 20x at L4).
    # If a point's ref_async_s exceeds 3.0x the median across points AND > 10.0s, replace with non-degraded median!
    async_by_cat: dict[str, list[tuple[str, float]]] = {}
    for pt, cat_map in async_table.items():
        for cid, val in cat_map.items():
            if val is not None and float(val) > 0:
                async_by_cat.setdefault(cid, []).append((pt, float(val)))
    for cid, pairs in async_by_cat.items():
        if len(pairs) < 2:
            continue
        vals_sorted = sorted(v for _, v in pairs)
        med = vals_sorted[len(vals_sorted) // 2]
        for pt, val in pairs:
            if val > max(10.0, 3.0 * med):
                non_deg = [v for _, v in pairs if v <= max(10.0, 3.0 * med)]
                safe_ref = sorted(non_deg)[len(non_deg) // 2] if non_deg else med
                async_table[pt][cid] = round(safe_ref, 3)
                degraded_overrides[f"{pt}.{cid}"] = {
                    "observed_degraded_ref_async_s": round(val, 3),
                    "substituted_safe_ref_async_s": round(safe_ref, 3),
                    "reason": f"exceeded 3x non-degraded median ({med:.3f}s) and 10s floor (V4-OPT-3)",
                }

    fallback_p99 = valid_steps[-1].category_p99_ms or base_p99

    steady_slos: dict[str, list[CategorySloEntry]] = {}
    for pt in load_points_rps:
        ref_p99 = p99_table.get(pt, fallback_p99)
        ref_async = async_table.get(pt)
        steady_slos[pt] = derive_category_slos(workload, ref_p99, ref_async, cfg)

    l4_ref_p99 = p99_table.get("L4", fallback_p99)
    l4_ref_async = async_table.get("L4")
    burst_slos = derive_category_slos(workload, l4_ref_p99, l4_ref_async, cfg)

    return CalibrationReport(
        bottleneck_resource=bottleneck,  # type: ignore[arg-type]
        memory_headroom_ok=memory_ok,
        min_observed_memory_headroom=round(min_headroom, 4),
        db_saturated_early=db_early,
        slope_u_per_rps=round(slope, 6),
        intercept_u_pct=round(intercept, 4),
        r_squared=round(r2, 5),
        r_max_rps=round(r_max, 3),
        load_points_rps=load_points_rps,
        steady_slos_by_point=steady_slos,
        burst_slos_anchored_l4=burst_slos,
        monolith_hourly_fixed_cost_usd=round(monolith_hourly_fixed_cost_usd, 6),
        degraded_anchor_overrides=degraded_overrides,
    )
