"""V10.7.2 unit tests: steady adaptive warmup separation, base_p99 anchor, var cost auto-fill & gate, and case-insensitive table lookup."""
from __future__ import annotations

import json
from pathlib import Path

from rsi_mono2esls.aws_ops.in_region_loadgen import run_adaptive_steady_load
from rsi_mono2esls.aws_ops.snapshot_reset import resolve_table_name
from rsi_mono2esls.coord.checks import check_a4_calibration
from rsi_mono2esls.metrics.calibration import StepObservation, fit_calibration
from rsi_mono2esls.schemas import (
    BaselineSpec,
    BusinessFlowSpec,
    RequestCategorySpec,
    WorkloadProfile,
)


def _sample_wl() -> WorkloadProfile:
    return WorkloadProfile(
        app_id="coffee-test",
        frozen=True,
        categories=[RequestCategorySpec(category_id="browse", weight=1.0, critical_path=True, is_async=False)],
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="view", request_categories=["browse"], outcomes_per_request_mix=1.0)],
    )


def test_v10_7_2_adaptive_steady_warmup_does_not_starve_buckets() -> None:
    calls = {"n": 0}

    def _runner(rps: float, dur: float):
        calls["n"] += 1
        # Simulate slight jitter so convergence takes >=2 steady slices
        p99 = 100.0 if calls["n"] <= 2 else 101.0
        return {
            "total_sent": int(rps * dur),
            "elapsed_s": dur,
            "window_start_utc": f"2026-12-31T00:0{calls['n']}:00+00:00",
            "window_end_utc": f"2026-12-31T00:0{calls['n']+1}:00+00:00",
            "categories": {"browse": {"p50_ms": 20.0, "p95_ms": 60.0, "p99_ms": p99, "error_rate": 0.0, "count": 500, "samples_ms": [20.0, p99]}},
        }

    # max_duration_s=120 with skip_warmup_slices=1 MUST still collect 2 full steady buckets (3 total slices)!
    res = run_adaptive_steady_load(
        "t1072",
        "http://example.invalid",
        50.0,
        [{"category_id": "browse", "weight": 1.0}],
        slice_s=60.0,
        min_duration_s=120.0,
        max_duration_s=120.0,
        skip_warmup_slices=1,
        min_aligned_cw_buckets=2,
        min_samples_per_category=30,
        window_runner=_runner,
    )
    assert res["slices_executed"] == 3
    assert res["measured_cw_buckets"] == 2
    assert res["elapsed_s"] == 120.0
    assert res["stop_reason"] == "converged_and_sampled"


def test_v10_7_2_calibration_base_p99_anchor_and_var_cost() -> None:
    wl = _sample_wl()
    # Full 20..240 ladder (ultra-low 20 rps @ 18ms must NOT falsely cap R_max at 20 rps!)
    steps = [
        StepObservation(target_rps=20.0, achieved_rps=20.0, cpu_1m_pct=[5.0], mem_free_ratio_1m=[0.95], category_p99_ms={"browse": 18.0}),
        StepObservation(target_rps=80.0, achieved_rps=80.0, cpu_1m_pct=[18.0], mem_free_ratio_1m=[0.95], category_p99_ms={"browse": 38.0}),
        StepObservation(target_rps=160.0, achieved_rps=160.0, cpu_1m_pct=[31.0], mem_free_ratio_1m=[0.95], category_p99_ms={"browse": 62.0}),
        StepObservation(target_rps=240.0, achieved_rps=240.0, cpu_1m_pct=[42.0], mem_free_ratio_1m=[0.95], category_p99_ms={"browse": 85.0}),
    ]
    cal = fit_calibration(
        steps,
        wl,
        monolith_hourly_fixed_cost_usd=0.1041,
        calibration_mode="slo_relative",
        monolith_per_request_var_cost_usd=5.93e-7,
    )
    assert cal.r_max_rps == 240.0
    assert cal.monolith_per_request_var_cost_usd == 5.93e-7


def test_v10_7_2_resolve_table_name_case_and_plural_insensitive() -> None:
    cdk_map = {"Flight": "rsi-ab-Flight", "Booking": "rsi-ab-Booking", "Users": "rsi-ab-Users"}
    assert resolve_table_name("flights", table_map=cdk_map) == "rsi-ab-Flight"
    assert resolve_table_name("bookings", table_map=cdk_map) == "rsi-ab-Booking"
    assert resolve_table_name("users", table_map=cdk_map) == "rsi-ab-Users"
    assert resolve_table_name("Flight", table_map=cdk_map) == "rsi-ab-Flight"


def test_v10_7_2_check_a4_requires_nonzero_var_cost_for_dynamodb(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "storage").mkdir(parents=True)
    wl = _sample_wl()
    bs = BaselineSpec(
        region="us-east-1", primary_az="us-east-1a", secondary_subnet_az="us-east-1b",
        instance_type="m7g.large", instance_vcpu=2, instance_memory_gb=8.0, arm64_used=True,
        db_engine="dynamodb", db_instance_class="on-demand", asg_min_capacity=1,
        asg_target_utilization_pct=70.0, app_log_level="INFO",
    )
    steps = [
        StepObservation(target_rps=80.0, achieved_rps=80.0, cpu_1m_pct=[18.0], mem_free_ratio_1m=[0.95], category_p99_ms={"browse": 38.0}),
        StepObservation(target_rps=240.0, achieved_rps=240.0, cpu_1m_pct=[42.0], mem_free_ratio_1m=[0.95], category_p99_ms={"browse": 85.0}),
    ]
    cal_zero = fit_calibration(steps, wl, 0.1041, calibration_mode="slo_relative", monolith_per_request_var_cost_usd=0.0)
    (ws / "storage" / "baseline_spec.json").write_text(bs.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "workload_profile.json").write_text(wl.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "calibration_report.json").write_text(cal_zero.model_dump_json(), encoding="utf-8")
    for lbl in ("L0", "L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"):
        pdir = ws / "eval" / "masg_baseline" / lbl
        pdir.mkdir(parents=True)
        (pdir / "point.json").write_text(
            json.dumps({
                "label": lbl,
                "target_rps": 0.0 if lbl == "L0" else 50.0,
                "per_request_var_cost_usd": 6.0e-7 if lbl in ("L2", "L3", "L4", "L5") else 0.0,
                "load": {"mode": "event_driven_burst" if lbl == "BURST" else "adaptive_steady", "categories": {"browse": {"p99_ms": 40.0}}},
                "asg_scale_readiness": {"ok": True} if lbl == "L6_15x" else None,
            }),
            encoding="utf-8",
        )
    bad = check_a4_calibration(ws)
    assert not bad.ok and "V10.7.2-VARCOST" in bad.summary

    cal_ok = fit_calibration(steps, wl, 0.1041, calibration_mode="slo_relative", monolith_per_request_var_cost_usd=6.0e-7)
    (ws / "storage" / "calibration_report.json").write_text(cal_ok.model_dump_json(), encoding="utf-8")
    good = check_a4_calibration(ws)
    assert good.ok
