"""A4 Capacity Calibration, U(R) fitting, R_max solver, and Relative SLO derivation."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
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
    """Remove warm-up and cool-down 1-min buckets when series is a raw long (>=8 min) window (Q3.1 / C7).

    V11.3: Adaptive steady windows (2-6 min) have ALREADY discarded the 30s warmup slice inside
    `run_adaptive_steady_load`; avoid double-trimming 4-7 bucket series and dropping the real steady peak.
    """
    if len(series) < max(8, warmup_min + cooldown_min + 3):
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
    fallback_async = float(cfg["async_equivalence"].get("fallback_async_s", 10.0))

    entries: list[CategorySloEntry] = []
    for cat in workload.categories:
        ref_ms = float(ref_p99_by_cat.get(cat.category_id, 50.0))
        k, delta = (crit_k, crit_d) if cat.critical_path else (bg_k, bg_d)
        allowed_ms = max(k * ref_ms, ref_ms + delta)

        ref_a = (ref_async_by_cat or {}).get(cat.category_id)
        if cat.is_async:
            # V8-OPT-5: Never leave max_allowed_async_s=None for async categories (prevents 55s pass-through)
            allowed_a = max(k_async * ref_a, d_async) if ref_a is not None else max(d_async, fallback_async)
        else:
            allowed_a = None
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


def recommend_concurrency_grid(language: str, vcpu: int = 2) -> list[dict[str, Any]]:
    """V10-STAGE-A: Deterministic app-server concurrency sweep grid (avoids default e.g. uWSGI 2x2 ceilings)."""
    lang = (language or "").strip().lower()
    cores = max(1, int(vcpu))
    if lang == "python":
        proc_opts = sorted({cores, 2 * cores, 2 * cores + 1})
        thread_opts = [1, 2, 4, 8]
        return [
            {
                "processes": p,
                "threads": t,
                "total_slots": p * t,
                "uwsgi_args": f"--processes {p} --threads {t} --enable-threads",
                "gunicorn_args": f"--worker-class gthread --workers {p} --threads {t} --keep-alive 65 --backlog 2048",
            }
            for p in proc_opts
            for t in thread_opts
        ]
    if lang in ("nodejs", "node", "javascript", "typescript"):
        worker_opts = sorted({1, cores, max(2, 2 * cores)})
        return [
            {
                "workers": w,
                "total_slots": w,
                "keep_alive_timeout_ms": 65000,
                "headers_timeout_ms": 66000,
                "env": {
                    "RSI_NODE_WORKERS": str(w),
                    "UV_THREADPOOL_SIZE": str(max(8, 4 * cores)),
                    "AWS_NODEJS_CONNECTION_REUSE_ENABLED": "1",
                },
            }
            for w in worker_opts
        ]
    if lang in ("java", "kotlin"):
        return [{"threads": t, "total_slots": t, "env": {"SERVER_TOMCAT_THREADS_MAX": str(t)}} for t in (32, 64, 128, 200)]
    if lang == "go":
        opts = sorted({cores, 2 * cores})
        return [{"gomaxprocs": g, "total_slots": g, "env": {"GOMAXPROCS": str(g)}} for g in opts]
    return [{"workers": w, "total_slots": w} for w in sorted({cores, 2 * cores})]


def next_rmax_probe_rps(
    observations: list[dict[str, Any]],
    *,
    start_rps: float = 10.0,
    growth_factor: float = 2.0,
    max_bisect_steps: int = 4,
    tol_ratio: float = 0.08,
    max_rps_cap: float = 5000.0,
) -> dict[str, Any]:
    """V10-STAGE-A: Exponential expansion + binary search controller for SLO-valid R_max.

    Each item in ``observations`` must have ``{"target_rps": float, "achieved_rps": float, "slo_valid": bool}``.
    Returns ``{"done": bool, "next_rps": float | None, "phase": str, "low_rps": float | None,
    "high_rps": float | None, "r_max_rps": float | None, "reason": str}``.
    """
    if not observations:
        return {
            "done": False,
            "next_rps": round(float(start_rps), 3),
            "phase": "expand",
            "low_rps": None,
            "high_rps": None,
            "r_max_rps": None,
            "reason": "no observations yet; start exponential probe",
        }
    obs = sorted(observations, key=lambda r: float(r["target_rps"]))
    valids = [r for r in obs if bool(r.get("slo_valid"))]
    invalids = [r for r in obs if not bool(r.get("slo_valid"))]

    if not invalids:
        highest = float(valids[-1]["target_rps"])
        nxt = min(float(max_rps_cap), highest * float(growth_factor))
        if nxt <= highest * 1.01:
            return {
                "done": True,
                "next_rps": None,
                "phase": "converged",
                "low_rps": round(float(valids[-1]["achieved_rps"]), 3),
                "high_rps": None,
                "r_max_rps": round(float(valids[-1]["achieved_rps"]), 3),
                "reason": f"reached max_rps_cap={max_rps_cap} without SLO failure",
            }
        return {
            "done": False,
            "next_rps": round(nxt, 3),
            "phase": "expand",
            "low_rps": round(highest, 3),
            "high_rps": None,
            "r_max_rps": round(float(valids[-1]["achieved_rps"]), 3),
            "reason": "all steps valid; expand exponentially to bracket SLO wall",
        }

    low_obs = max((r for r in valids if float(r["target_rps"]) < float(invalids[0]["target_rps"])), key=lambda r: float(r["target_rps"]), default=None)
    if low_obs is None:
        first_bad = float(invalids[0]["target_rps"])
        nxt = max(0.5, first_bad / float(growth_factor))
        if first_bad <= 1.0:
            return {
                "done": True,
                "next_rps": None,
                "phase": "converged",
                "low_rps": None,
                "high_rps": round(first_bad, 3),
                "r_max_rps": round(float(invalids[0]["achieved_rps"]), 3),
                "reason": "even minimum probe rate violated SLO",
            }
        return {
            "done": False,
            "next_rps": round(nxt, 3),
            "phase": "backoff",
            "low_rps": None,
            "high_rps": round(first_bad, 3),
            "r_max_rps": None,
            "reason": "initial probe failed; backing off to establish valid lower bound",
        }

    hi_obs = min((r for r in invalids if float(r["target_rps"]) > float(low_obs["target_rps"])), key=lambda r: float(r["target_rps"]))
    lo_t = float(low_obs["target_rps"])
    hi_t = float(hi_obs["target_rps"])
    bisect_done = sum(1 for r in obs if lo_t <= float(r["target_rps"]) <= hi_t) - 2
    gap_ratio = (hi_t - lo_t) / max(lo_t, 1e-9)

    if gap_ratio <= float(tol_ratio) or bisect_done >= int(max_bisect_steps):
        return {
            "done": True,
            "next_rps": None,
            "phase": "converged",
            "low_rps": round(lo_t, 3),
            "high_rps": round(hi_t, 3),
            "r_max_rps": round(float(low_obs["achieved_rps"]), 3),
            "reason": f"bracketed [{lo_t:.2f}, {hi_t:.2f}] (gap={gap_ratio:.1%})",
        }
    mid = round(0.5 * (lo_t + hi_t), 3)
    return {
        "done": False,
        "next_rps": mid,
        "phase": "bisect",
        "low_rps": round(lo_t, 3),
        "high_rps": round(hi_t, 3),
        "r_max_rps": round(float(low_obs["achieved_rps"]), 3),
        "reason": f"bisecting [{lo_t:.2f}, {hi_t:.2f}] (gap={gap_ratio:.1%})",
    }


def diagnose_early_wall(
    failing_step: StepObservation,
    *,
    min_util_pct: float = 45.0,
    db_busy_pct: float = 65.0,
    mem_free_min: float = 0.20,
    warmup_min: int = 2,
    cooldown_min: int = 1,
) -> dict[str, Any]:
    """V10-STAGE-A: Detect premature SLO failure while CPU, DB, memory, disk, and net are all underutilized.

    Catches classic strawman baseline failures such as linkding's default uWSGI 2x2 hitting 0.198% error at 31% CPU.
    """
    cpu_peak = summarize_1m_utilization(failing_step.cpu_1m_pct, warmup_min, cooldown_min)["max"]
    mem_min = min(trim_steady_series(failing_step.mem_free_ratio_1m, warmup_min, cooldown_min))
    db_peak = summarize_1m_utilization(failing_step.db_cpu_1m_pct, warmup_min, cooldown_min)["max"] if failing_step.db_cpu_1m_pct else 0.0
    disk_peak = summarize_1m_utilization(failing_step.disk_io_1m_pct, warmup_min, cooldown_min)["max"] if failing_step.disk_io_1m_pct else 0.0
    net_peak = summarize_1m_utilization(failing_step.net_io_1m_pct, warmup_min, cooldown_min)["max"] if failing_step.net_io_1m_pct else 0.0

    resource_saturated = (
        cpu_peak >= min_util_pct
        or db_peak >= db_busy_pct
        or disk_peak >= 80.0
        or net_peak >= 80.0
        or mem_min < mem_free_min
    )
    detected = not resource_saturated
    reason = ""
    if detected:
        reason = (
            f"SLO wall hit at {failing_step.target_rps:.1f} rps (err={failing_step.error_rate:.3%}) while "
            f"App CPU peak={cpu_peak:.1f}% (<{min_util_pct:.0f}%), DB CPU peak={db_peak:.1f}% (<{db_busy_pct:.0f}%), "
            f"mem_free={mem_min:.1%}. Likely concurrency/worker/thread/connection-pool or lock bottleneck."
        )
    return {
        "early_wall_detected": detected,
        "cpu_peak_pct": round(cpu_peak, 2),
        "db_cpu_peak_pct": round(db_peak, 2),
        "disk_io_peak_pct": round(disk_peak, 2),
        "net_io_peak_pct": round(net_peak, 2),
        "min_mem_free_ratio": round(mem_min, 4),
        "reason": reason,
    }


def evaluate_db_rightsize(
    current_db_class: str,
    db_cpu_at_rmax_pct: float,
    *,
    ladder: list[str] | None = None,
    idle_threshold_pct: float = 25.0,
    busy_threshold_pct: float = 65.0,
) -> dict[str, Any]:
    """V10.1-STAGE-A: Non-circular DB check with symmetric default ladder (low -> high).

    - Primary baseline rule: start from symmetric ``db.m6g.large`` (2 vCPU / 8 GiB, matching m7g.large).
      Upgrade to ``db.r6g.large`` ONLY if 1x R_max hits ``db_cpu >= busy_threshold_pct``.
    - Diagnostic sensitivity note only: low DB CPU reports headroom for low-load sensitivity analysis
      (never rewrites the primary M-asg baseline using an arbitrary ``k * R_max`` target).
    """
    cls = (current_db_class or "").strip()
    seq = ladder or ["db.m6g.large", "db.r6g.large"]
    if db_cpu_at_rmax_pct >= busy_threshold_pct:
        rec = cls
        action = "keep_or_upsize"
        if cls in seq and seq.index(cls) + 1 < len(seq):
            rec = seq[seq.index(cls) + 1]
            action = "upgrade_and_recalibrate"
        return {
            "role": "upgrade_gate",
            "changes_primary_baseline": action == "upgrade_and_recalibrate",
            "action": action,
            "status": "db_bound",
            "current_db_class": cls,
            "recommended_db_class": rec,
            "db_cpu_at_rmax_pct": round(db_cpu_at_rmax_pct, 2),
            "reason": (
                f"DB CPU {db_cpu_at_rmax_pct:.1f}% >= {busy_threshold_pct:.0f}% at 1x R_max; "
                f"DB is genuinely saturated (recommended: {rec})."
            ),
        }
    if db_cpu_at_rmax_pct < idle_threshold_pct:
        note_target = seq[seq.index(cls) - 1] if cls in seq and seq.index(cls) > 0 else "smaller_sensitivity_tier"
        return {
            "role": "diagnostic_sensitivity_only",
            "changes_primary_baseline": False,
            "action": "keep_primary_record_sensitivity",
            "status": "low_util_sensitivity",
            "current_db_class": cls,
            "recommended_db_class": cls,
            "sensitivity_reference_class": note_target,
            "db_cpu_at_rmax_pct": round(db_cpu_at_rmax_pct, 2),
            "reason": (
                f"DB CPU {db_cpu_at_rmax_pct:.1f}% < {idle_threshold_pct:.0f}% at 1x R_max. "
                f"Keep {cls} fixed as the non-circular M-asg primary baseline; report {note_target} "
                "only as a low-load sensitivity line (do not downsize primary baseline via k*R_max)."
            ),
        }
    return {
        "role": "diagnostic_sensitivity_only",
        "changes_primary_baseline": False,
        "action": "keep",
        "status": "healthy",
        "current_db_class": cls,
        "recommended_db_class": cls,
        "db_cpu_at_rmax_pct": round(db_cpu_at_rmax_pct, 2),
        "reason": f"DB CPU {db_cpu_at_rmax_pct:.1f}% is in healthy range for {cls}.",
    }


def fit_calibration(
    steps: list[StepObservation],
    workload: WorkloadProfile,
    monolith_hourly_fixed_cost_usd: float,
    masg_p99_by_point: dict[str, dict[str, float]] | None = None,
    masg_async_by_point: dict[str, dict[str, float]] | None = None,
    defaults: dict[str, Any] | None = None,
    *,
    calibration_mode: str | None = None,
    concurrency_config: dict[str, Any] | None = None,
    current_db_class: str = "",
    monolith_per_request_var_cost_usd: float = 0.0,
) -> CalibrationReport:
    """Fit U(R), determine R_max, derive load points L0-L6, and generate steady + burst SLOs.

    V10-STAGE-A: Supports ``calibration_mode="slo_relative"`` (anchors L0..L5 directly to measured
    SLO-valid ``r_max`` without linear extrapolation beyond measured data), plus early-wall diagnosis
    and DB right-size recommendation. Defaults to ``"utilization_fit"`` when omitted for backward
    compatibility with existing callers/tests.
    """
    cfg = defaults or load_defaults()
    cal_cfg = cfg["calibration"]
    min_mem_headroom = float(cfg["sizing"]["min_memory_headroom"])
    warmup = int(cal_cfg["warmup_trim_min"])
    cooldown = int(cal_cfg["cooldown_trim_min"])
    mode = (calibration_mode or "utilization_fit").strip().lower()
    if mode not in ("slo_relative", "utilization_fit"):
        raise ValueError(f"Unsupported calibration_mode={calibration_mode!r}")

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

    # V10.7.2: Pick the lowest valid steady step (>=10% CPU when available) as base_p99 anchor
    # so an ultra-low-load probe (e.g. 20 rps @ 20 ms) doesn't trigger a spurious 3.0x wall.
    valid_anchor_cands = [
        s
        for s in ordered_steps
        if s.error_rate < err_limit
        and (s.target_rps <= 0 or s.achieved_rps >= tp_ratio * s.target_rps)
        and _util_of(s) >= 10.0
    ]
    low_step = valid_anchor_cands[0] if valid_anchor_cands else ordered_steps[0]
    base_p99 = low_step.category_p99_ms or {cid: 50.0 for cid in core_cats}

    valid_steps: list[StepObservation] = []
    first_failing_step: StepObservation | None = None
    for s in ordered_steps:
        if db_early and s.db_cpu_1m_pct and summarize_1m_utilization(s.db_cpu_1m_pct, warmup, cooldown)["mean"] >= 90.0:
            first_failing_step = s
            break
        err_ok = s.error_rate < err_limit
        tp_ok = s.target_rps <= 0 or (s.achieved_rps >= tp_ratio * s.target_rps)
        cur_p99 = s.category_p99_ms or base_p99
        lat_ok = all(
            cur_p99.get(cid, 0.0) <= max(p99_mult * base_p99.get(cid, 50.0), base_p99.get(cid, 50.0) + 50.0)
            for cid in core_cats
        )
        if err_ok and tp_ok and lat_ok:
            valid_steps.append(s)
        else:
            first_failing_step = s
            break

    if not valid_steps:
        valid_steps = [ordered_steps[0]]

    rmax_step = valid_steps[-1]
    r_max = rmax_step.achieved_rps
    util_at_rmax = round(_util_of(rmax_step), 2)
    db_cpu_at_rmax = (
        round(summarize_1m_utilization(rmax_step.db_cpu_1m_pct, warmup, cooldown)["mean"], 2)
        if rmax_step.db_cpu_1m_pct
        else None
    )

    early_wall_detected = False
    early_wall_reason = ""
    if first_failing_step is not None and not db_early and bottleneck == "cpu":
        ew = diagnose_early_wall(
            first_failing_step,
            min_util_pct=float(cal_cfg.get("min_valid_bottleneck_util_pct", 45.0)),
            db_busy_pct=float(cal_cfg.get("db_rightsize_busy_cpu_pct", 65.0)),
            mem_free_min=min_mem_headroom,
            warmup_min=warmup,
            cooldown_min=cooldown,
        )
        if ew["early_wall_detected"]:
            early_wall_detected = True
            early_wall_reason = ew["reason"]
            bottleneck = "concurrency_or_lock_capped"

    db_rightsize_rec: dict[str, Any] = {}
    if current_db_class and db_cpu_at_rmax is not None:
        db_rightsize_rec = evaluate_db_rightsize(
            current_db_class,
            db_cpu_at_rmax,
            ladder=list(cal_cfg.get("db_class_ladder", ["db.m6g.large", "db.r6g.large"])),
            idle_threshold_pct=float(cal_cfg.get("db_rightsize_idle_cpu_pct", 25.0)),
            busy_threshold_pct=float(cal_cfg.get("db_rightsize_busy_cpu_pct", 65.0)),
        )

    # Fit U(R) on pre-saturation steps (utilization <= 92%) for diagnostic slope/intercept
    fit_candidates = [s for s in valid_steps if _util_of(s) <= 92.0]
    if len(fit_candidates) < 2:
        fit_candidates = ordered_steps[:2]
    xs = [s.achieved_rps for s in fit_candidates]
    ys = [_util_of(s) for s in fit_candidates]
    slope, intercept, r2 = _ols_linear(xs, ys)
    # V11: Guard against 2-point near-saturation OLS producing non-physical negative intercepts (e.g. -41% / -26%)
    if intercept < -5.0 and xs and xs[0] > 0.0:
        idle_anchor_u = round(min(5.0, max(0.5, ys[0] * 0.25)), 2)
        slope, intercept, r2 = _ols_linear([0.0, *xs], [idle_anchor_u, *ys])
        if intercept < 0.0:
            intercept = idle_anchor_u
            denom = sum(x * x for x in xs) or 1.0
            slope = sum(x * (y - intercept) for x, y in zip(xs, ys)) / denom
            mean_y = sum(ys) / len(ys)
            ss_tot = sum((y - mean_y) ** 2 for y in ys)
            ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
            r2 = max(0.0, min(1.0, 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 1.0))
    if slope <= 1e-9:
        slope = max(ys[-1] - ys[0], 1.0) / max(xs[-1] - xs[0], 1.0)

    # 4. Derive L0..L5 and L6 multipliers (slo_relative avoids linear extrapolation beyond measured data!)
    load_points_rps: dict[str, float] = {}
    if mode == "slo_relative":
        fracs = cal_cfg.get(
            "slo_relative_load_fractions",
            {"L0": 0.0, "L1": 0.10, "L2": 0.40, "L3": 0.65, "L4": 0.85, "L5": 1.00},
        )
        for label, frac in fracs.items():
            f = float(frac)
            load_points_rps[label] = 0.0 if f <= 0.0 else round(max(0.1, f * r_max), 3)
        derivation = "slo_relative: L0..L5 derived directly as fractions of measured SLO-valid R_max (no linear extrapolation)"
    else:
        for label, target_u in cal_cfg["load_points"].items():
            u = float(target_u)
            if u <= 0.0:
                load_points_rps[label] = 0.0
            else:
                r_val = max(0.1, (u - intercept) / slope)
                load_points_rps[label] = round(r_val, 3)
        derivation = "utilization_fit: L0..L5 inverted from OLS U(R) fit"

    for label, mult in cal_cfg["overload_multipliers"].items():
        load_points_rps[label] = round(float(mult) * r_max, 3)

    # 5. Derive per-point steady SLOs and burst SLO anchored to M-asg steady L4 (§4.1 A4 + V4-OPT-3 / V11 anti-self-anchoring)
    p99_table = {pt: dict(v) for pt, v in (masg_p99_by_point or {}).items()}
    async_table = {pt: dict(v) for pt, v in (masg_async_by_point or {}).items()}
    degraded_overrides: dict[str, Any] = {}

    # V11: Guard synchronous ref_p99_ms against unscaled/collapsed M-asg points poisoning relative SLOs
    # (e.g. airline-booking L6_15x 4,243ms single-node collapse -> 6.4s SLO, or kutt single-node L4 1.65s -> 3.99s BURST SLO).
    overload_pts = {"L6_15x", "L6_20x", "BURST"}
    p99_by_cat_steady: dict[str, list[tuple[str, float]]] = {}
    for pt, cat_map in p99_table.items():
        if pt in overload_pts or pt == "L0":
            continue
        for cid, val in cat_map.items():
            if val is not None and float(val) > 0:
                p99_by_cat_steady.setdefault(cid, []).append((pt, float(val)))
    for cid, pairs in p99_by_cat_steady.items():
        vals_sorted = sorted(v for _, v in pairs)
        med_ms = vals_sorted[len(vals_sorted) // 2]
        steady_cap_ms = max(1200.0, 5.0 * med_ms)
        if len(pairs) >= 2:
            for pt, val in pairs:
                if val > steady_cap_ms:
                    non_deg = [v for _, v in pairs if v <= steady_cap_ms]
                    safe_ms = sorted(non_deg)[len(non_deg) // 2] if non_deg else med_ms
                    p99_table[pt][cid] = round(safe_ms, 3)
                    degraded_overrides[f"{pt}.{cid}.p99_ms"] = {
                        "observed_degraded_ref_p99_ms": round(val, 3),
                        "substituted_safe_ref_p99_ms": round(safe_ms, 3),
                        "reason": f"steady point exceeded 5x non-degraded median ({med_ms:.1f}ms) and 1200ms floor (V11-P99-GUARD)",
                    }
        # Also guard L6_15x / L6_20x against unscaled single-node queueing collapse (> max(2000ms, 6x high-steady anchor))
        high_steady_ms = float(
            (p99_table.get("L5") or {}).get(cid)
            or (p99_table.get("L4") or {}).get(cid)
            or vals_sorted[-1]
        )
        overload_cap_ms = max(2000.0, 6.0 * high_steady_ms)
        for ov_pt in ("L6_15x", "L6_20x"):
            ov_val = (p99_table.get(ov_pt) or {}).get(cid)
            if ov_val is not None and float(ov_val) > overload_cap_ms:
                safe_ov_ms = round(max(high_steady_ms * 1.5, min(1500.0, med_ms * 2.0)), 3)
                p99_table[ov_pt][cid] = safe_ov_ms
                degraded_overrides[f"{ov_pt}.{cid}.p99_ms"] = {
                    "observed_degraded_ref_p99_ms": round(float(ov_val), 3),
                    "substituted_safe_ref_p99_ms": safe_ov_ms,
                    "reason": f"overload point exceeded 6x steady anchor ({high_steady_ms:.1f}ms) and 2000ms ceiling (V11-P99-GUARD)",
                }

    # V4-OPT-3 / V10.5 / V11: Guard against extreme baseline async degradation self-anchoring.
    async_by_cat: dict[str, list[tuple[str, float]]] = {}
    for pt, cat_map in async_table.items():
        for cid, val in cat_map.items():
            if val is not None and float(val) > 0:
                async_by_cat.setdefault(cid, []).append((pt, float(val)))
    for cid, pairs in async_by_cat.items():
        if len(pairs) < 2:
            continue
        steady_vals = sorted(v for p, v in pairs if p not in overload_pts)
        vals_sorted = steady_vals or sorted(v for _, v in pairs)
        med = vals_sorted[len(vals_sorted) // 2]
        cap = max(15.0, 5.0 * med)
        ov_cap = max(25.0, 8.0 * med)
        for pt, val in pairs:
            eff_cap = ov_cap if pt in overload_pts else cap
            if val > eff_cap:
                non_deg = [v for p, v in pairs if p not in overload_pts and v <= cap] or [v for _, v in pairs if v <= eff_cap]
                safe_ref = (
                    round(max(sorted(non_deg)[len(non_deg) // 2] * (1.5 if pt in overload_pts else 1.0), med), 3)
                    if non_deg
                    else round(med, 3)
                )
                async_table[pt][cid] = safe_ref
                degraded_overrides[f"{pt}.{cid}"] = {
                    "observed_degraded_ref_async_s": round(val, 3),
                    "substituted_safe_ref_async_s": safe_ref,
                    "reason": f"exceeded {'8x/25s overload' if pt in overload_pts else '5x/15s steady'} median ({med:.3f}s) cap (V4-OPT-3/V11)",
                }

    fallback_p99 = valid_steps[-1].category_p99_ms or base_p99

    l1_fallback_p99 = p99_table.get("L1") or base_p99
    l1_fallback_async = async_table.get("L1")

    steady_slos: dict[str, list[CategorySloEntry]] = {}
    for pt in load_points_rps:
        if pt == "L0":
            # V11.3: Anchor idle L0 to measured L0 or low-load L1 (never copy L5 saturation thresholds!)
            ref_p99 = p99_table.get("L0") or l1_fallback_p99
            ref_async = async_table.get("L0") or l1_fallback_async
        else:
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
        monolith_per_request_var_cost_usd=round(float(monolith_per_request_var_cost_usd or 0.0), 9),
        degraded_anchor_overrides=degraded_overrides,
        calibration_mode=mode,  # type: ignore[arg-type]
        concurrency_config=dict(concurrency_config or {}),
        bottleneck_util_at_rmax_pct=util_at_rmax,
        db_cpu_at_rmax_pct=db_cpu_at_rmax,
        early_wall_detected=early_wall_detected,
        early_wall_reason=early_wall_reason,
        db_rightsize_recommendation=db_rightsize_rec,
        load_point_derivation=derivation,
    )


def check_fixture_skew(
    records: list[dict[str, Any]],
    *,
    entity_key: str = "customer_id",
    size_key: str | None = "response_bytes",
    skew_ratio_threshold: float = 5.0,
    min_entities: int = 2,
) -> dict[str, Any]:
    """V7-OPT-3: Detect hot-entity fixture skew (e.g. single user accumulating 3.6k rows / 616 KB responses).

    Prevents skewed test fixtures from distorting DynamoDB RRU or ALB LCU cost attribution in SELECT_WINNER.
    """
    counts: dict[str, int] = {}
    sizes: dict[str, list[float]] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        ent = str(rec.get(entity_key) or "").strip()
        if not ent:
            continue
        counts[ent] = counts.get(ent, 0) + 1
        if size_key and isinstance(rec.get(size_key), (int, float)):
            sizes.setdefault(ent, []).append(float(rec[size_key]))

    warnings: list[str] = []
    stats: dict[str, Any] = {"entity_key": entity_key, "entity_count": len(counts)}
    if len(counts) >= min_entities:
        max_ent, max_cnt = max(counts.items(), key=lambda kv: kv[1])
        peer_vals = [v for k, v in counts.items() if k != max_ent]
        peer_mean = sum(peer_vals) / len(peer_vals) if peer_vals else float(max_cnt)
        ratio = (max_cnt / peer_mean) if peer_mean > 1e-12 else 0.0
        stats["count_peer_mean"] = round(peer_mean, 2)
        stats["count_max_entity"] = max_ent
        stats["count_max"] = max_cnt
        stats["count_skew_ratio"] = round(ratio, 2)
        if ratio >= skew_ratio_threshold:
            warnings.append(
                f"[V7-OPT-3] 夹具热点偏斜：实体 {entity_key}={max_ent!r} 出现 {max_cnt} 次，"
                f"为其余实体均值 {peer_mean:.1f} 次的 {ratio:.1f}x（阈值 {skew_ratio_threshold:.1f}x）"
            )

    if size_key and len(sizes) >= min_entities:
        ent_avg_sz = {k: sum(v) / len(v) for k, v in sizes.items() if v}
        if len(ent_avg_sz) >= min_entities:
            max_sz_ent, max_sz = max(ent_avg_sz.items(), key=lambda kv: kv[1])
            peer_sz_vals = [v for k, v in ent_avg_sz.items() if k != max_sz_ent]
            peer_mean_sz = sum(peer_sz_vals) / len(peer_sz_vals) if peer_sz_vals else max_sz
            sz_ratio = (max_sz / peer_mean_sz) if peer_mean_sz > 1e-12 else 0.0
            stats["size_peer_mean_bytes"] = round(peer_mean_sz, 1)
            stats["size_max_entity"] = max_sz_ent
            stats["size_max_avg_bytes"] = round(max_sz, 1)
            stats["size_skew_ratio"] = round(sz_ratio, 2)
            if sz_ratio >= skew_ratio_threshold:
                warnings.append(
                    f"[V7-OPT-3] 响应体热点偏斜：实体 {entity_key}={max_sz_ent!r} 平均响应 {max_sz:.0f} B，"
                    f"为其余实体均值 {peer_mean_sz:.0f} B 的 {sz_ratio:.1f}x（阈值 {skew_ratio_threshold:.1f}x）"
                )

    return {"skewed": bool(warnings), "warnings": warnings, "stats": stats}


def reconcile_archived_points_with_calibration(
    ws: Path,
    calibration: CalibrationReport,
    *,
    min_samples_per_category: int | None = 30,
) -> list[str]:
    """V11: Re-evaluate all archived `eval/masg_baseline/<point>/point.json` files against `calibration`.

    Eliminates stale `slo_ratio` / `all_slo_passed` drift when `fit_calibration` is called after `bench-sweep`.
    """
    from rsi_mono2esls.metrics.k6_parser import evaluate_k6_categories

    masg_dir = Path(ws) / "eval" / "masg_baseline"
    if not masg_dir.is_dir():
        return []

    updated: list[str] = []
    for pt_dir in sorted(masg_dir.iterdir()):
        pt_file = pt_dir / "point.json"
        if not pt_dir.is_dir() or not pt_file.is_file():
            continue
        try:
            data = json.loads(pt_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        lbl = str(data.get("label") or pt_dir.name)
        raw_cats = ((data.get("load") or {}).get("categories")) or {}
        if not isinstance(raw_cats, dict) or (lbl.upper() != "L0" and not raw_cats):
            continue
        slos = (
            calibration.burst_slos_anchored_l4
            if lbl.upper() == "BURST"
            else calibration.steady_slos_by_point.get(lbl, calibration.burst_slos_anchored_l4)
        )
        if not slos:
            continue
        eff_min = None if lbl.upper() == "L0" else min_samples_per_category
        all_ok, eval_rows = evaluate_k6_categories(raw_cats, slos, min_samples_per_category=eff_min)
        data["all_slo_passed"] = True if lbl.upper() == "L0" else all_ok
        data["category_results"] = [r.model_dump() for r in eval_rows]
        pt_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        updated.append(lbl)

    summ_file = masg_dir / "sweep_summary.json"
    if updated and summ_file.is_file():
        try:
            summ = json.loads(summ_file.read_text(encoding="utf-8"))
            if isinstance(summ, dict) and isinstance(summ.get("results"), dict):
                for lbl in updated:
                    pf = masg_dir / lbl / "point.json"
                    if pf.is_file():
                        summ["results"][lbl] = json.loads(pf.read_text(encoding="utf-8"))
                summ_file.write_text(json.dumps(summ, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return updated
