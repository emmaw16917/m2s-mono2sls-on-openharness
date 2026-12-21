from __future__ import annotations

from rsi_mono2esls.metrics.attribution import build_q36_three_layer_report
from rsi_mono2esls.metrics.calibration import StepObservation, check_target_utilization_tolerance, fit_calibration
from rsi_mono2esls.metrics.cloudwatch import parse_lambda_report_lines
from rsi_mono2esls.metrics.k6_parser import evaluate_k6_categories
from rsi_mono2esls.schemas import BusinessFlowSpec, RequestCategorySpec, WorkloadProfile


def _workload() -> WorkloadProfile:
    return WorkloadProfile(
        app_id="bookstore",
        categories=[
            RequestCategorySpec(category_id="checkout", weight=0.3, critical_path=True, is_async=True),
            RequestCategorySpec(category_id="browse", weight=0.7, critical_path=False),
        ],
        business_flows=[
            BusinessFlowSpec(flow_id="order_flow", outcome_unit="order_completed", request_categories=["checkout"])
        ],
    )


def test_calibration_fit_rmax_and_burst_slo_anchored_to_l4() -> None:
    wl = _workload()
    steps = [
        StepObservation(
            target_rps=20.0,
            achieved_rps=20.0,
            cpu_1m_pct=[8, 12] + [12.0] * 10 + [10],
            mem_free_ratio_1m=[0.55] * 13,
            error_rate=0.0,
            category_p99_ms={"checkout": 40.0, "browse": 20.0},
        ),
        StepObservation(
            target_rps=100.0,
            achieved_rps=100.0,
            cpu_1m_pct=[45, 50] + [52.0] * 10 + [48],
            mem_free_ratio_1m=[0.42] * 13,
            error_rate=0.0002,
            category_p99_ms={"checkout": 65.0, "browse": 30.0},
        ),
        StepObservation(
            target_rps=180.0,
            achieved_rps=178.0,
            cpu_1m_pct=[85, 89] + [91.0] * 10 + [88],
            mem_free_ratio_1m=[0.30] * 13,
            error_rate=0.0005,
            category_p99_ms={"checkout": 110.0, "browse": 45.0},
        ),
        # Step 4 breaches p99 > 3x L1 (140 > 120) and error rate 0.5% -> excluded from R_max!
        StepObservation(
            target_rps=220.0,
            achieved_rps=195.0,
            cpu_1m_pct=[99.0] * 13,
            mem_free_ratio_1m=[0.25] * 13,
            error_rate=0.005,
            category_p99_ms={"checkout": 180.0, "browse": 90.0},
        ),
    ]
    masg_p99 = {"L4": {"checkout": 80.0, "browse": 35.0}}
    masg_async = {"L4": {"checkout": 4.0}}
    rep = fit_calibration(steps, wl, monolith_hourly_fixed_cost_usd=0.36, masg_p99_by_point=masg_p99, masg_async_by_point=masg_async)

    assert rep.memory_headroom_ok is True
    assert rep.r_max_rps == 178.0
    assert rep.load_points_rps["L6_15x"] == round(1.5 * 178.0, 3)
    # Burst SLO must anchor to M-asg steady L4: checkout critical max(1.5*80, 80+50) = 130ms; async max(2*4, 5) = 8s
    burst_checkout = next(s for s in rep.burst_slos_anchored_l4 if s.category_id == "checkout")
    assert burst_checkout.max_allowed_p99_ms == 130.0
    assert burst_checkout.max_allowed_async_s == 8.0

    # Q3.1 utilization tolerance check (put peak inside steady window, not in the trimmed 1-min cooldown tail)
    tol = check_target_utilization_tolerance([50.0] * 5 + [68.0] + [50.0] * 5, target_pct=50.0)
    assert not tol["ok"] and not tol["peak_ok"]  # 68 > 50 + 15


def test_calibration_flags_low_memory_headroom_for_a3_rollback() -> None:
    wl = _workload()
    steps = [
        StepObservation(target_rps=10.0, achieved_rps=10.0, cpu_1m_pct=[10.0] * 12, mem_free_ratio_1m=[0.25] * 12),
        StepObservation(target_rps=50.0, achieved_rps=50.0, cpu_1m_pct=[40.0] * 12, mem_free_ratio_1m=[0.16] * 12),
    ]
    rep = fit_calibration(steps, wl, monolith_hourly_fixed_cost_usd=0.36)
    assert rep.memory_headroom_ok is False
    assert rep.min_observed_memory_headroom == 0.16


def test_lambda_report_init_billing_and_q36_attribution() -> None:
    lines = [
        "REPORT RequestId: r-1 Duration: 42.5 ms Billed Duration: 43 ms Memory Size: 512 MB Max Memory Used: 118 MB Init Duration: 210.0 ms",
        "REPORT RequestId: r-2 Duration: 15.2 ms Billed Duration: 16 ms Memory Size: 512 MB Max Memory Used: 121 MB",
    ]
    summary = parse_lambda_report_lines(lines)
    assert summary.invocations == 2
    assert summary.cold_starts == 1
    assert summary.cold_start_ratio == 0.5
    # 0.5 GB * (0.043 + 0.210 + 0.016) = 0.5 * 0.269 = 0.1345 GB-s
    assert abs(summary.total_billed_gb_seconds - 0.1345) < 1e-6

    wl = _workload()
    rep_steps = [
        StepObservation(target_rps=10.0, achieved_rps=10.0, cpu_1m_pct=[10.0] * 12, mem_free_ratio_1m=[0.5] * 12),
        StepObservation(target_rps=50.0, achieved_rps=50.0, cpu_1m_pct=[50.0] * 12, mem_free_ratio_1m=[0.5] * 12),
    ]
    cal = fit_calibration(rep_steps, wl, 0.36)
    ok, cat_res = evaluate_k6_categories(
        {
            "checkout": {"p50_ms": 20, "p95_ms": 50, "p99_ms": 70, "error_rate": 0.0, "throughput_rps": 15.0},
            "browse": {"p50_ms": 10, "p95_ms": 20, "p99_ms": 30, "error_rate": 0.0, "throughput_rps": 35.0},
        },
        cal.burst_slos_anchored_l4,
    )
    assert ok
    q36 = build_q36_three_layer_report(
        "L4",
        target_rps=25.0,
        r_max_rps=50.0,
        category_metrics=cat_res,
        component_metrics={"order_lambda": summary.to_dict()},
        trace_spans=[
            {"trace_id": "t1", "category_id": "checkout", "component": "order_lambda", "duration_ms": 30.0, "error": False},
            {"trace_id": "t1", "category_id": "checkout", "component": "aurora_pg", "duration_ms": 70.0, "error": False},
        ],
    )
    assert q36["rho_vs_monolith_rmax"] == 0.5
    assert q36["layer3_trace_attribution"]["checkout"]["aurora_pg"]["time_share_pct"] == 70.0
