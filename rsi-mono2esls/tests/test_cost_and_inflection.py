from __future__ import annotations

import pytest

from rsi_mono2esls.cost.attribution import attribute_business_flow_costs
from rsi_mono2esls.cost.calculator import compute_hourly_cost_from_usage
from rsi_mono2esls.cost.inflection import select_fair_winner_and_ablation, solve_cost_inflection
from rsi_mono2esls.schemas import CalibrationReport, DiagnosticEvalReport


def _cal() -> CalibrationReport:
    return CalibrationReport(
        slope_u_per_rps=0.45,
        intercept_u_pct=2.0,
        r_max_rps=200.0,
        load_points_rps={"L0": 0.0, "L1": 6.7, "L2": 40.0, "L3": 106.7, "L4": 151.1, "L5": 195.5},
        steady_slos_by_point={},
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.3641,
    )


def test_q2_cost_split_and_q35_proportional_attribution() -> None:
    usage = {
        "lambda_event_requests": 36000,
        "lambda_event_arm64_gb_seconds": 900.0,
        "apigw_http_requests": 36000,
        "db_instance_class": "db.r6g.large",
        "db_instance_hours": 0.5,
        "cw_logs_ingest_gb": 0.2,
        "xray_traces": 36000,
        "loadgen_hours": 0.5,
    }
    breakdown = compute_hourly_cost_from_usage(usage, window_seconds=1800.0)
    assert breakdown.managed_db_hourly_usd == pytest.approx(0.26, rel=1e-4)
    assert breakdown.included_total_hourly_usd > breakdown.managed_db_hourly_usd
    assert breakdown.excluded_observability_hourly_usd > 0.145  # loadgen + logs + xray excluded from workload total

    attr = attribute_business_flow_costs(
        direct_flow_hourly_usd={"order": 0.08, "catalog": 0.04},
        shared_resources_hourly_usd={"database": 0.26, "alb": 0.03},
        shared_resource_usage_by_flow={
            "database": {"order": 750.0, "catalog": 250.0},  # 75% / 25% DB query time
            "alb": {"order": 2000.0, "catalog": 8000.0},     # 20% / 80% request share
        },
        completed_outcomes_per_hour={"order": 3600.0, "catalog": 14400.0},
    )
    assert attr["total_hourly_usd"] == pytest.approx(0.41, rel=1e-5)
    assert sum(attr["shared_resource_shares"]["database"].values()) == pytest.approx(1.0)
    assert sum(attr["shared_resource_shares"]["alb"].values()) == pytest.approx(1.0)
    # order hourly = 0.08 + 0.26*0.75 + 0.03*0.20 = 0.281
    assert attr["flow_hourly_usd"]["order"] == pytest.approx(0.281, rel=1e-5)


def test_inflection_solver_and_no_extrapolation_disciplines() -> None:
    cal = _cal()
    # Case 1: Normal inflection within single-node R_max (DB fixed cost cancels out in F_m - F_n!)
    inf = solve_cost_inflection(
        f_m_hourly=0.3641,
        v_m_per_req=0.0,
        f_n_hourly=0.2600,
        v_n_per_req=0.000002,
        calibration=cal,
    )
    assert inf["status"] == "inflection_within_single_node"
    # R* = (0.3641 - 0.26) / (3600 * 2e-6) = 0.1041 / 0.0072 = 14.4583 rps
    assert inf["r_star_rps"] == pytest.approx(14.4583, rel=1e-3)
    assert inf["u_star_pct"] is not None and 0 < inf["u_star_pct"] < 100
    assert inf["billing_cycle_n_star"]["constant_24x7"]["status"] == "inflection_exists"

    # Case 2: F_n >= F_m and v_n >= v_m -> never_cheaper
    never = solve_cost_inflection(0.3641, 0.0, 0.4200, 0.000002, cal)
    assert never["status"] == "never_cheaper"
    assert never["r_star_rps"] is None

    # Case 3: R* > R_max -> beyond_single_node_rmax, u_star_pct MUST NOT be extrapolated
    beyond = solve_cost_inflection(0.3641, 0.0, 0.2600, 1e-7, cal)
    assert beyond["status"] == "beyond_single_node_rmax"
    assert beyond["r_star_rps"] > cal.r_max_rps
    assert beyond["u_star_pct"] is None


def test_fair_winner_selection_on_tuned_vs_tuned_and_2x2_ablation() -> None:
    # Crucial test: v1-init is MORE expensive than v0-tuned, so without D-local on v1, v1 would falsely lose!
    # After symmetric D-local on v1 (e.g. turning off RDS Proxy after DynamoDB swap), v1-tuned wins!
    init_reports = {
        "v0": DiagnosticEvalReport(
            variant_id="v0",
            stage_tag="init",
            all_slo_passed=True,
            bottleneck_category="checkout",
            bottleneck_p99_ms=95.0,
            target_unit_outcome_cost_usd=0.000130,
        ),
        "v1": DiagnosticEvalReport(
            variant_id="v1",
            stage_tag="init",
            all_slo_passed=True,
            bottleneck_category="checkout",
            bottleneck_p99_ms=88.0,
            target_unit_outcome_cost_usd=0.000112,  # worse than v0-tuned (0.000100)!
        ),
    }
    tuned_reports = {
        "v0": DiagnosticEvalReport(
            variant_id="v0",
            stage_tag="tuned",
            all_slo_passed=True,
            bottleneck_category="checkout",
            bottleneck_p99_ms=78.0,
            target_unit_outcome_cost_usd=0.000100,
        ),
        "v1": DiagnosticEvalReport(
            variant_id="v1",
            stage_tag="tuned",
            all_slo_passed=True,
            bottleneck_category="checkout",
            bottleneck_p99_ms=62.0,
            target_unit_outcome_cost_usd=0.000075,  # wins after symmetric D-local!
        ),
    }
    summary = select_fair_winner_and_ablation(tuned_reports, init_reports, masg_unit_outcome_cost_usd=0.000140)
    assert summary["winner_variant_id"] == "v1"
    assert summary["comparison_basis"] == "post_d_local_tuned_vs_tuned"
    assert summary["o7_l3_counterfactual"]["b_primary_top1_hit"] is False
    assert summary["o7_l3_counterfactual"]["cost_regret_pct"] == pytest.approx(33.33, rel=1e-2)
    assert len(summary["ablation_2x2_table"]) == 5  # M-asg + v0-init + v0-tuned + v1-init + v1-tuned
