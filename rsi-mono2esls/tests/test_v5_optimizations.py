"""Unit tests for V5-OPT pipeline guards derived from cross-app (ecommerce, bookstore, acmeair) findings."""
from __future__ import annotations

from typing import Any

from rsi_mono2esls.aws_ops.cdk_runner import check_cfn_template_compliance
from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.cost.inflection import is_marginal_slo_ratio, select_fair_winner_and_ablation
from rsi_mono2esls.engine.b4_validator import estimate_first_order_cost, validate_b4_global_consistency
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import (
    BaselineSpec,
    CalibrationReport,
    CandidateUnit,
    CategoryMetricResult,
    CostStructurePreview,
    DArchCandidateSpec,
    DatabaseProfile,
    DecompositionPlan,
    DiagnosticEvalReport,
    EntryTopologyPlan,
    MigrationPlan,
    MonolithProfile,
    RequestCategorySpec,
    UnitOptionCandidate,
    WorkloadProfile,
    BusinessFlowSpec,
)


def _sample_calibration(f_m: float = 0.3641) -> CalibrationReport:
    return CalibrationReport(
        slope_u_per_rps=0.2,
        intercept_u_pct=2.0,
        r_max_rps=120.0,
        load_points_rps={"L0": 0.0, "L1": 20.0, "L4": 120.0, "L6_15x": 180.0},
        steady_slos_by_point={},
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=f_m,
        monolith_per_request_var_cost_usd=0.0,
    )


def _sample_plan(entry_kind: str = "alb_front", routing: str = "alb_target") -> MigrationPlan:
    return MigrationPlan(
        app_id="acmeair",
        selected_scenario="bursty",
        entry=EntryTopologyPlan(
            entry_kind=entry_kind,
            nat_gateway_enabled=False,
            seed_ids=["SEED-ENTRY-01"],
            rationale="SEED-ENTRY-01 single entry",
        ),
        selected_units={
            "u-booking": UnitOptionCandidate(
                option_id="opt-1",
                compute="lambda_event",
                routing=routing,
                seed_ids=["SEED-COMP-01"],
                rationale="SEED-COMP-01 lambda event",
            )
        },
        cost_preview=CostStructurePreview(
            f_m_hourly_usd=0.3641,
            f_n_hourly_usd=0.2825,
            v_n_per_req_est_usd=1e-6,
            predicted_advantage_regime="low_and_bursty",
        ),
    )


def test_v5_opt_1_b4_data_layer_scale_to_zero_and_burst_feasibility() -> None:
    # Case A: Always-on managed DocumentDB/RDS ($0.26/h) -> cannot scale to zero, burst_daily infeasible
    baseline_docdb = BaselineSpec(db_engine="documentdb", db_instance_class="db.r6g.large")
    cal_docdb = _sample_calibration(f_m=0.3641)
    plan_docdb = _sample_plan("alb_front", "alb_target")
    preview = estimate_first_order_cost(baseline_docdb, cal_docdb, plan_docdb)
    assert preview.data_layer_scales_to_zero is False
    assert preview.burst_inflection_feasible is False
    assert preview.h_breakeven_hours_per_day is not None and preview.h_breakeven_hours_per_day > 15.0
    assert "不随占空比缩零" in preview.notes
    assert "无月拐点" in preview.notes

    # Validate soft warning emitted by B4 global validator
    mono = MonolithProfile(
        app_id="acmeair",
        language="nodejs",
        framework="express",
        database=DatabaseProfile(engine_family="mongodb", is_relational=False),
    )
    wl = WorkloadProfile(
        app_id="acmeair",
        categories=[RequestCategorySpec(category_id="book", weight=1.0, endpoints=["/book"])],
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="booking", request_categories=["book"])],
    )
    decomp = DecompositionPlan(
        units=[CandidateUnit(unit_id="u-booking", roles=["online-api"], routes=["/book"])]
    )
    res = validate_b4_global_consistency(mono, wl, baseline_docdb, cal_docdb, decomp, plan_docdb, SeedRegistry())
    assert any("V5-OPT-1" in w for w in res.soft_warnings)

    # Case B: DynamoDB on-demand + HTTP API (no fixed floor) -> scales to zero, burst_daily feasible
    baseline_ddb = BaselineSpec(db_engine="dynamodb", db_instance_class="on-demand")
    cal_ddb = _sample_calibration(f_m=0.1041)
    plan_ddb = _sample_plan("apigw_http_front", "apigw_integration")
    preview_ddb = estimate_first_order_cost(baseline_ddb, cal_ddb, plan_ddb)
    assert preview_ddb.data_layer_scales_to_zero is True
    assert preview_ddb.burst_inflection_feasible is True
    assert preview_ddb.h_breakeven_hours_per_day == 0.0


def test_v5_opt_3_cdk_compliance_blocks_sync_reserved_concurrency_allows_async() -> None:
    baseline = BaselineSpec(db_engine="dynamodb", db_instance_class="on-demand")

    # Sync ALB Lambda + Sync APIGW Lambda (via Alias) + Async SQS Lambda all have ReservedConcurrentExecutions
    tpl: dict[str, Any] = {
        "Resources": {
            "SyncAlbFn": {
                "Type": "AWS::Lambda::Function",
                "Properties": {"ReservedConcurrentExecutions": 5},
            },
            "AlbTg": {
                "Type": "AWS::ElasticLoadBalancingV2::TargetGroup",
                "Properties": {"TargetType": "lambda", "Targets": [{"Id": {"Fn::GetAtt": ["SyncAlbFn", "Arn"]}}]},
            },
            "SyncApigwFn": {
                "Type": "AWS::Lambda::Function",
                "Properties": {"ReservedConcurrentExecutions": 10},
            },
            "SyncApigwAlias": {
                "Type": "AWS::Lambda::Alias",
                "Properties": {"FunctionName": {"Ref": "SyncApigwFn"}},
            },
            "HttpIntegration": {
                "Type": "AWS::ApiGatewayV2::Integration",
                "Properties": {"IntegrationUri": {"Ref": "SyncApigwAlias"}},
            },
            "AsyncSqsWorkerFn": {
                "Type": "AWS::Lambda::Function",
                "Properties": {"ReservedConcurrentExecutions": 4},
            },
            "SqsEsm": {
                "Type": "AWS::Lambda::EventSourceMapping",
                "Properties": {"FunctionName": {"Ref": "AsyncSqsWorkerFn"}},
            },
        }
    }
    verdict = check_cfn_template_compliance(tpl, baseline)
    assert verdict["passed"] is False
    assert any("SyncAlbFn" in v and "V5-OPT-3" in v for v in verdict["violations"])
    assert any("SyncApigwFn" in v and "V5-OPT-3" in v for v in verdict["violations"])
    assert not any("AsyncSqsWorkerFn" in v for v in verdict["violations"])


def test_v5_opt_4_and_6_marginal_compliance_and_window_hygiene_consistency() -> None:
    assert is_marginal_slo_ratio(0.9511) is True
    assert is_marginal_slo_ratio(1.09) is True
    assert is_marginal_slo_ratio(0.75) is False
    assert is_marginal_slo_ratio(1.25) is False

    v0 = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=True,
        bottleneck_category="booking_history_view",
        bottleneck_p99_ms=130.2,
        target_unit_outcome_cost_usd=6.31e-6,
        window_hygiene="prewarmed_readonly",
        points={
            "L6_15x": [
                CategoryMetricResult(
                    category_id="booking_history_view",
                    p50_ms=55.0,
                    p95_ms=98.0,
                    p99_ms=130.2,
                    error_rate=0.0,
                    throughput_rps=30.0,
                    slo_passed=True,
                    slo_ratio=0.9511,
                )
            ]
        },
    )
    v1 = DiagnosticEvalReport(
        variant_id="v1",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=True,
        bottleneck_category="booking_history_view",
        bottleneck_p99_ms=130.1,
        target_unit_outcome_cost_usd=9.52e-6,
        window_hygiene="cold_ramp_no_prewarm",
        points={
            "L6_15x": [
                CategoryMetricResult(
                    category_id="booking_history_view",
                    p50_ms=54.0,
                    p95_ms=97.0,
                    p99_ms=130.1,
                    error_rate=0.0,
                    throughput_rps=30.0,
                    slo_passed=True,
                    slo_ratio=0.9503,
                )
            ]
        },
    )
    summary = select_fair_winner_and_ablation(
        {"v0": v0, "v1": v1},
        d_local_rounds_by_variant={"v0": 5, "v1": 4},
        retained_rounds_by_variant={"v0": 5, "v1": 3},
    )
    assert summary["winner_variant_id"] == "v0"
    assert summary["winner_marginal_compliance"] is True
    assert summary["marginal_compliance_warning"] is not None
    assert summary["window_hygiene_consistent"] is False
    assert summary["window_hygiene_warning"] is not None

    tuned_rows = {r["checkpoint"]: r for r in summary["ablation_2x2_table"]}
    assert tuned_rows["v0-tuned (post-D-local)"]["retained_round"] == 5
    assert tuned_rows["v0-tuned (post-D-local)"]["marginal_compliance"] is True
    assert tuned_rows["v1-tuned (post-D-local)"]["retained_round"] == 3


def test_v5_opt_5_d_arch_reconcile_skips_zero_isolation_candidate() -> None:
    v1_data = DArchCandidateSpec(
        variant_id="v1",
        axis="h5_data_layer",
        description="DocumentDB -> DynamoDB",
        target_units=["svc-booking"],
        replacement_summary={"to_db": "dynamodb"},
        source_reason="h5_data_candidate",
    )
    v2_zero_iso = DArchCandidateSpec(
        variant_id="v2",
        axis="compute_interaction_entry",
        description="svc-data-loader ecs_express -> lambda_event",
        target_units=["svc-data-loader"],
        replacement_summary={"from_compute": "ecs_express", "to_compute": "lambda_event"},
        source_reason="b2_tied_candidate",
    )
    v3_real_flip = DArchCandidateSpec(
        variant_id="v3",
        axis="compute_interaction_entry",
        description="svc-flight-search lambda_event -> ecs_fargate",
        target_units=["svc-flight-search"],
        replacement_summary={"from_compute": "lambda_event", "to_compute": "ecs_fargate"},
        source_reason="b2_tied_candidate",
    )
    manifest = {
        "units": {
            "svc-data-loader": {"compute": "lambda_event"},
            "svc-flight-search": {"compute": "lambda_event"},
        }
    }
    kept, skipped = HybridMigrationFlow._reconcile_d_arch_against_manifest(
        [v1_data, v2_zero_iso, v3_real_flip], manifest
    )
    assert [c.variant_id for c in kept] == ["v1", "v3"]
    assert len(skipped) == 1
    assert skipped[0]["variant_id"] == "v2"
    assert "zero_isolation" in skipped[0]["reason"]


def test_v5_zero_pc_first_d_local_two_stage_retention(tmp_path: Any) -> None:
    """Verify Zero-PC First two-stage D_LOCAL rules:
    1) Cold-only breach (Warm already ok) blocks PC / F_n increase even if overall flips pass;
    2) Cost cut >= 3% or F_n reduction with non-degraded Warm SLO is kept;
    3) Warm-failing Stage 1 rejects crossing 12% F_m duty-cycle redline when overall isn't newly fixed.
    """
    import json
    from pathlib import Path
    from unittest.mock import MagicMock
    from rsi_mono2esls.coord.template import TaskSpec

    ws = Path(tmp_path) / "ws"
    (ws / "storage").mkdir(parents=True)
    (ws / "eval" / "variants").mkdir(parents=True)
    (ws / "coord").mkdir(parents=True)
    (ws / "ledger").mkdir(parents=True)
    (ws / "output" / "repo").mkdir(parents=True)

    cal = {
        "slope_u_per_rps": 0.2,
        "intercept_u_pct": 2.0,
        "r_max_rps": 100.0,
        "load_points_rps": {"L4": 200.0},
        "steady_slos_by_point": {
            "L4": [
                {"category_id": "cat_a", "critical_path": True, "ref_p99_ms": 50.0, "max_allowed_p99_ms": 100.0},
            ]
        },
        "burst_slos_anchored_l4": [],
        "monolith_hourly_fixed_cost_usd": 0.1041,
    }
    wl = {"categories": [{"category_id": "cat_a", "weight": 1.0, "critical_path": True}]}
    (ws / "storage" / "calibration_report.json").write_text(json.dumps(cal), encoding="utf-8")
    (ws / "storage" / "workload_profile.json").write_text(json.dumps(wl), encoding="utf-8")
    (ws / "storage" / "migration_plan.json").write_text(json.dumps({"app_id": "demo"}), encoding="utf-8")

    # Initial best: Warm is PASS (60ms <= 100ms), only cold_start breaks overall p99 (600ms)
    best = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="init",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="cat_a",
        bottleneck_p99_ms=600.0,
        target_unit_outcome_cost_usd=4.0e-5,
        fixed_hourly_cost_usd=0.0,
        diagnostic_point="L4",
        points={
            "L4": [
                CategoryMetricResult(
                    category_id="cat_a",
                    p50_ms=25.0,
                    p95_ms=50.0,
                    p99_ms=600.0,
                    p99_warm_ms=60.0,
                    p99_cold_ms=650.0,
                    cold_start_rate=0.02,
                    dominant_tail_cause="cold_start",
                    error_rate=0.0,
                    throughput_rps=50.0,
                    slo_passed=False,
                    slo_ratio=6.0,
                )
            ]
        },
    )
    (ws / "eval" / "variants" / "v0-best.json").write_text(best.model_dump_json(), encoding="utf-8")
    (ws / "eval" / "variants" / "v0-tuned.json").write_text(best.model_dump_json(), encoding="utf-8")
    (ws / "coord" / "d_local_v0_state.json").write_text(
        json.dumps({"variant": "v0", "round": 0, "no_gain_streak": 0, "best_snapshot": "snap0", "converged": False}),
        encoding="utf-8",
    )

    disp = MagicMock()
    disp.ws = ws
    disp.coord = ws / "coord"
    disp.shadow.snapshot.return_value = "snap_new"
    flow = HybridMigrationFlow(mode="benchmark")
    spec = TaskSpec(id="D_LOCAL_v0", runner="agent", role="rsi-tuner", stage="D_LOCAL", variant="v0")

    # Round 1: Buys PC (F_n 0 -> 0.084 $/h) to fix cold-only breach -> MUST BE REJECTED under Zero-PC First!
    r1_pc = best.model_copy(
        update={
            "stage_tag": "round-1",
            "all_slo_passed": True,
            "bottleneck_p99_ms": 70.0,
            "target_unit_outcome_cost_usd": 4.2e-5,
            "fixed_hourly_cost_usd": 0.084,
            "points": {
                "L4": [
                    CategoryMetricResult(
                        category_id="cat_a",
                        p50_ms=25.0,
                        p95_ms=50.0,
                        p99_ms=70.0,
                        p99_warm_ms=60.0,
                        dominant_tail_cause="within_budget",
                        error_rate=0.0,
                        throughput_rps=50.0,
                        slo_passed=True,
                        slo_ratio=0.70,
                    )
                ]
            },
        }
    )
    (ws / "eval" / "variants" / "v0-round-1.json").write_text(r1_pc.model_dump_json(), encoding="utf-8")
    flow._evaluate_d_local_round(spec, disp)
    st1 = json.loads((ws / "coord" / "d_local_v0_state.json").read_text(encoding="utf-8"))
    assert st1["no_gain_streak"] == 1  # rejected!
    disp.shadow.restore_all.assert_called()

    # Round 2: Zero-F_n code optimization cuts unit cost by 4% (>= 3%) while keeping Warm ok -> MUST BE KEPT!
    r2_cost = best.model_copy(
        update={
            "stage_tag": "round-2",
            "target_unit_outcome_cost_usd": 3.84e-5,  # -4.0%
            "fixed_hourly_cost_usd": 0.0,
        }
    )
    (ws / "eval" / "variants" / "v0-round-2.json").write_text(r2_cost.model_dump_json(), encoding="utf-8")
    flow._evaluate_d_local_round(spec, disp)
    st2 = json.loads((ws / "coord" / "d_local_v0_state.json").read_text(encoding="utf-8"))
    assert st2["no_gain_streak"] == 0
    assert st2["retained_round"] == 2



def test_v5_opt_2_billing_error_detection():
    from rsi_mono2esls.coord.dispatcher import is_billing_error, is_infra_error

    arr = "API error: Error code: 400 - {'error': {'code': 'Arrearage', 'message': 'overdue-payment'}}"
    assert is_billing_error(arr) is True
    assert is_billing_error("insufficient_quota: credit balance depleted") is True
    assert is_billing_error("Network error: Connection error..") is False
    assert is_infra_error("Network error: Connection error..") is True


def test_v5_opt_3_worker_cwd_and_deny_rules(tmp_path: Path):
    from rsi_mono2esls.coord.workers import WorkerJob, worker_settings

    job = WorkerJob(
        task_id="C1_v0",
        attempt=1,
        role="rsi-developer",
        ws=tmp_path,
        coord_dir=tmp_path / "coord",
        prompt="test",
        system_prompt="sys",
        scope=("output/repo/**",),
        max_turns=60,
        timeout_s=60.0,
    )
    cfg = worker_settings(job, other_servers=[])
    denied = cfg["permission"]["denied_commands"]
    assert "*Get-ChildItem*-Recurse*runs*" in denied
    assert "*Get-ChildItem*-Recurse*rsi-mono2esls*" in denied


def test_v5_opt_4_c1_prompts_include_authorizer_and_idempotency_guards():
    from rsi_mono2esls.coord.prompts import STAGE_SUMMARIES

    assert "<apiId>/<stage>/*" in STAGE_SUMMARIES["C1_SHARED"]
    assert "event_type" in STAGE_SUMMARIES["C1_SHARED"]
    assert "<apiId>/<stage>/*" in STAGE_SUMMARIES["C1"]
    assert "event_type" in STAGE_SUMMARIES["C1"]
    assert "autoDeleteObjects: true" in STAGE_SUMMARIES["C2"]


def test_v5_opt_5_free_text_diagnostic_point_resolution():
    from rsi_mono2esls.cost.inflection import _weighted_slo_pass_ratio, resolve_diagnostic_point_key
    from rsi_mono2esls.schemas import CategoryMetricResult, DiagnosticEvalReport

    points = {
        "L4": [
            CategoryMetricResult(
                category_id="warehouse_ops",
                p50_ms=30.0,
                p95_ms=80.0,
                p99_ms=134.4,
                error_rate=0.0,
                throughput_rps=10.0,
                slo_passed=True,
                slo_ratio=0.88,
            ),
            CategoryMetricResult(
                category_id="order_read",
                p50_ms=20.0,
                p95_ms=40.0,
                p99_ms=149.7,
                error_rate=0.0,
                throughput_rps=16.0,
                slo_passed=False,
                slo_ratio=1.24,
            ),
        ]
    }
    assert resolve_diagnostic_point_key(points, "L4 (103.986 rps steady, bottleneck point)") == "L4"
    rep = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="order_read",
        bottleneck_p99_ms=149.7,
        target_unit_outcome_cost_usd=0.0009,
        diagnostic_point="L4 (103.986 rps steady, single load point this round)",
        points=points,
    )
    w_ratio, p_cnt, tot_cnt, worst_r = _weighted_slo_pass_ratio(rep)
    assert (p_cnt, tot_cnt) == (1, 2)
    assert abs(w_ratio - 0.5) < 1e-6
    assert abs(worst_r - 1.24) < 1e-6


def test_v5_opt_6_dynamic_variant_check_resolver(tmp_path: Path):
    from rsi_mono2esls.coord.checks import resolve_check
    from rsi_mono2esls.schemas import DiagnosticEvalReport

    var_dir = tmp_path / "eval" / "variants"
    var_dir.mkdir(parents=True)
    rep = DiagnosticEvalReport(
        variant_id="DA-INT-SQS2EB-NOFLOOR",
        stage_tag="init",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="order_create",
        bottleneck_p99_ms=167.0,
        target_unit_outcome_cost_usd=0.000699,
        diagnostic_point="L4",
    )
    (var_dir / "DA-INT-SQS2EB-NOFLOOR-init.json").write_text(rep.model_dump_json(), encoding="utf-8")
    chk = resolve_check("check_DA-INT-SQS2EB-NOFLOOR_init")
    res = chk(tmp_path)
    assert res.ok is True
    assert "DA-INT-SQS2EB-NOFLOOR-init" in res.summary


def test_v5_opt_7_max_arch_variants_zero_and_one(tmp_path: Path):
    import json
    from unittest.mock import MagicMock
    from rsi_mono2esls.coord.flow import HybridMigrationFlow
    from rsi_mono2esls.coord.template import TaskSpec
    from rsi_mono2esls.schemas import (
        CalibrationReport,
        CostStructurePreview,
        DArchCandidateSpec,
        DiagnosticEvalReport,
        EntryTopologyPlan,
        MigrationPlan,
        UnitOptionCandidate,
    )

    (tmp_path / "storage").mkdir(parents=True)
    (tmp_path / "eval" / "variants").mkdir(parents=True)
    (tmp_path / "storage" / "calibration_report.json").write_text(
        CalibrationReport(
            bottleneck_resource="cpu",
            slope_u_per_rps=0.5,
            intercept_u_pct=2.0,
            r_squared=0.99,
            r_max_rps=100.0,
            load_points_rps={"L4": 80.0},
            steady_slos_by_point={"L4": []},
            burst_slos_anchored_l4=[],
            monolith_hourly_fixed_cost_usd=0.10,
            monolith_per_request_var_cost_usd=1e-6,
        ).model_dump_json(),
        encoding="utf-8",
    )
    plan = MigrationPlan(
        app_id="demo",
        selected_scenario="bursty",
        entry=EntryTopologyPlan(
            entry_kind="apigw_http_front",
            auth_carrier="gateway_authorizer",
            seed_ids=["SEED-ENTRY-01"],
            rationale="SEED-ENTRY-01",
        ),
        selected_units={
            "u1": UnitOptionCandidate(
                option_id="u1-opt1",
                compute="lambda_event",
                seed_ids=["SEED-COMP-01"],
                rationale="SEED-COMP-01",
            )
        },
        cost_preview=CostStructurePreview(
            f_m_hourly_usd=0.10,
            f_n_hourly_usd=0.0,
            v_m_per_req_usd=1e-6,
            v_n_per_req_est_usd=4e-6,
            predicted_advantage_regime="low_and_bursty",
        ),
        d_arch_candidates=[
            DArchCandidateSpec(
                variant_id="DA-1",
                axis="compute_interaction_entry",
                description="cand 1 SEED-COMP-01",
                source_reason="b2_tied_candidate",
                priority=1,
                expected_f_n_delta_hourly_usd=0.0,
                seed_ids=["SEED-COMP-01"],
            ),
            DArchCandidateSpec(
                variant_id="DA-2",
                axis="h5_data_layer",
                description="cand 2 SEED-COMP-02",
                source_reason="h5_data_candidate",
                priority=2,
                expected_f_n_delta_hourly_usd=0.0,
                seed_ids=["SEED-COMP-02"],
            ),
        ],
    )
    (tmp_path / "storage" / "migration_plan.json").write_text(plan.model_dump_json(), encoding="utf-8")
    (tmp_path / "eval" / "variants" / "v0-tuned.json").write_text(
        DiagnosticEvalReport(
            variant_id="v0",
            stage_tag="tuned",
            c3_passed=True,
            all_slo_passed=False,
            bottleneck_category="c",
            bottleneck_p99_ms=200.0,
            target_unit_outcome_cost_usd=0.001,
        ).model_dump_json(),
        encoding="utf-8",
    )

    disp = MagicMock()
    disp.ws = tmp_path
    disp.board.tasks.return_value = {}
    spec = TaskSpec(id="D_ARCH_DECIDE", runner="dispatcher", action="d_arch_decide")

    # max_arch_variants=0 -> skip D-arch
    res0 = HybridMigrationFlow(mode="benchmark", max_arch_variants=0)._act_d_arch_decide(spec, disp)
    assert res0.ok is True
    dec0 = json.loads((tmp_path / "eval" / "d_arch_decision.json").read_text(encoding="utf-8"))
    assert dec0["triggered"] is False
    assert dec0["variants_mounted"] == []

    # max_arch_variants=1 -> mount only top-1 candidate
    res1 = HybridMigrationFlow(mode="benchmark", max_arch_variants=1)._act_d_arch_decide(spec, disp)
    assert res1.ok is True
    dec1 = json.loads((tmp_path / "eval" / "d_arch_decision.json").read_text(encoding="utf-8"))
    assert dec1["triggered"] is True
    assert dec1["variants_mounted"] == ["DA-1"]
