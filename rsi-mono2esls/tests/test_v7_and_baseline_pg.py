"""Regression tests for B-OPT-3, V6-OPT-3, V7-OPT-1..3, and RDS/Aurora/runtime baseline CDK template."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from rsi_mono2esls.aws_ops.baseline_cdk_template import generate_baseline_cdk_project
from rsi_mono2esls.coord.checks import CheckResult
from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.coord.template import TaskSpec
from rsi_mono2esls.cost.inflection import select_fair_winner_and_ablation
from rsi_mono2esls.engine.b4_validator import (
    ensure_http_fallback_candidate,
    ensure_scale_to_zero_db_candidate,
    validate_b4_global_consistency,
)
from rsi_mono2esls.engine.hard_gate import evaluate_entry_topology
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.metrics.calibration import check_fixture_skew
from rsi_mono2esls.schemas import (
    ApiEndpointSpec,
    BaselineSpec,
    BusinessFlowSpec,
    CalibrationReport,
    CandidateUnit,
    CategoryMetricResult,
    DatabaseProfile,
    DecompositionPlan,
    DiagnosticEvalReport,
    EntryTopologyPlan,
    MigrationPlan,
    MonolithProfile,
    RequestCategorySpec,
    UnitOptionCandidate,
    WorkloadProfile,
)


def _sample_fixtures():
    mono = MonolithProfile(
        app_id="demo-pg",
        language="nodejs",
        auth_mechanism="stateless_jwt",
        endpoints=[
            ApiEndpointSpec(method="GET", path="/api/items", estimated_max_duration_s=1.0),
            ApiEndpointSpec(
                method="GET",
                path="/rest/api/loader/load",
                estimated_max_duration_s=600.0,
                out_of_band_ops=True,
            ),
        ],
        database=DatabaseProfile(engine_family="postgresql", tables=["items"]),
    )
    workload = WorkloadProfile(
        app_id="demo-pg",
        mix_source="synthesized_core_flow",
        business_outcome_unit="req",
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="req", request_categories=["read"])],
        categories=[RequestCategorySpec(category_id="read", endpoints=["/api/items"], weight=1.0)],
    )
    baseline = BaselineSpec(db_engine="rds-postgresql", db_instance_class="db.m6g.large")
    cal = CalibrationReport(
        bottleneck_resource="cpu",
        memory_headroom_ok=True,
        min_observed_memory_headroom=0.7,
        db_saturated_early=False,
        slope_u_per_rps=0.5,
        intercept_u_pct=1.0,
        r_squared=0.99,
        r_max_rps=100.0,
        load_points_rps={"L4": 70.0},
        steady_slos_by_point={},
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.275,
    )
    unit = CandidateUnit(
        unit_id="u_api",
        name="API",
        roles=["online-api"],
        routes=["/api/items"],
        tables=["items"],
        granularity="migrate_whole",
    )
    decomp = DecompositionPlan(units=[unit])
    opt = UnitOptionCandidate(
        option_id="o1",
        extract=True,
        compute="lambda_event",
        routing="apigw_integration",
        seed_ids=["SEED-COMP-02", "SEED-ENTRY-01"],
        rationale="Per SEED-COMP-02 and SEED-ENTRY-01.",
    )
    return mono, workload, baseline, cal, decomp, opt


def test_b_opt_3_and_v7_opt_2_auto_fallbacks() -> None:
    mono, workload, baseline, cal, decomp, opt = _sample_fixtures()
    reg = SeedRegistry.load()
    entry_rest = EntryTopologyPlan(
        entry_kind="apigw_rest_front",
        auth_carrier="gateway_authorizer",
        seed_ids=["SEED-ENTRY-01"],
        rationale="Only HS256 authorizer TTL and custom 401 envelope (SEED-ENTRY-01).",
    )
    plan = MigrationPlan(
        app_id="demo-pg",
        selected_scenario="bursty",
        entry=entry_rest,
        selected_units={"u_api": opt},
        cost_preview={
            "f_m_hourly_usd": 0.275,
            "f_n_hourly_usd": 0.171,
            "v_n_per_req_est_usd": 1e-6,
            "predicted_advantage_regime": "low_and_bursty",
        },
    )
    res = validate_b4_global_consistency(mono, workload, baseline, cal, decomp, plan, reg)
    assert any("[B-OPT-3]" in w for w in res.soft_warnings)
    assert any("[V7-OPT-2]" in w for w in res.soft_warnings)
    ids = [c.variant_id for c in plan.d_arch_candidates]
    assert "DA-ENTRY-HTTP-AUTO" in ids
    assert "DA-H5-DDB-AUTO" in ids

    # Idempotent
    ensure_http_fallback_candidate(plan)
    assert res.computed_cost_preview is not None
    ensure_scale_to_zero_db_candidate(mono, plan, res.computed_cost_preview)
    assert [c.variant_id for c in plan.d_arch_candidates].count("DA-ENTRY-HTTP-AUTO") == 1
    assert [c.variant_id for c in plan.d_arch_candidates].count("DA-H5-DDB-AUTO") == 1

    # Explicit WAF requirement suppresses B-OPT-3 warning
    plan_waf = plan.model_copy(
        update={
            "entry": entry_rest.model_copy(update={"rationale": "Requires AWS WAF v2 (SEED-ENTRY-01)."}),
            "d_arch_candidates": [],
        }
    )
    res_waf = validate_b4_global_consistency(mono, workload, baseline, cal, decomp, plan_waf, reg)
    assert not any("[B-OPT-3]" in w for w in res_waf.soft_warnings)


def test_v7_opt_1_out_of_band_long_route() -> None:
    mono, workload, _baseline, _cal, decomp, opt = _sample_fixtures()
    entry_http = EntryTopologyPlan(
        entry_kind="apigw_http_front",
        auth_carrier="embedded_jwt_verifier",
        seed_ids=["SEED-ENTRY-01"],
        rationale="SEED-ENTRY-01",
    )
    ok = evaluate_entry_topology(mono, workload, entry_http, {"u_api": decomp.units[0]}, {"u_api": opt})
    assert ok.passed, ok.violations

    mono_online_long = mono.model_copy(
        update={
            "endpoints": [
                ApiEndpointSpec(method="GET", path="/api/slow", estimated_max_duration_s=45.0, out_of_band_ops=False)
            ]
        }
    )
    blocked = evaluate_entry_topology(mono_online_long, workload, entry_http, {"u_api": decomp.units[0]}, {"u_api": opt})
    assert not blocked.passed
    assert any("线上同步 HTTP 请求" in v for v in blocked.violations)


def test_v6_opt_3_c3_scope_and_non_functional_retry() -> None:
    yml_path = Path(__file__).resolve().parents[1] / "templates" / "hybrid_ae.yaml"
    yml = yaml.safe_load(yml_path.read_text(encoding="utf-8"))
    c3 = next(t for t in yml["tasks"] if t["id"] == "C3_v0")
    assert "ledger/**" in c3["scope"]

    flow = HybridMigrationFlow(allow_h5_db_replacement=True)
    assert flow.allow_h5_db_replacement is True
    spec = TaskSpec(
        id="C3_V-TEST",
        runner="agent",
        role="rsi-benchmarker",
        stage="C3",
        variant="V-TEST",
        deps=("C2_V-TEST",),
        scope=("ledger/**",),
        check=("check_c3_functional",),
    )
    assert flow.on_task_failed(spec, [CheckResult("write_scope", False, "out of scope")], None) is False  # type: ignore[arg-type]


def test_v7_opt_3_skew_and_multi_regime() -> None:
    skew = check_fixture_skew(
        [
            {"customer_id": "hot", "response_bytes": 616000},
            {"customer_id": "hot", "response_bytes": 616000},
            {"customer_id": "hot", "response_bytes": 616000},
            {"customer_id": "hot", "response_bytes": 616000},
            {"customer_id": "hot", "response_bytes": 616000},
            {"customer_id": "hot", "response_bytes": 616000},
            {"customer_id": "u2", "response_bytes": 1000},
            {"customer_id": "u3", "response_bytes": 1000},
        ]
    )
    assert skew["skewed"] and len(skew["warnings"]) == 2

    r_v0 = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=True,
        bottleneck_category="read",
        bottleneck_p99_ms=40.0,
        target_unit_outcome_cost_usd=0.00010,
        fixed_hourly_cost_usd=0.28,
        points={
            "L4": [
                CategoryMetricResult(
                    category_id="read",
                    p50_ms=10,
                    p95_ms=20,
                    p99_ms=40,
                    error_rate=0,
                    throughput_rps=100,
                    slo_passed=True,
                    slo_ratio=0.5,
                )
            ]
        },
    )
    r_v1 = r_v0.model_copy(
        update={"variant_id": "v1", "target_unit_outcome_cost_usd": 0.00015, "fixed_hourly_cost_usd": 0.02}
    )
    win = select_fair_winner_and_ablation({"v0": r_v0, "v1": r_v1})
    assert win["lowest_f_n_variant"] == "v1"
    assert win["f_n_spread_warning"] is not None
    assert "v1" in win["multi_regime_summary"]


def test_baseline_cdk_template_rds_aurora_and_runtimes(tmp_path: Path) -> None:
    r_node = generate_baseline_cdk_project(
        tmp_path / "kutt",
        BaselineSpec(db_engine="rds-postgresql", db_instance_class="db.m6g.large"),
        run_tag="kutt-test",
        app_id="kutt",
        app_port=3000,
        health_path="/api/v2/health",
        start_cmd="npm start",
        runtime="nodejs",
        runtime_version="22",
        postgres_mode="rds",
        db_name="kutt",
        pre_start_cmd="npm run migrate",
    )
    assert r_node["postgres_mode"] == "rds" and r_node["runtime_version"] == "22"
    ts = (tmp_path / "kutt" / "lib" / "baseline-stack.ts").read_text(encoding="utf-8")
    assert "multiAz: false" in ts and "publiclyAccessible: false" in ts
    assert "secretsmanager get-secret-value" in ts

    r_py = generate_baseline_cdk_project(
        tmp_path / "linkding",
        BaselineSpec(db_engine="aurora-postgresql", db_instance_class="db.r6g.large"),
        run_tag="ld-test",
        app_id="linkding",
        app_port=9090,
        health_path="/health",
        start_cmd="gunicorn bookmarks.wsgi:application --bind 0.0.0.0:9090",
        runtime="python",
        runtime_version="3.12",
        use_venv=True,
        system_packages=["libcurl-devel", "gcc"],
        postgres_mode="aurora",
        db_name="linkding",
        pre_start_cmd="python manage.py migrate --noinput",
    )
    cdk = json.loads((tmp_path / "linkding" / "cdk.json").read_text(encoding="utf-8"))
    assert r_py["postgres_mode"] == "aurora"
    assert cdk["context"]["useVenv"] is True
    assert cdk["context"]["runtimeVersion"] == "3.12"
