"""Unit tests for V13.2 B-E pipeline upgrades."""
from __future__ import annotations

from rsi_mono2esls.cost.calculator import compute_hourly_cost_from_usage
from rsi_mono2esls.cost.inflection import select_fair_winner_and_ablation
from rsi_mono2esls.engine.b4_validator import estimate_first_order_cost
from rsi_mono2esls.engine.dse import recompose_optimal_vectors
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import (
    ApiEndpointSpec,
    BaselineSpec,
    BusinessFlowSpec,
    CalibrationReport,
    CandidateUnit,
    CategoryMetricResult,
    CostStructurePreview,
    DatabaseProfile,
    DecompositionPlan,
    DependencyEdge,
    DesignSpaceOption,
    DesignSpaceTable,
    DiagnosticEvalReport,
    EntryTopologyPlan,
    MigrationPlan,
    MonolithProfile,
    RequestCategorySpec,
    UnitOptionCandidate,
    WorkloadProfile,
)


def _base_fixtures():
    mono = MonolithProfile(
        app_id="testapp",
        language="nodejs",
        framework="express",
        database=DatabaseProfile(engine_family="postgresql", engine_version="16.4"),
        endpoints=[ApiEndpointSpec(method="GET", path="/api/links", estimated_max_duration_s=1.0)],
    )
    wl = WorkloadProfile(
        app_id="testapp",
        categories=[
            RequestCategorySpec(category_id="list_links", weight=0.7, endpoints=["/api/links"], critical_path=True),
            RequestCategorySpec(category_id="create_link", weight=0.3, endpoints=["/api/links"], is_write=True),
        ],
        business_flows=[
            BusinessFlowSpec(flow_id="links", outcome_unit="link", request_categories=["create_link"])
        ],
    )
    base = BaselineSpec(
        instance_type="m7g.large", instance_vcpu=2, instance_memory_gb=8.0, db_instance_class="db.m6g.large"
    )
    cal = CalibrationReport(
        slope_u_per_rps=0.5,
        intercept_u_pct=0.0,
        r_max_rps=120.0,
        load_points_rps={"L1": 12.0, "L4": 100.0},
        steady_slos_by_point={"L4": []},
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.278,
    )
    decomp = DecompositionPlan(
        units=[
            CandidateUnit(
                unit_id="u-api",
                roles=["online-api"],
                routes=["/api/links"],
                tables=["links"],
                periodic_jobs=["purge_expired_every_5m"],
                polling_loops=["huey_sqlite_poll"],
            ),
            CandidateUnit(
                unit_id="u-worker",
                roles=["async-worker"],
                routes=[],
                tables=["visits"],
            ),
        ]
    )
    plan = MigrationPlan(
        app_id="testapp",
        selected_scenario="bursty",
        entry=EntryTopologyPlan(
            entry_kind="apigw_http_front",
            nat_gateway_enabled=False,
            auth_carrier="embedded_jwt_verifier",
            seed_ids=["SEED-ENTRY-01"],
            rationale="Entry per SEED-ENTRY-01.",
        ),
        selected_units={
            "u-api": UnitOptionCandidate(
                option_id="O1",
                compute="lambda_web",
                routing="apigw_integration",
                seed_ids=["SEED-COMP-02"],
                rationale="API per SEED-COMP-02.",
            ),
            "u-worker": UnitOptionCandidate(
                option_id="O2",
                compute="lambda_event",
                routing="no_external_route",
                seed_ids=["SEED-COMP-04"],
                rationale="Worker per SEED-COMP-04.",
            ),
        },
        edges=[DependencyEdge(caller="u-api", callee="u-worker", interaction="sqs")],
        cost_preview=CostStructurePreview(
            f_m_hourly_usd=0.278,
            f_n_hourly_usd=0.237,
            v_n_per_req_est_usd=1e-6,
            predicted_advantage_regime="low_and_bursty",
        ),
    )
    return mono, wl, base, cal, decomp, plan


def test_v13_2_aurora_storage_io_standard_vs_io_optimized() -> None:
    std = compute_hourly_cost_from_usage(
        {"aurora_acu_hours": 2.0, "aurora_io_requests": 5_000_000, "aurora_io_mode": "standard"},
        window_seconds=3600.0,
    )
    # 2 * 0.12 + 5 * 0.20 = 0.24 + 1.00 = 1.24
    assert abs(std.managed_db_hourly_usd - 1.24) < 1e-6

    io_opt = compute_hourly_cost_from_usage(
        {"aurora_acu_hours": 2.0, "aurora_io_requests": 5_000_000, "aurora_io_mode": "io_optimized"},
        window_seconds=3600.0,
    )
    # 2 * 0.156 = 0.312 (no per-IO fee!)
    assert abs(io_opt.managed_db_hourly_usd - 0.312) < 1e-6


def test_v13_2_b4_vn_includes_ddb_gsi_and_heavy_lambda() -> None:
    mono, wl, base, cal, decomp, plan = _base_fixtures()
    # Baseline Postgres + light Lambda
    prev_pg = estimate_first_order_cost(base, cal, plan, workload=wl, decomposition=decomp, monolith=mono)

    # Primary DDB + heavy/cpu_intensive Lambda
    mono_ddb = mono.model_copy(update={"database": DatabaseProfile(engine_family="dynamodb")})
    decomp_heavy = DecompositionPlan(
        units=[
            decomp.units[0].model_copy(update={"cpu_intensive": True}),
            decomp.units[1],
        ]
    )
    prev_ddb = estimate_first_order_cost(base, cal, plan, workload=wl, decomposition=decomp_heavy, monolith=mono_ddb)

    assert prev_ddb.v_n_per_req_est_usd > prev_pg.v_n_per_req_est_usd * 1.8


def test_v13_2_dse_joint_enum_picks_synergistic_pair_and_respects_vn_slope() -> None:
    mono, wl, base, cal, decomp, plan = _base_fixtures()
    reg = SeedRegistry.load()
    ds = DesignSpaceTable(
        app_id="testapp",
        options=[
            DesignSpaceOption(
                option_id="entry-v0", axis="entry", summary="HTTP API", is_baseline_v0=True, seed_ids=["SEED-ENTRY-01"]
            ),
            DesignSpaceOption(
                option_id="comp-v0", axis="compute", summary="All Lambda", is_baseline_v0=True, seed_ids=["SEED-COMP-02"]
            ),
            DesignSpaceOption(
                option_id="comp-fargate",
                axis="compute",
                summary="Coalesced Fargate",
                expected_f_n_delta_hourly_usd=0.0095,
                conflicts_with=["comp-v0"],
                shared_delta_group="drop_proxy",
                shared_delta_hourly_usd=-0.030,
                seed_ids=["SEED-COMP-21"],
                overrides={"compute": "ecs_fargate", "service_group": "core-api", "drop_rds_proxy": True},
            ),
            DesignSpaceOption(
                option_id="comp-mem-rightsize",
                axis="compute",
                summary="Fargate 4GiB right-size",
                expected_f_n_delta_hourly_usd=-0.0047,
                conflicts_with=["comp-v0", "comp-fargate"],
                seed_ids=["SEED-TUNE-21"],
                overrides={"compute": "ecs_fargate", "service_group": "core-api", "task_memory_mib": 4096},
            ),
            DesignSpaceOption(
                option_id="net-v0", axis="network", summary="No NAT", is_baseline_v0=True, seed_ids=["SEED-ENTRY-16"]
            ),
            DesignSpaceOption(
                option_id="db-v0", axis="data_layer", summary="Fixed RDS", is_baseline_v0=True, seed_ids=["SEED-DATA-01"]
            ),
            # Low floor (-$0.17/h) BUT high per-request slope (+$1e-6/req -> +$0.36/h at L4=100rps!)
            DesignSpaceOption(
                option_id="db-ddb-high-slope",
                axis="data_layer",
                summary="DDB high slope",
                applicable_regime="all",
                expected_f_n_delta_hourly_usd=-0.17,
                expected_v_n_delta_per_req_usd=1.0e-6,
                conflicts_with=["db-v0"],
                seed_ids=["SEED-DATA-02"],
                overrides={"db_mode": "dynamodb"},
            ),
            DesignSpaceOption(
                option_id="async-v0", axis="async", summary="SQS ESM", is_baseline_v0=True, seed_ids=["SEED-INTER-16"]
            ),
            DesignSpaceOption(
                option_id="async-sidecar",
                axis="async",
                summary="In-task sidecar",
                expected_f_n_delta_hourly_usd=-0.036,
                requires=["comp-fargate"],
                conflicts_with=["async-v0"],
                seed_ids=["SEED-COMP-21"],
                overrides={"async_mode": "in_task_sidecar_consumer", "service_group": "core-api"},
            ),
        ],
    )
    v0 = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=True,
        bottleneck_category="list_links",
        bottleneck_p99_ms=120.0,
        target_unit_outcome_cost_usd=1.0e-5,
        fixed_hourly_cost_usd=0.237,
        diagnostic_point="L4",
        points={
            "L4": [
                CategoryMetricResult(
                    category_id="list_links",
                    p50_ms=30.0,
                    p95_ms=80.0,
                    p99_ms=120.0,
                    p99_warm_ms=95.0,
                    cold_start_rate=0.05,
                    error_rate=0.0,
                    throughput_rps=100.0,
                )
            ]
        },
    )
    res = recompose_optimal_vectors(ds, v0, plan, mono, wl, base, cal, decomp, reg, target_scenario="bursty")
    by_vid = {c.variant_id: c for c in res.composed_candidates}

    # target_scenario='bursty' orders DA-DSE-BURST first
    assert res.composed_candidates[0].variant_id == "DA-DSE-BURST"

    # Under idle_bursty (avg ~12.3 rps -> DDB slope only +$0.044/h < $0.17/h floor saving), DDB wins!
    burst_vec = by_vid["DA-DSE-BURST"].replacement_summary["selected_options_by_axis"]
    assert burst_vec["data_layer"] == "db-ddb-high-slope"
    # Joint enumeration picks synergistic pair (comp-fargate + async-sidecar = -$0.0265/h)
    # over greedy comp-mem-rightsize alone (-$0.0047/h)!
    assert burst_vec["compute"] == "comp-fargate"
    assert burst_vec["async"] == "async-sidecar"

    # Under steady_high (L4=100 rps -> DDB slope +$0.36/h > $0.17/h floor saving), fixed RDS wins!
    steady_vec = by_vid["DA-DSE-STEADY"].replacement_summary["selected_options_by_axis"]
    assert steady_vec["data_layer"] == "db-v0"
    assert steady_vec["compute"] == "comp-fargate"
    assert steady_vec["async"] == "async-sidecar"

    # Expanded v0-tuned telemetry captured
    assert res.telemetry["bottleneck_category"] == "list_links"
    assert res.telemetry["bottleneck_cold_start_rate"] == 0.05
    assert res.telemetry["bottleneck_p99_warm_ms"] == 95.0


def test_v13_2_select_winner_aligns_monthly_cost_to_target_scenario() -> None:
    _, _, _, cal, _, _ = _base_fixtures()
    # At L4 = 100 rps (360k req/h):
    # - Serverless: F=$0.05/h, v=$2e-6/req -> L4 total=$0.77/h (unit=$2.139e-6)
    # - Container:  F=$0.25/h, v=$0.5e-6/req -> L4 total=$0.43/h (unit=$1.194e-6)
    # Under steady (730h @ L4): Container ($313.90/mo) beats Serverless ($562.10/mo).
    # Under bursty (730h floor + 90h @ L4): Serverless ($101.30/mo) crushes Container ($198.70/mo)!
    r_sls = DiagnosticEvalReport(
        variant_id="sls",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=True,
        bottleneck_category="list_links",
        bottleneck_p99_ms=100.0,
        target_unit_outcome_cost_usd=0.77 / 360_000.0,
        fixed_hourly_cost_usd=0.05,
    )
    r_ctr = DiagnosticEvalReport(
        variant_id="ctr",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=True,
        bottleneck_category="list_links",
        bottleneck_p99_ms=100.0,
        target_unit_outcome_cost_usd=0.43 / 360_000.0,
        fixed_hourly_cost_usd=0.25,
    )

    win_steady = select_fair_winner_and_ablation(
        {"sls": r_sls, "ctr": r_ctr}, target_scenario="steady", calibration=cal
    )
    assert win_steady["winner_variant_id"] == "ctr"
    assert win_steady["selection_objective"] == "monthly_cost:constant_24x7"

    win_bursty = select_fair_winner_and_ablation(
        {"sls": r_sls, "ctr": r_ctr}, target_scenario="bursty", calibration=cal
    )
    assert win_bursty["winner_variant_id"] == "sls"
    assert win_bursty["selection_objective"] == "monthly_cost:burst_daily"
    assert "burst_daily" in win_bursty["monthly_cost_by_variant"]["sls"]
    assert "constant_24x7" in win_bursty["monthly_cost_by_variant"]["ctr"]


def test_v13_3_dse_alb_fargate_switches_lambda_web_and_clamps_floor_and_uses_exact_l4_cost() -> None:
    mono, wl, base, cal, decomp, plan = _base_fixtures()
    reg = SeedRegistry.load()
    ds = DesignSpaceTable(
        app_id="testapp",
        options=[
            DesignSpaceOption(
                option_id="entry-v0", axis="entry", summary="HTTP API", is_baseline_v0=True, seed_ids=["SEED-ENTRY-01"]
            ),
            DesignSpaceOption(
                option_id="entry-alb",
                axis="entry",
                summary="ALB front",
                applicable_regime="steady_high",
                expected_f_n_delta_hourly_usd=0.0225,
                expected_v_n_delta_per_req_usd=-1.0e-6,
                requires_any=["comp-fg"],
                conflicts_with=["entry-v0"],
                overrides={"entry_kind": "alb_front", "auth_carrier": "embedded_jwt_verifier"},
                seed_ids=["SEED-ENTRY-11"],
            ),
            DesignSpaceOption(
                option_id="entry-fnurl",
                axis="entry",
                summary="Function URL",
                applicable_regime="idle_bursty",
                expected_f_n_delta_hourly_usd=0.0,
                expected_v_n_delta_per_req_usd=-1.0e-6,
                requires=["comp-v0"],
                conflicts_with=["entry-v0", "entry-alb"],
                overrides={"entry_kind": "web_function_direct", "auth_carrier": "embedded_jwt_verifier"},
                seed_ids=["SEED-ENTRY-01", "SEED-COMP-16"],
            ),
            DesignSpaceOption(
                option_id="comp-v0", axis="compute", summary="All Lambda", is_baseline_v0=True, seed_ids=["SEED-COMP-02"]
            ),
            DesignSpaceOption(
                option_id="comp-fg",
                axis="compute",
                summary="Core-API Fargate",
                applicable_regime="steady_high",
                expected_f_n_delta_hourly_usd=0.079,
                expected_v_n_delta_per_req_usd=-8.0e-7,
                conflicts_with=["comp-v0"],
                overrides={"compute": "ecs_fargate", "service_group": "core-api", "task_memory_mib": 4096},
                seed_ids=["SEED-COMP-21", "SEED-TUNE-21"],
            ),
            DesignSpaceOption(
                option_id="net-v0", axis="network", summary="No NAT", is_baseline_v0=True, seed_ids=["SEED-ENTRY-16"]
            ),
            DesignSpaceOption(
                option_id="db-v0", axis="data_layer", summary="Fixed RDS", is_baseline_v0=True, seed_ids=["SEED-DATA-01"]
            ),
            DesignSpaceOption(
                option_id="db-ddb",
                axis="data_layer",
                summary="DDB overspecified delta",
                applicable_regime="idle_bursty",
                expected_f_n_delta_hourly_usd=-0.25,  # exceeds measured_f_n=0.17374 -> must clamp!
                expected_v_n_delta_per_req_usd=5.6e-7,
                conflicts_with=["db-v0"],
                overrides={"db_mode": "dynamodb"},
                seed_ids=["SEED-DATA-14"],
            ),
            DesignSpaceOption(
                option_id="async-v0", axis="async", summary="SQS ESM", is_baseline_v0=True, seed_ids=["SEED-INTER-16"]
            ),
        ],
    )
    # Outcome unit is only ~50% of RPS, while exact per_point_cost.L4.included_total_hourly_usd is $0.830969/h
    v0 = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=True,
        bottleneck_category="list_links",
        bottleneck_p99_ms=80.0,
        target_unit_outcome_cost_usd=5.19e-6,  # x 360k would wrongly be $1.87/h!
        fixed_hourly_cost_usd=0.17374,
        diagnostic_point="L4",
        component_attribution={
            "per_point_cost": {
                "L4": {
                    "included_total_hourly_usd": 0.830969,
                    "component_hourly_usd": {"api_gateway": 0.313, "database": 0.250, "lambda_event": 0.268},
                }
            }
        },
    )
    res = recompose_optimal_vectors(ds, v0, plan, mono, wl, base, cal, decomp, reg, target_scenario="bursty")
    by_vid = {c.variant_id: c for c in res.composed_candidates}

    # Exact L4 total cost used -> v_n = (0.830969 - 0.17374) / 360000 = 1.826e-6 (NOT ~4.7e-6!)
    assert abs(res.telemetry["measured_v_n_per_req_usd"] - ((0.830969 - 0.17374) / 360_000.0)) < 1e-8
    assert res.telemetry["cost_shares_by_component"]["api_gateway"] > 0.35

    # Burst picks Function URL + DDB, and clamps ΔF_n at -0.17374 (never negative floor!)
    burst = by_vid["DA-DSE-BURST"]
    assert burst.replacement_summary["selected_options_by_axis"]["entry"] == "entry-fnurl"
    assert burst.expected_f_n_delta_hourly_usd == -0.17374

    # Steady switches lambda_web -> ecs_fargate + alb_target and passes Stage B hard gates with 0 rejections!
    steady = by_vid["DA-DSE-STEADY"]
    assert steady.replacement_summary["selected_options_by_axis"]["entry"] == "entry-alb"
    assert steady.replacement_summary["selected_options_by_axis"]["compute"] == "comp-fg"
    assert steady.replacement_summary["rejected_trials_before_accept"] == 0
    # V13.3.1: Variable cost slope clamp prevents new_v_n < 0 (so predicted total >= new fixed floor!)
    assert res.telemetry["measured_v_n_per_req_usd"] + steady.replacement_summary["expected_delta_v_n_per_req_usd"] >= -1e-12
    new_floor = 0.17374 + steady.replacement_summary["expected_delta_f_n_hourly_usd"]
    new_total = 0.830969 + steady.replacement_summary["expected_delta_total_hourly_usd"]
    assert new_total >= new_floor - 1e-4

