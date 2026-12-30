"""Unit tests for V13 Factorized Design-Space Exploration (Stage B cards -> Stage D gated recomposition)."""
from __future__ import annotations

from rsi_mono2esls.engine.dse import recompose_optimal_vectors
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import (
    ApiEndpointSpec,
    BaselineSpec,
    BusinessFlowSpec,
    CandidateUnit,
    CalibrationReport,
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


def _linkding_fixtures(*, has_online_long_route: bool = False):
    endpoints = [
        ApiEndpointSpec(method="GET", path="/api/bookmarks/", estimated_max_duration_s=1.0),
        ApiEndpointSpec(
            method="POST",
            path="/settings/import",
            estimated_max_duration_s=120.0,
            out_of_band_ops=not has_online_long_route,
        ),
    ]
    monolith = MonolithProfile(
        app_id="linkding",
        language="python",
        framework="django",
        database=DatabaseProfile(engine_family="postgresql", engine_version="16.16"),
        endpoints=endpoints,
    )
    workload = WorkloadProfile(
        app_id="linkding",
        categories=[
            RequestCategorySpec(
                category_id="api_list_active",
                weight=0.9,
                endpoints=["/api/bookmarks/"],
                critical_path=True,
            ),
            RequestCategorySpec(
                category_id="create_bookmark",
                weight=0.1,
                endpoints=["/api/bookmarks/"],
                is_write=True,
                is_async=True,
            ),
        ],
        business_flows=[
            BusinessFlowSpec(
                flow_id="save_bookmark",
                outcome_unit="saved_bookmark",
                request_categories=["create_bookmark"],
            )
        ],
    )
    baseline = BaselineSpec(
        instance_type="m7g.large",
        instance_vcpu=2,
        instance_memory_gb=8.0,
        db_engine="rds-postgresql",
        db_instance_class="db.m6g.large",
    )
    cal = CalibrationReport(
        slope_u_per_rps=0.5,
        intercept_u_pct=0.0,
        r_max_rps=159.939,
        load_points_rps={"L1": 16.0, "L4": 135.948},
        steady_slos_by_point={"L4": []},
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.2787,
    )
    decomp = DecompositionPlan(
        units=[
            CandidateUnit(
                unit_id="core-api",
                roles=["online-api"],
                routes=["/api/bookmarks/"],
                tables=["bookmark"],
            ),
            CandidateUnit(
                unit_id="snapshot-worker",
                roles=["async-worker"],
                routes=[],
                tables=["bookmark_asset"],
            ),
        ]
    )
    plan = MigrationPlan(
        app_id="linkding",
        selected_scenario="bursty",
        entry=EntryTopologyPlan(
            entry_kind="alb_front",
            nat_gateway_enabled=True,
            auth_carrier="embedded_jwt_verifier",
            seed_ids=["SEED-ENTRY-01"],
            rationale="Initial v0 entry using SEED-ENTRY-01.",
        ),
        selected_units={
            "core-api": UnitOptionCandidate(
                option_id="O-fargate-core",
                compute="ecs_fargate",
                routing="alb_target",
                seed_ids=["SEED-COMP-21"],
                rationale="Core web container per SEED-COMP-21.",
            ),
            "snapshot-worker": UnitOptionCandidate(
                option_id="O-fargate-worker",
                compute="ecs_fargate",
                routing="no_external_route",
                seed_ids=["SEED-COMP-21"],
                rationale="Isolated worker per SEED-COMP-21.",
            ),
        },
        edges=[DependencyEdge(caller="core-api", callee="snapshot-worker", interaction="sqs")],
        cost_preview=CostStructurePreview(
            f_m_hourly_usd=0.2787,
            f_n_hourly_usd=0.40248,
            v_n_per_req_est_usd=1e-6,
            predicted_advantage_regime="none_warning",
        ),
    )
    ds = DesignSpaceTable(
        app_id="linkding",
        options=[
            DesignSpaceOption(
                option_id="entry-alb",
                axis="entry",
                summary="Single Public ALB",
                is_baseline_v0=True,
                expected_f_n_delta_hourly_usd=0.0,
                seed_ids=["SEED-ENTRY-01"],
                overrides={"entry_kind": "alb_front"},
            ),
            DesignSpaceOption(
                option_id="entry-http-api",
                axis="entry",
                summary="API Gateway HTTP API ($1/M req, $0 idle floor)",
                expected_f_n_delta_hourly_usd=-0.0225,
                seed_ids=["SEED-ENTRY-01", "SEED-ENTRY-02"],
                overrides={"entry_kind": "apigw_http_front", "auth_carrier": "embedded_jwt_verifier"},
            ),
            DesignSpaceOption(
                option_id="compute-separate-2c8g",
                axis="compute",
                summary="Two separate 2c8g Fargate tasks",
                is_baseline_v0=True,
                expected_f_n_delta_hourly_usd=0.0,
                seed_ids=["SEED-COMP-21"],
                overrides={},
            ),
            DesignSpaceOption(
                option_id="compute-coalesced-2c4g",
                axis="compute",
                summary="Coalesced core-api + sidecar on 2c4g ARM64",
                expected_f_n_delta_hourly_usd=-0.10748,
                seed_ids=["SEED-COMP-21", "SEED-TUNE-21"],
                overrides={"service_group": "core-api", "task_memory_mib": 4096},
            ),
            DesignSpaceOption(
                option_id="net-nat-internal-alb",
                axis="network",
                summary="NAT Gateway + Internal ALB",
                is_baseline_v0=True,
                expected_f_n_delta_hourly_usd=0.0,
                seed_ids=["SEED-ENTRY-09"],
                overrides={"nat_gateway_enabled": True},
            ),
            DesignSpaceOption(
                option_id="net-no-nat-cloudmap",
                axis="network",
                summary="No NAT + Cloud Map + 1-AZ SQS VPCE",
                expected_f_n_delta_hourly_usd=-0.05982,
                seed_ids=["SEED-ENTRY-15", "SEED-ENTRY-16"],
                overrides={"nat_gateway_enabled": False, "internal_discovery": "cloud_map"},
            ),
            DesignSpaceOption(
                option_id="db-asv2",
                axis="data_layer",
                summary="Aurora PostgreSQL Serverless v2 (0.5-4 ACU)",
                is_baseline_v0=True,
                applicable_regime="idle_bursty",
                expected_f_n_delta_hourly_usd=-0.111,
                seed_ids=["SEED-DATA-15", "SEED-TUNE-19"],
                overrides={"db_mode": "aurora_serverless_v2"},
            ),
            DesignSpaceOption(
                option_id="db-fixed-m6g",
                axis="data_layer",
                summary="Fixed RDS db.m6g.large ($0.171/h)",
                applicable_regime="steady_high",
                expected_f_n_delta_hourly_usd=0.0,
                seed_ids=["SEED-DATA-01", "SEED-TUNE-19"],
                overrides={"db_mode": "rds_postgresql", "hourly_usd": 0.171},
            ),
            DesignSpaceOption(
                option_id="async-standalone-lambda",
                axis="async",
                summary="Standalone VPC Lambda consumer",
                is_baseline_v0=True,
                expected_f_n_delta_hourly_usd=0.0,
                seed_ids=["SEED-INTER-16"],
                overrides={"async_mode": "standalone_vpc_lambda"},
            ),
            DesignSpaceOption(
                option_id="async-in-task-sidecar",
                axis="async",
                summary="In-task SQS consumer (drops Lambda & VPCE)",
                expected_f_n_delta_hourly_usd=-0.01,
                requires=["compute-coalesced-2c4g"],
                seed_ids=["SEED-COMP-21", "SEED-ENTRY-16"],
                overrides={"async_mode": "in_task_sidecar_consumer", "service_group": "core-api"},
            ),
        ],
    )
    v0 = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="init",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="archive_transition",
        bottleneck_p99_ms=1616.4,
        target_unit_outcome_cost_usd=1.1e-5,
        fixed_hourly_cost_usd=0.17218,
        diagnostic_point="L4",
        component_attribution={
            "data_layer_mode": "aurora_serverless_v2",
            "aurora_acu_mean": 2.89,
            "ecs_mem_peak_pct": 15.7,
            "ecs_cpu_peak_pct": 59.1,
        },
    )
    return monolith, workload, baseline, cal, decomp, plan, ds, v0


def test_v13_dse_recomposes_burst_and_steady_full_vectors() -> None:
    reg = SeedRegistry.load()
    monolith, workload, baseline, cal, decomp, plan, ds, v0 = _linkding_fixtures()
    res = recompose_optimal_vectors(ds, v0, plan, monolith, workload, baseline, cal, decomp, reg)
    assert [c.variant_id for c in res.composed_candidates] == ["DA-DSE-BURST", "DA-DSE-STEADY"]

    burst = res.composed_candidates[0].replacement_summary["selected_options_by_axis"]
    steady = res.composed_candidates[1].replacement_summary["selected_options_by_axis"]

    # Burst picks ALL 5 optimal idle/bursty levers at once (not limited to A+B!)
    assert burst == {
        "entry": "entry-http-api",
        "compute": "compute-coalesced-2c4g",
        "network": "net-no-nat-cloudmap",
        "data_layer": "db-asv2",
        "async": "async-in-task-sidecar",
    }
    # Steady flips data_layer BACK to fixed db.m6g.large because measured Aurora L4 = 2.89 ACU ($0.347/h > $0.171/h)!
    assert steady == {
        "entry": "entry-http-api",
        "compute": "compute-coalesced-2c4g",
        "network": "net-no-nat-cloudmap",
        "data_layer": "db-fixed-m6g",
        "async": "async-in-task-sidecar",
    }
    assert res.composed_candidates[0].replacement_summary["b_gates_passed"] is True
    assert res.composed_candidates[1].replacement_summary["b_gates_passed"] is True


def test_v13_dse_repairs_entry_when_online_long_route_blocks_http_api() -> None:
    reg = SeedRegistry.load()
    monolith, workload, baseline, cal, decomp, plan, ds, v0 = _linkding_fixtures(has_online_long_route=True)
    res = recompose_optimal_vectors(ds, v0, plan, monolith, workload, baseline, cal, decomp, reg)
    burst = res.composed_candidates[0].replacement_summary["selected_options_by_axis"]
    assert burst["entry"] == "entry-alb"
    assert burst["compute"] == "compute-coalesced-2c4g"
    assert burst["network"] == "net-no-nat-cloudmap"


def test_v13_dse_blocks_no_nat_when_fixed_egress_ip_required() -> None:
    reg = SeedRegistry.load()
    monolith, workload, baseline, cal, decomp, plan, ds, v0 = _linkding_fixtures()
    res = recompose_optimal_vectors(
        ds, v0, plan, monolith, workload, baseline, cal, decomp, reg, requires_fixed_egress_ip=True
    )
    burst = res.composed_candidates[0].replacement_summary["selected_options_by_axis"]
    assert burst["network"] == "net-nat-internal-alb"


def test_v13_1_check_b4_requires_valid_5_axis_design_space(tmp_path) -> None:
    import json
    from rsi_mono2esls.coord.checks import check_b4_migration_plan

    storage = tmp_path / "storage"
    storage.mkdir()
    monolith, workload, baseline, cal, decomp, plan, ds, _ = _linkding_fixtures()
    (storage / "monolith_profile.json").write_text(monolith.model_dump_json(), encoding="utf-8")
    (storage / "workload_profile.json").write_text(workload.model_dump_json(), encoding="utf-8")
    (storage / "baseline_spec.json").write_text(baseline.model_dump_json(), encoding="utf-8")
    (storage / "calibration_report.json").write_text(cal.model_dump_json(), encoding="utf-8")
    (storage / "b1_units.json").write_text(decomp.model_dump_json(), encoding="utf-8")
    (storage / "migration_plan.json").write_text(plan.model_dump_json(), encoding="utf-8")

    # Missing design_space.json -> hard fail
    res_miss = check_b4_migration_plan(tmp_path)
    assert res_miss.ok is False
    assert "design_space.json" in res_miss.summary

    # Missing axis -> hard fail
    partial = DesignSpaceTable(app_id="linkding", options=[o for o in ds.options if o.axis != "network"])
    (storage / "design_space.json").write_text(partial.model_dump_json(), encoding="utf-8")
    res_ax = check_b4_migration_plan(tmp_path)
    assert res_ax.ok is False
    assert "network" in res_ax.summary

    # Full valid 5-axis design_space.json -> PASS
    (storage / "design_space.json").write_text(ds.model_dump_json(), encoding="utf-8")
    res_ok = check_b4_migration_plan(tmp_path)
    assert res_ok.ok is True
    assert "5 axes" in res_ok.summary


def test_v13_1_cdk_compliance_two_tier_fairness_contract() -> None:
    from rsi_mono2esls.aws_ops.cdk_runner import check_cfn_template_compliance

    _, _, baseline, _, _, _, _, _ = _linkding_fixtures()
    tpl_fast = {
        "Resources": {
            "ScalePolicy": {
                "Type": "AWS::ApplicationAutoScaling::ScalingPolicy",
                "Properties": {
                    "TargetTrackingScalingPolicyConfiguration": {
                        "TargetValue": 40.0,
                        "PredefinedMetricSpecification": {"PredefinedMetricType": "ECSServiceAverageCPUUtilization"},
                    }
                },
            }
        }
    }
    # v0 locked -> rejects 40% CPU TT
    v0_res = check_cfn_template_compliance(tpl_fast, baseline, allow_h5_db_replacement=False, allow_fast_scaling=False)
    assert v0_res["passed"] is False
    assert v0_res["scaling_mode"] == "q1_6_locked_70pct"

    # D stage unlocked -> allows fast scaling & labels mode
    d_res = check_cfn_template_compliance(tpl_fast, baseline, allow_h5_db_replacement=True, allow_fast_scaling=True)
    assert d_res["passed"] is True
    assert d_res["scaling_mode"] == "fast_scaling_unlocked"

    # Red lines (no db.t*, no MultiAZ) stay enforced even when H5 DB replacement is True!
    tpl_bad_db = {
        "Resources": {
            "Db": {
                "Type": "AWS::RDS::DBInstance",
                "Properties": {"DBInstanceClass": "db.t4g.small", "MultiAZ": True},
            }
        }
    }
    bad_res = check_cfn_template_compliance(tpl_bad_db, baseline, allow_h5_db_replacement=True, allow_fast_scaling=True)
    assert bad_res["passed"] is False
    assert any("db.t4g.small" in v for v in bad_res["violations"])
    assert any("MultiAZ" in v for v in bad_res["violations"])


def test_v13_1_b4_scope_includes_design_space_json(tmp_path) -> None:
    from pathlib import Path
    import yaml
    from rsi_mono2esls.coord.tools import _check_json_bom_in_scope

    tpl_path = Path(__file__).resolve().parents[1] / "templates" / "hybrid_ae.yaml"
    tpl = yaml.safe_load(tpl_path.read_text(encoding="utf-8"))
    b4 = next(t for t in tpl["tasks"] if t["id"] == "B4")
    assert "storage/design_space.json" in b4["scope"]

    ds_file = tmp_path / "storage" / "design_space.json"
    ds_file.parent.mkdir(parents=True)
    ds_file.write_bytes(b"\xef\xbb\xbf{}")
    assert "storage/design_space.json" in _check_json_bom_in_scope(tmp_path, "B4")


