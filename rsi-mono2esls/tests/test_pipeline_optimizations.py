"""Comprehensive tests for all 18 pipeline optimizations & bug fixes from docs-workspace/流水线优化计划.md."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from rsi_mono2esls.aws_ops.async_canary import run_async_canary_probe
from rsi_mono2esls.aws_ops.baseline_cdk_template import generate_baseline_cdk_project
from rsi_mono2esls.aws_ops.bench_driver import (
    normalize_cw_1m_cpu_bucket,
    populate_fixture_pool_concurrent,
    run_bench_sweep,
    run_standard_load_point,
)
from rsi_mono2esls.aws_ops.c3_probes import (
    verify_apigw_route_parity,
    verify_h7_auth_isolation,
    verify_zero_runtime_errors,
)
from rsi_mono2esls.aws_ops.cleanup_guard import cleanup_run_s3_buckets, verify_zero_residual_resources
from rsi_mono2esls.aws_ops.d_local_driver import run_deterministic_d_local_round
from rsi_mono2esls.aws_ops.deploy_guard import (
    extract_expected_env_from_cdk_out,
    verify_live_lambda_env_readback,
)
from rsi_mono2esls.aws_ops.in_region_loadgen import (
    merge_shard_category_metrics,
    run_adaptive_steady_load,
    run_event_driven_burst_load,
)
from rsi_mono2esls.coord.dispatcher import Dispatcher
from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.coord.prompts import worker_prompt
from rsi_mono2esls.coord.template import TaskSpec
from rsi_mono2esls.coord.workers import WorkerJob, worker_settings
from rsi_mono2esls.cost.calculator import compute_hourly_cost_from_usage
from rsi_mono2esls.cost.inflection import select_fair_winner_and_ablation
from rsi_mono2esls.engine.b4_validator import estimate_first_order_cost
from rsi_mono2esls.metrics.cloudwatch import parse_lambda_report_lines
from rsi_mono2esls.metrics.k6_parser import classify_dominant_tail_cause, evaluate_k6_categories
from rsi_mono2esls.schemas import (
    AsyncCanarySpec,
    BaselineSpec,
    BusinessFlowSpec,
    CalibrationReport,
    CandidateUnit,
    CategoryMetricResult,
    CategorySloEntry,
    CostStructurePreview,
    DArchCandidateSpec,
    DecompositionPlan,
    DependencyEdge,
    DiagnosticEvalReport,
    EntryTopologyPlan,
    MigrationPlan,
    RequestCategorySpec,
    UnitOptionCandidate,
    WorkloadProfile,
)


def test_d_opt_4_nlb_and_vpce_pricing() -> None:
    res = compute_hourly_cost_from_usage(
        {
            "nlb_hours": 1.0,
            "nlb_lcu_hours": 2.0,
            "vpc_interface_endpoint_az_hours": 3.0,
            "vpc_interface_endpoint_gb": 10.0,
            "loadgen_hours": 0.0,
        },
        window_seconds=3600.0,
    )
    assert res.component_hourly_usd["nlb"] == pytest.approx(0.0225 + 2.0 * 0.006, abs=1e-6)
    assert res.component_hourly_usd["storage_and_network"] == pytest.approx(3.0 * 0.01 + 10.0 * 0.01, abs=1e-6)


def test_e_bug_1_and_2_cleanup_guard_filters_inactive_ecs_and_detects_s3() -> None:
    fake_sess = MagicMock()
    tagging = MagicMock()
    ec2 = MagicMock()
    ecs = MagicMock()
    s3 = MagicMock()

    tagging.get_resources.return_value = {
        "ResourceTagMappingList": [
            {"ResourceARN": "arn:aws:ecs:us-east-1:111111111111:service/rsi-app-v1/rsi-app-v1-catalog"},
            {"ResourceARN": "arn:aws:ecs:us-east-1:111111111111:service/rsi-app-v1/rsi-app-v1-active"},
        ]
    }

    def _desc_svc(cluster: str, services: list[str]) -> dict[str, Any]:
        if services == ["rsi-app-v1-catalog"]:
            return {"services": [{"status": "INACTIVE"}]}
        return {"services": [{"status": "ACTIVE"}]}

    ecs.describe_services.side_effect = _desc_svc
    s3.list_buckets.return_value = {"Buckets": [{"Name": "rsi-demo-run-app-111111111111"}, {"Name": "unrelated"}]}

    fake_sess.client.side_effect = lambda name: {
        "resourcegroupstaggingapi": tagging,
        "ec2": ec2,
        "ecs": ecs,
        "s3": s3,
    }[name]

    verdict = verify_zero_residual_resources("demo-run", boto_session=fake_sess)
    assert verdict["clean"] is False
    # INACTIVE service filtered out; ACTIVE service + leftover S3 bucket retained
    assert len(verdict["residual_resources"]) == 2
    assert any("rsi-app-v1-active" in a for a in verdict["residual_resources"])
    assert "arn:aws:s3:::rsi-demo-run-app-111111111111" in verdict["residual_resources"]

    # Test S3 cleanup helper empties & deletes matching bucket
    s3_res = MagicMock()
    bucket_mock = MagicMock()
    s3_res.Bucket.return_value = bucket_mock
    fake_sess.resource.return_value = s3_res
    s3.get_bucket_tagging.side_effect = Exception("NoSuchTagSet")
    deleted = cleanup_run_s3_buckets("demo-run", boto_session=fake_sess)
    assert deleted == ["rsi-demo-run-app-111111111111"]
    bucket_mock.delete.assert_called_once()


def test_e_bug_3_and_d_opt_5_winner_denominator_and_pareto() -> None:
    v0 = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="order-cancellation",
        bottleneck_p99_ms=136.4,
        target_unit_outcome_cost_usd=3.614e-5,
        outcome_denominator="completed_and_settled_order",
        points={
            "L4": [
                CategoryMetricResult(category_id="catalog", p50_ms=30, p95_ms=50, p99_ms=600, error_rate=0, throughput_rps=70, slo_passed=False, slo_ratio=6.3),
                CategoryMetricResult(category_id="checkout", p50_ms=30, p95_ms=50, p99_ms=100, error_rate=0, throughput_rps=50, slo_passed=True, slo_ratio=0.8),
            ]
        },
    )
    v1 = DiagnosticEvalReport(
        variant_id="v1",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="order-cancellation",
        bottleneck_p99_ms=145.5,
        target_unit_outcome_cost_usd=4.295e-5,
        outcome_denominator="completed_and_settled_order",
        points={
            "L4": [
                CategoryMetricResult(category_id="catalog", p50_ms=10, p95_ms=20, p99_ms=38, error_rate=0, throughput_rps=70, slo_passed=True, slo_ratio=0.4),
                CategoryMetricResult(category_id="checkout", p50_ms=30, p95_ms=50, p99_ms=100, error_rate=0, throughput_rps=50, slo_passed=True, slo_ratio=0.8),
            ]
        },
    )

    # Mismatched denominator triggers hard ValueError (E-BUG-3)
    with pytest.raises(ValueError, match="mismatched outcome denominators"):
        select_fair_winner_and_ablation(
            {"v0": v0, "v1": v1},
            masg_unit_outcome_cost_usd=9.1e-8,
            masg_outcome_denominator="per_arrival",
        )

    weights = {"catalog": 0.5, "checkout": 0.5}
    res_cost = select_fair_winner_and_ablation(
        {"v0": v0, "v1": v1},
        masg_unit_outcome_cost_usd=4.88e-6,
        masg_slo_passed=False,
        masg_outcome_denominator="completed_and_settled_order",
        category_weights=weights,
        pareto_preference="cost_first",
    )
    assert res_cost["winner_variant_id"] == "v0"
    assert res_cost["pareto_tradeoff"] is True
    assert set(res_cost["pareto_frontier_variants"]) == {"v0", "v1"}
    assert res_cost["ablation_2x2_table"][0]["slo_passed"] is False  # Not hardcoded True!

    res_slo = select_fair_winner_and_ablation(
        {"v0": v0, "v1": v1},
        category_weights=weights,
        pareto_preference="slo_first",
    )
    assert res_slo["winner_variant_id"] == "v1"


def test_b_opt_1_d_arch_priority_and_dependency_ordering() -> None:
    cands = [
        DArchCandidateSpec(
            variant_id="v1",
            axis="compute_interaction_entry",
            description="catalog Fargate",
            target_units=["u-product-catalog"],
            replacement_summary={"f_n_delta_hourly_usd": 0.0395},
            source_reason="b2_tied_candidate",
            priority=3,
        ),
        DArchCandidateSpec(
            variant_id="v2",
            axis="compute_interaction_entry",
            description="warehouse Fargate",
            target_units=["u-warehouse-packaging"],
            replacement_summary={"f_n_delta_hourly_usd": 0.0395},
            source_reason="b2_tied_candidate",
            priority=2,
            depends_on_variant="v4",
        ),
        DArchCandidateSpec(
            variant_id="v4",
            axis="h5_data_layer",
            description="sparse GSI replacing Scan",
            target_units=["u-warehouse-packaging"],
            replacement_summary={"f_n_delta_hourly_usd": 0.0},
            source_reason="h5_data_candidate",
            priority=1,
            expected_f_n_delta_hourly_usd=0.0,
        ),
    ]
    v0_tuned = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="warehouse-packaging",
        bottleneck_p99_ms=200.0,
        target_unit_outcome_cost_usd=4.0e-5,
    )
    chosen = HybridMigrationFlow._select_d_arch_candidates(cands, v0_tuned, cost_above_masg=True, max_vars=2)
    assert [c.variant_id for c in chosen] == ["v4", "v2"]


def test_b_opt_2_weighted_async_edges_avoid_10x_overestimate() -> None:
    wl = WorkloadProfile(
        app_id="ecommerce",
        categories=[
            RequestCategorySpec(category_id="browse", endpoints=["GET /products"], weight=0.6, is_write=False, is_async=False),
            RequestCategorySpec(category_id="order", endpoints=["POST /orders"], weight=0.4, is_write=True, is_async=True),
        ],
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="order", request_categories=["order"], outcomes_per_request_mix=0.4)],
    )
    b1 = DecompositionPlan(
        units=[
            CandidateUnit(unit_id="u-browse", roles=["online-api"], routes=["GET /products"]),
            CandidateUnit(unit_id="u-order", roles=["online-api"], routes=["POST /orders"]),
            CandidateUnit(unit_id="u-wh", roles=["async-worker"]),
            CandidateUnit(unit_id="u-pay", roles=["async-worker"]),
        ]
    )
    edges = [
        DependencyEdge(caller="u-order", callee="u-wh", interaction="eventbridge"),
        DependencyEdge(caller="u-order", callee="u-wh", interaction="sqs"),
        DependencyEdge(caller="u-order", callee="u-pay", interaction="eventbridge"),
        DependencyEdge(caller="u-order", callee="u-pay", interaction="sqs"),
        DependencyEdge(caller="u-wh", callee="u-pay", interaction="eventbridge"),
        DependencyEdge(caller="u-wh", callee="u-pay", interaction="sqs"),
    ]
    plan = MigrationPlan(
        app_id="ecommerce",
        selected_scenario="bursty",
        entry=EntryTopologyPlan(entry_kind="apigw_http_front", seed_ids=["SEED-ENTRY-01"], rationale="ok"),
        selected_units={
            "u-browse": UnitOptionCandidate(option_id="o1"),
            "u-order": UnitOptionCandidate(option_id="o2"),
            "u-wh": UnitOptionCandidate(option_id="o3"),
            "u-pay": UnitOptionCandidate(option_id="o4"),
        },
        edges=edges,
        cost_preview=CostStructurePreview(
            f_m_hourly_usd=0.1041, f_n_hourly_usd=0.0, v_n_per_req_est_usd=2e-6, predicted_advantage_regime="low_and_bursty"
        ),
    )
    base = BaselineSpec(db_engine="dynamodb", db_instance_class="on-demand")
    cal = CalibrationReport(
        slope_u_per_rps=0.2,
        intercept_u_pct=2.0,
        r_max_rps=100.0,
        load_points_rps={"L4": 100.0},
        steady_slos_by_point={},
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.1041,
    )
    preview = estimate_first_order_cost(base, cal, plan, workload=wl, decomposition=b1)
    # Weighted v_n (incl. V13.2 DDB RRU/WRU + GSI write amplification + weighted hops) should be ~3.6e-6
    # (still well below old unweighted 1.5e-5!)
    assert preview.v_n_per_req_est_usd < 4.5e-6


def test_d_opt_2_and_1_env_readback_guard_catches_silent_missing_queue_url(tmp_path: Path) -> None:
    cdk_out = tmp_path / "output" / "repo" / "infra" / "cdk.out"
    cdk_out.mkdir(parents=True)
    tpl = {
        "Resources": {
            "DeleteOrderFn": {
                "Type": "AWS::Lambda::Function",
                "Properties": {
                    "FunctionName": "rsi-ecommerce-v0-delete-order",
                    "Environment": {
                        "Variables": {
                            "TABLE_ORDERS_NAME": "orders",
                            "QUEUE_URL_WAREHOUSE": "https://sqs/wh",
                            "QUEUE_URL_PAYMENT": "https://sqs/pay",
                        }
                    },
                },
            }
        }
    }
    (cdk_out / "v0.template.json").write_text(json.dumps(tpl), encoding="utf-8")

    expected = extract_expected_env_from_cdk_out(cdk_out)
    assert "QUEUE_URL_WAREHOUSE" in expected["rsi-ecommerce-v0-delete-order"]

    # Missing QUEUE_URL_WAREHOUSE + empty QUEUE_URL_PAYMENT -> must FAIL!
    bad_verdict = verify_live_lambda_env_readback(
        expected,
        live_configs={"rsi-ecommerce-v0-delete-order": {"TABLE_ORDERS_NAME": "orders", "QUEUE_URL_PAYMENT": ""}},
    )
    assert bad_verdict.passed is False
    assert "QUEUE_URL_WAREHOUSE" in bad_verdict.missing_keys["rsi-ecommerce-v0-delete-order"]
    assert "QUEUE_URL_PAYMENT" in bad_verdict.empty_values["rsi-ecommerce-v0-delete-order"]

    # Deterministic D-local driver blocks deploy when env_readback fails
    res_fail = run_deterministic_d_local_round(
        tmp_path,
        "v0",
        round_num=4,
        dry_run=True,
        live_env_override={"rsi-ecommerce-v0-delete-order": {"TABLE_ORDERS_NAME": "orders"}},
    )
    assert res_fail.ok is False
    assert res_fail.stage_failed == "env_readback_guard"

    # Clean live env + diag_runner -> succeeds and writes eval/variants/v0-round-4.json
    res_ok = run_deterministic_d_local_round(
        tmp_path,
        "v0",
        round_num=4,
        dry_run=True,
        live_env_override={
            "rsi-ecommerce-v0-delete-order": {
                "TABLE_ORDERS_NAME": "orders",
                "QUEUE_URL_WAREHOUSE": "https://sqs/wh",
                "QUEUE_URL_PAYMENT": "https://sqs/pay",
            }
        },
        c3_runner=lambda _ws, _v: {"passed": True},
        diag_runner=lambda _ws, _v, _r: {
            "all_slo_passed": True,
            "bottleneck_category": "order-cancellation",
            "bottleneck_p99_ms": 120.0,
            "target_unit_outcome_cost_usd": 3.5e-5,
        },
    )
    assert res_ok.ok is True
    assert (tmp_path / "eval" / "variants" / "v0-round-4.json").is_file()


def test_d_opt_3_exact_multi_shard_p99_merge() -> None:
    # 4 shards x 50 samples = 200 samples total; only 1 outlier (800ms) in shard 0.
    # Old max(shard p99) gave 800ms (2nd-worst in 50); true global p99 across 200 samples is 198th = 50ms!
    shard0 = [50.0] * 49 + [800.0]
    other = [50.0] * 50
    shards = [
        {"categories": {"low": {"count": 50, "errors": 0, "p50_ms": 50.0, "p95_ms": 50.0, "p99_ms": 800.0, "samples_ms": shard0}}},
        {"categories": {"low": {"count": 50, "errors": 0, "p50_ms": 50.0, "p95_ms": 50.0, "p99_ms": 50.0, "samples_ms": other}}},
        {"categories": {"low": {"count": 50, "errors": 0, "p50_ms": 50.0, "p95_ms": 50.0, "p99_ms": 50.0, "samples_ms": other}}},
        {"categories": {"low": {"count": 50, "errors": 0, "p50_ms": 50.0, "p95_ms": 50.0, "p99_ms": 50.0, "samples_ms": other}}},
    ]
    merged = merge_shard_category_metrics(shards, ["low"], elapsed_s=60.0, min_samples_for_p99=200)
    assert merged["low"]["aggregation"] == "exact_merged_samples"
    assert merged["low"]["count"] == 200
    assert merged["low"]["p99_ms"] == 50.0
    assert merged["low"]["insufficient_samples"] is False


def test_a_opt_5_adaptive_steady_and_event_driven_burst() -> None:
    calls = {"n": 0}

    def _steady_runner(rps: float, dur: float) -> dict[str, Any]:
        calls["n"] += 1
        return {
            "total_sent": 120,
            "elapsed_s": dur,
            "categories": {
                "catA": {"count": 120, "errors": 0, "p50_ms": 20.0, "p95_ms": 40.0, "p99_ms": 50.0, "samples_ms": [50.0] * 120}
            },
        }

    # Needs >=2 CW buckets and >=200 samples -> converges on slice 2 (240 samples, 0% p99 drift) instead of running 5 slices!
    res = run_adaptive_steady_load(
        "demo",
        "http://example",
        target_rps=2.0,
        scenarios=[{"category_id": "catA"}],
        slice_s=60.0,
        min_samples_per_category=200,
        min_aligned_cw_buckets=2,
        min_duration_s=120.0,
        max_duration_s=300.0,
        window_runner=_steady_runner,
    )
    assert res["stop_reason"] == "converged_and_sampled"
    assert res["slices_executed"] == 2

    # Insufficient samples at L0 gets flagged cleanly (not auto-fail +inf)
    slos = [CategorySloEntry(category_id="catLow", critical_path=False, ref_p99_ms=50.0, max_allowed_p99_ms=250.0)]
    ok, eval_rows = evaluate_k6_categories(
        {"catLow": {"p50_ms": 0, "p95_ms": 0, "p99_ms": 0, "error_rate": 0, "throughput_rps": 0, "count": 0, "insufficient_samples": True}},
        slos,
        min_samples_per_category=200,
    )
    assert ok is True
    assert eval_rows[0].insufficient_samples is True

    # Event-driven burst stops early once scaled+stable and cooled back to baseline
    cap_seq = iter([
        {"desired": 1, "running": 1},  # baseline probe
        {"desired": 2, "running": 1},  # peak slice 1: still scaling
        {"desired": 2, "running": 2},  # peak slice 2: scaled & stable -> stop peak!
        {"desired": 1, "running": 2},  # cooldown slice 1: still cooling
        {"desired": 1, "running": 1},  # cooldown slice 2: back to baseline -> stop cooldown!
    ])
    burst = run_event_driven_burst_load(
        "demo",
        "http://example",
        baseline_rps=10.0,
        peak_rps=150.0,
        scenarios=[{"category_id": "catA"}],
        slice_s=60.0,
        peak_max_s=480.0,
        cooldown_max_s=600.0,
        window_runner=_steady_runner,
        capacity_probe=lambda: next(cap_seq),
    )
    assert burst["peak_stop_reason"] == "scaled_and_stable"
    assert burst["cooldown_stop_reason"] == "returned_to_baseline_capacity"
    assert burst["peak_slices"] == 2
    assert burst["cooldown_slices"] == 2


def test_a_opt_1_2_3_e_opt_1_and_c_opt_3_builtin_drivers(tmp_path: Path) -> None:
    # A-OPT-2: baseline CDK generator
    cdk_res = generate_baseline_cdk_project(
        tmp_path / "baseline_infra",
        BaselineSpec(instance_type="m7g.large", db_engine="dynamodb", db_instance_class="on-demand"),
        run_tag="demo-01",
        app_id="ecommerce",
        dynamodb_tables=[{"name": "products", "partitionKey": "id"}],
    )
    assert cdk_res["ok"] is True
    stack_ts = (tmp_path / "baseline_infra" / "lib" / "baseline-stack.ts").read_text(encoding="utf-8")
    assert "LaunchTemplate" in stack_ts and "scaleOnCpuUtilization" in stack_ts

    # A-OPT-1 & A-OPT-3: CW bucket normalization & concurrent fixture builder
    assert normalize_cw_1m_cpu_bucket(15.0, idle_floor_pct=2.0, overlap_ratio=0.5) == pytest.approx(28.0, abs=1e-3)
    pool_res = populate_fixture_pool_concurrent(lambda i: f"ord-{i}", count=20, max_workers=8)
    assert pool_res["created_count"] == 20 and pool_res["failed"] == 0

    # E-OPT-1: bench_sweep reuses E_INIT points when tuned == init
    sweep = run_bench_sweep(
        run_tag="demo-01",
        base_url="http://example",
        points=[("L0", 1.0), ("L1", 13.0), ("L4", 100.0)],
        scenarios=[{"category_id": "catA"}],
        out_dir=tmp_path / "eval" / "points",
        reuse_from_points={"L1": {"label": "L1", "cached": True}, "L4": {"label": "L4", "cached": True}},
        load_runner=lambda lbl, rps, dur, sc: {"total_sent": 10, "elapsed_s": dur, "categories": {}},
    )
    assert sweep["reused_points"] == ["L1", "L4"]
    assert sweep["executed_points"] == ["L0"]

    # C-OPT-3: built-in C3 probes
    rp = verify_apigw_route_parity(["GET /api/products", "POST /api/orders"], live_route_keys=["GET /api/products", "POST /api/orders"])
    assert rp["passed"] is True
    h7 = verify_h7_auth_isolation(
        "http://example",
        public_routes=[{"method": "GET", "path": "/api/products"}],
        protected_routes=[{"method": "GET", "path": "/api/orders"}],
        http_caller=lambda m, u, h: (200, "ok") if "products" in u else (401, "unauthorized"),
    )
    assert h7["passed"] is True
    err_chk = verify_zero_runtime_errors(["fn1"], ["q1"], metrics_override={"lambda_errors": 0, "lambda_throttles": 0, "dlq_messages": 0})
    assert err_chk["passed"] is True

    # C-OPT-1: worker_prompt includes max_turns budget wrap-up warning
    spec = TaskSpec(id="C1_v0", runner="agent", role="rsi-developer", stage="C1", variant="v0", max_turns=300, timeout_min=180)
    prompt_txt = worker_prompt(spec, tmp_path, tmp_path / "mono" / "app", attempt=1, feedback=[])
    assert "300" in prompt_txt and "15 轮" in prompt_txt


def test_v2_opt_1_warm_cold_overall_p99_and_cloudwatch_init_percentiles() -> None:
    # 1. Shard merge splits warm vs cold samples accurately while keeping mixed overall p99 as primary
    shards = [
        {
            "categories": {
                "checkout": {
                    "count": 100,
                    "errors": 0,
                    "p50_ms": 40.0,
                    "p95_ms": 50.0,
                    "p99_ms": 600.0,
                    "samples_ms": [40.0] * 98 + [580.0, 620.0],
                    "warm_samples_ms": [40.0] * 98,
                    "cold_samples_ms": [580.0, 620.0],
                    "warm_count": 98,
                    "cold_count": 2,
                    "tagged_count": 100,
                }
            }
        },
        {
            "categories": {
                "checkout": {
                    "count": 100,
                    "errors": 0,
                    "p50_ms": 42.0,
                    "p95_ms": 45.0,
                    "p99_ms": 50.0,
                    "samples_ms": [42.0] * 99 + [550.0],
                    "warm_samples_ms": [42.0] * 99,
                    "cold_samples_ms": [550.0],
                    "warm_count": 99,
                    "cold_count": 1,
                    "tagged_count": 100,
                }
            }
        },
    ]
    merged = merge_shard_category_metrics(shards, ["checkout"], elapsed_s=60.0)
    co = merged["checkout"]
    assert co["p99_ms"] == 550.0
    assert co["p99_warm_ms"] == 42.0
    assert co["p99_cold_ms"] == 620.0
    assert co["cold_start_rate"] == pytest.approx(3 / 200, abs=1e-6)

    # 2. Primary SLO verdict stays strictly on mixed p99_ms (fails at 250ms budget), while tail cause = cold_start!
    slos = [CategorySloEntry(category_id="checkout", critical_path=True, ref_p99_ms=50.0, max_allowed_p99_ms=250.0)]
    all_ok, rows = evaluate_k6_categories(merged, slos)
    assert all_ok is False
    assert rows[0].slo_passed is False
    assert rows[0].p99_warm_ms == 42.0
    assert rows[0].p99_cold_ms == 620.0
    assert rows[0].dominant_tail_cause == "cold_start"

    # 3. Dominant tail cause classification covers all 4 states
    assert classify_dominant_tail_cause(100.0, 250.0, 90.0, 400.0) == "within_budget"
    assert classify_dominant_tail_cause(500.0, 250.0, 80.0, 600.0) == "cold_start"
    assert classify_dominant_tail_cause(350.0, 250.0, 340.0, 400.0) == "warm_execution"
    assert classify_dominant_tail_cause(500.0, 250.0, 300.0, 700.0) == "mixed"

    # 4. CloudWatch REPORT parser computes p50_init_ms & p99_init_ms
    lines = [
        "REPORT RequestId: r1 Duration: 40.0 ms Billed Duration: 41 ms Memory Size: 512 MB Max Memory Used: 120 MB Init Duration: 220.5 ms",
        "REPORT RequestId: r2 Duration: 35.0 ms Billed Duration: 36 ms Memory Size: 512 MB Max Memory Used: 122 MB",
        "REPORT RequestId: r3 Duration: 42.0 ms Billed Duration: 43 ms Memory Size: 512 MB Max Memory Used: 125 MB Init Duration: 410.0 ms",
    ]
    cw = parse_lambda_report_lines(lines)
    assert cw.cold_starts == 2
    assert cw.p50_init_ms == 410.0
    assert cw.p99_init_ms == 410.0
    assert "p99_init_ms" in cw.to_dict()


def test_v2_opt_2_async_canary_probe_and_q2_cost_isolation(tmp_path: Path) -> None:
    # Simulate async convergence: trigger returns orderId, poll #1 returns 404, poll #2 returns 200 with orderId
    state = {"polls": {}, "clock": 0.0}

    def _fake_clock() -> float:
        return state["clock"]

    def _fake_sleep(dt: float) -> None:
        state["clock"] += dt

    def _fake_http(method: str, url: str, headers: dict[str, str], body: Any, timeout_s: float) -> tuple[int, str]:
        assert headers.get("X-RSI-Canary") == "1"
        if method == "POST" and url.endswith("/api/orders"):
            oid = f"ord-{len(state['polls']) + 1}"
            state["polls"][oid] = 0
            return 201, json.dumps({"order": {"id": oid}})
        if method == "GET" and "/api/warehouse/packaging-requests/" in url:
            oid = url.rsplit("/", 1)[-1]
            state["polls"][oid] = state["polls"].get(oid, 0) + 1
            if state["polls"][oid] < 2:
                return 404, "{}"
            return 200, json.dumps({"orderId": oid, "status": "PENDING"})
        return 500, "unexpected"

    spec = AsyncCanarySpec(
        canary_id="ASYNC-01",
        category_id="checkout-order-intake",
        trigger_method="POST",
        trigger_path="/api/orders",
        trigger_body={"sku": "book-1", "qty": 1},
        extract_id_path="order.id",
        poll_method="GET",
        poll_path_template="/api/warehouse/packaging-requests/{id}",
        expect_status=200,
        expect_json_contains_id=True,
        poll_interval_ms=100,
        timeout_s=5.0,
        canary_rps=1.0,
    )

    canary_res = run_async_canary_probe(
        "http://example.test",
        [spec],
        duration_s=2.0,
        http_caller=_fake_http,
        sleep_fn=_fake_sleep,
        clock_fn=_fake_clock,
    )
    cat_m = canary_res["by_category"]["checkout-order-intake"]
    assert cat_m["triggered_count"] == 2
    assert cat_m["completed_count"] == 2
    assert cat_m["async_completion_rate"] == 1.0
    assert cat_m["async_completion_p99_s"] is not None
    assert canary_res["q2_canary_requests_total"] == 6  # 2 triggers + 4 polls

    # Concurrent integration inside run_standard_load_point feeds async_completion_p99_s into SLO evaluation
    cal = CalibrationReport(
        slope_u_per_rps=0.2,
        intercept_u_pct=2.0,
        r_max_rps=100.0,
        load_points_rps={"L4": 100.0},
        steady_slos_by_point={
            "L4": [
                CategorySloEntry(
                    category_id="checkout-order-intake",
                    critical_path=True,
                    ref_p99_ms=60.0,
                    max_allowed_p99_ms=250.0,
                    is_async=True,
                    ref_async_s=1.0,
                    max_allowed_async_s=10.0,
                )
            ]
        },
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.1,
    )
    pt = run_standard_load_point(
        run_tag="demo",
        point_label="L4",
        base_url="http://example.test",
        target_rps=50.0,
        scenarios=[{"category_id": "checkout-order-intake"}],
        calibration=cal,
        duration_s=2.0,
        canary_specs=[spec],
        canary_runner=lambda u, sp, d: canary_res,
        load_runner=lambda lbl, rps, dur, sc: {
            "total_sent": 100,
            "elapsed_s": dur,
            "categories": {
                "checkout-order-intake": {"p50_ms": 30.0, "p95_ms": 50.0, "p99_ms": 80.0, "error_rate": 0.0, "throughput_rps": 50.0, "count": 100}
            },
        },
    )
    assert pt["all_slo_passed"] is True
    assert pt["q2_canary_requests_total"] == 6
    assert pt["category_results"][0]["async_completion_p99_s"] == cat_m["async_completion_p99_s"]
    assert pt["category_results"][0]["async_completion_rate"] == 1.0

    # Q2 cost isolation: canary_http_requests billed in excluded_observability_hourly_usd, NEVER in included_total_hourly_usd
    cost = compute_hourly_cost_from_usage(
        {"apigw_http_requests": 10000, "canary_http_requests": 500, "loadgen_hours": 0.0},
        window_seconds=3600.0,
    )
    assert "async_canary_probe" in cost.excluded_details_hourly_usd
    assert cost.excluded_details_hourly_usd["async_canary_probe"] == pytest.approx(500 * 1e-6, abs=1e-9)
    assert cost.included_total_hourly_usd == pytest.approx(10000 * 1e-6, abs=1e-9)


def test_v2_opt_3_no_official_tests_hard_isolation(tmp_path: Path) -> None:
    mono_root = tmp_path / "Mono2Sls-artifacts" / "mono_benchmark" / "bookstore"
    tests_dir = tmp_path / "Mono2Sls-artifacts" / "tests"
    mono_root.mkdir(parents=True)
    tests_dir.mkdir(parents=True)
    ws = tmp_path / "runs" / "bookstore-iso"

    disp = Dispatcher(ws=ws, monolith=mono_root, no_official_tests=True)
    deny_read, deny_cmds = disp._official_tests_deny_rules()
    assert str(tests_dir) in deny_read
    assert "*e2e-test-suite-*" in deny_cmds

    job = WorkerJob(
        task_id="A2",
        attempt=1,
        role="rsi-workload",
        ws=ws,
        coord_dir=ws / "coord",
        system_prompt="sys",
        prompt="p",
        scope=("tests/functional/**",),
        max_turns=100,
        timeout_s=3600,
        deny_read=deny_read,
        deny_commands=deny_cmds,
    )
    settings = worker_settings(job, [])
    patterns = [r["pattern"] for r in settings["permission"]["path_rules"] if r.get("allow") is False]
    assert any("tests" in p for p in patterns)
    assert "*e2e-test-suite-*" in settings["permission"]["denied_commands"]
    assert "*Mono2Sls-artifacts/tests*" in settings["permission"]["denied_commands"]

    spec_a2 = TaskSpec(id="A2", runner="agent", role="rsi-workload", stage="A2", max_turns=150, timeout_min=120)
    prompt_a2 = worker_prompt(spec_a2, ws, mono_root, attempt=1, feedback=[], no_official_tests=True)
    assert "Track B" in prompt_a2
    assert "synthesized_core_flow" in prompt_a2
    assert str(tests_dir) not in prompt_a2


def test_parallel_workers_shadow_write_scope_isolation(tmp_path: Path) -> None:
    """Parallel C1 unit workers sharing one Shadow git repo must never revert each other's in-scope files."""
    from rsi_mono2esls.coord.template import Template
    from rsi_mono2esls.coord.workers import WorkerHandle

    ws = tmp_path / "run-parallel"
    mono = tmp_path / "mono"
    mono.mkdir()

    spec_best = TaskSpec(
        id="C1_v0_u_U-bestsellers",
        runner="agent",
        role="rsi-developer",
        stage="C1_UNIT",
        variant="v0",
        scope=("output/repo/services/U-bestsellers/**", "storage/stage_reports/C1_v0_u_U-bestsellers.json"),
    )
    spec_cat = TaskSpec(
        id="C1_v0_u_U-catalog",
        runner="agent",
        role="rsi-developer",
        stage="C1_UNIT",
        variant="v0",
        scope=("output/repo/services/U-catalog/**", "storage/stage_reports/C1_v0_u_U-catalog.json"),
    )
    tpl = Template(name="parallel-test", tasks=(spec_best, spec_cat))

    class _NoopGuard:
        def capture(self) -> dict[str, Any]:
            return {}
        def load(self, baseline: dict[str, Any]) -> None:
            pass
        def violations(self) -> dict[str, list[str]]:
            return {"repo_new": [], "repo_changed": [], "agents": []}
        def revert(self, paths: list[str]) -> None:
            pass

    disp = Dispatcher(ws=ws, monolith=mono, template=tpl, guard=_NoopGuard(), max_workers=2, handler=False)  # type: ignore[arg-type]
    disp.setup()

    # Pre-existing file outside both scopes (must remain protected!)
    plan_file = ws / "storage" / "migration_plan.json"
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text('{"v": 1}', encoding="utf-8")

    # Simulate both workers spawning concurrently
    snap_best = disp.shadow.snapshot("before bestsellers a1")
    disp.board.claim(spec_best.id, "dev-best")
    ev_best = disp.events.append("spawn", task=spec_best.id, attempt=1, snapshot=snap_best)

    snap_cat = disp.shadow.snapshot("before catalog a1")
    disp.board.claim(spec_cat.id, "dev-cat")
    ev_cat = disp.events.append("spawn", task=spec_cat.id, attempt=1, snapshot=snap_cat)
    disp.running[spec_cat.id] = WorkerHandle(spec_cat.id, 1, "dev-cat", 99999, 0.0, 3600.0, ws / "coord" / "run" / "cat")

    # Both workers write inside their own scopes concurrently
    f_best = ws / "output" / "repo" / "services" / "U-bestsellers" / "handler.js"
    f_best.parent.mkdir(parents=True, exist_ok=True)
    f_best.write_text("module.exports = 'best';", encoding="utf-8")

    f_cat = ws / "output" / "repo" / "services" / "U-catalog" / "app.js"
    f_cat.parent.mkdir(parents=True, exist_ok=True)
    f_cat.write_text("module.exports = 'cat';", encoding="utf-8")

    # 1. U-bestsellers finishes first while U-catalog is still running -> MUST pass & keep U-catalog's file!
    disp.board.set_status(spec_best.id, "checking")
    disp._evaluate(spec_best, 1, {"status": "submitted", "summary": "ok"}, snap_best, timed_out=False, spawn_seq=ev_best["seq"])
    assert disp.board.status(spec_best.id) == "closed"
    assert f_best.is_file() and f_cat.is_file()

    # 2. U-catalog finishes after U-bestsellers closed -> MUST ALSO pass & keep both files!
    del disp.running[spec_cat.id]
    disp.board.set_status(spec_cat.id, "checking")
    disp._evaluate(spec_cat, 1, {"status": "submitted", "summary": "ok"}, snap_cat, timed_out=False, spawn_seq=ev_cat["seq"])
    assert disp.board.status(spec_cat.id) == "closed"
    assert f_best.is_file() and f_cat.is_file()

    # 3. Truly illegal write outside ALL scopes is still caught & reverted without touching sibling files
    snap_chk = disp.shadow.snapshot("before illegal check")
    plan_file.write_text('{"v": 999}', encoding="utf-8")
    disp.board.reopen(spec_cat.id)
    disp.board.claim(spec_cat.id, "dev-cat-2")
    ev_cat2 = disp.events.append("spawn", task=spec_cat.id, attempt=2, snapshot=snap_chk)
    disp.board.set_status(spec_cat.id, "checking")
    disp._evaluate(spec_cat, 2, {"status": "submitted", "summary": "oops"}, snap_chk, timed_out=False, spawn_seq=ev_cat2["seq"])
    assert disp.board.status(spec_cat.id) != "closed"
    assert plan_file.read_text(encoding="utf-8") == '{"v": 1}'
    assert f_best.is_file() and f_cat.is_file()


def test_v3_opt_1_and_3_c1_upstream_inline_and_windows_cheatsheet(tmp_path: Path) -> None:
    reports_dir = tmp_path / "storage" / "stage_reports"
    reports_dir.mkdir(parents=True)
    (reports_dir / "C1_v0_shared.json").write_text(
        json.dumps({"task_id": "C1_v0_shared", "summary": "shared auth + bundle ready", "handoff": {"jwt": "shared/jwt.js"}}),
        encoding="utf-8",
    )
    (reports_dir / "C1_v0_u_U-catalog.json").write_text(
        json.dumps({"task_id": "C1_v0_u_U-catalog", "summary": "catalog handler done", "known_issues": ["needs route mount"]}),
        encoding="utf-8",
    )

    spec_c1 = TaskSpec(id="C1_v0", runner="agent", role="rsi-developer", stage="C1", variant="v0", max_turns=250, timeout_min=150)
    prompt = worker_prompt(spec_c1, tmp_path, tmp_path / "mono" / "app", attempt=1, feedback=[])
    assert "V3-OPT-1" in prompt
    assert "C1_v0_shared" in prompt and "shared/jwt.js" in prompt
    assert "C1_v0_u_U-catalog" in prompt and "needs route mount" in prompt
    # V3-OPT-3 Windows PowerShell 5.1 cheat-sheet & anti-recursive-scan guard
    assert "Windows PowerShell 5.1" in prompt
    assert "Get-ChildItem -Recurse" in prompt
    assert "UTF-8 无 BOM" in prompt


def test_v3_opt_2_bundler_scaffold_node_and_python(tmp_path: Path) -> None:
    import subprocess
    import sys

    from rsi_mono2esls.aws_ops.bundler_scaffold import generate_bundler_scaffold

    # 1. Python bundler scaffold: excludes stdlib, flags BOM & neverBundle, passes clean entry
    py_repo = tmp_path / "py_repo"
    (py_repo / "services" / "u1").mkdir(parents=True)
    (py_repo / "shared").mkdir(parents=True)
    (py_repo / "shared" / "util.py").write_text("import json\nimport hashlib\nVAL = 42\n", encoding="utf-8")
    (py_repo / "services" / "u1" / "handler.py").write_text(
        "import os\nfrom shared.util import VAL\ndef main():\n    return VAL\n",
        encoding="utf-8",
    )
    res_py = generate_bundler_scaffold(
        py_repo,
        runtime="python",
        entries=[{"name": "u1", "entry": "services/u1/handler.py"}],
    )
    assert res_py["ok"] is True and res_py["runtime"] == "python"
    import tempfile

    report_path = Path(tempfile.gettempdir()) / "rsi_bundle_report.json"
    proc = subprocess.run([sys.executable, str(py_repo / "tools" / "bundle.py")], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    rep_py = json.loads(report_path.read_text(encoding="utf-8"))
    assert rep_py["ok"] is True and rep_py["entries"][0]["localFileCount"] == 2
    assert "hashlib" in rep_py["entries"][0]["stdlibExcluded"]

    # Inject disallowed boto3 import without allowBundle -> must fail
    (py_repo / "services" / "u1" / "handler.py").write_text("import boto3\n", encoding="utf-8")
    proc_bad = subprocess.run([sys.executable, str(py_repo / "tools" / "bundle.py"), "--check"], capture_output=True, text=True)
    assert proc_bad.returncode == 1
    rep_bad = json.loads(report_path.read_text(encoding="utf-8"))
    assert any(v["type"] == "never_bundle_violation" for v in rep_bad["violations"])

    # 2. Node.js bundler scaffold: excludes Node builtins (crypto, node:https), flags BOM, respects allowBundle
    node_repo = tmp_path / "node_repo"
    (node_repo / "services" / "u1").mkdir(parents=True)
    (node_repo / "shared").mkdir(parents=True)
    (node_repo / "shared" / "helper.js").write_text(
        "const crypto = require('crypto');\nconst https = require('node:https');\nmodule.exports = { crypto, https };\n",
        encoding="utf-8",
    )
    (node_repo / "services" / "u1" / "index.js").write_text(
        "const helper = require('../../shared/helper');\nmodule.exports = { helper };\n",
        encoding="utf-8",
    )
    res_node = generate_bundler_scaffold(
        node_repo,
        runtime="nodejs",
        entries=[{"name": "u1", "entry": "services/u1/index.js"}],
    )
    assert res_node["ok"] is True and res_node["runtime"] == "nodejs"
    import shutil

    node_bin = shutil.which("node")
    if node_bin:
        p_node = subprocess.run([node_bin, str(node_repo / "tools" / "bundle.cjs")], capture_output=True, text=True)
        assert p_node.returncode == 0, p_node.stderr
        rep_n = json.loads(report_path.read_text(encoding="utf-8"))
        assert rep_n["ok"] is True
        assert "crypto" in rep_n["entries"][0]["builtinsExcluded"]
        assert "node:https" in rep_n["entries"][0]["builtinsExcluded"]
        # Inject UTF-8 BOM -> must be flagged!
        (node_repo / "shared" / "helper.js").write_bytes(b"\xef\xbb\xbfmodule.exports = {};\n")
        p_bom = subprocess.run([node_bin, str(node_repo / "tools" / "bundle.cjs"), "--check"], capture_output=True, text=True)
        assert p_bom.returncode == 1
        rep_bom = json.loads(report_path.read_text(encoding="utf-8"))
        assert any(v["type"] == "utf8_bom" for v in rep_bom["violations"])


def test_v3_opt_4_and_5_baseline_cdk_cwagent_and_bench_sweep_hooks(tmp_path: Path) -> None:
    import sys

    # V3-OPT-4: baseline CDK emits S3 bucket, CWAgent 60s mem/disk config, upload_bundle.py & verify_baseline.py
    cdk_res = generate_baseline_cdk_project(
        tmp_path / "baseline_infra",
        BaselineSpec(instance_type="m7g.large", db_engine="dynamodb", db_instance_class="on-demand"),
        run_tag="acme-01",
        app_id="acmeair",
        runtime="nodejs",
        monolith_dir=str(tmp_path / "mono"),
        cw_namespace="RSI/AcmeBaseline",
    )
    assert cdk_res["ok"] is True and cdk_res["runtime"] == "nodejs"
    assert "scripts/upload_bundle.py" in cdk_res["files"]
    assert "scripts/verify_baseline.py" in cdk_res["files"]
    stack_ts = (tmp_path / "baseline_infra" / "lib" / "baseline-stack.ts").read_text(encoding="utf-8")
    assert "MonolithArtifactBucket" in stack_ts
    assert "CloudWatchAgentServerPolicy" in stack_ts
    assert "mem_used_percent" in stack_ts and "disk_used_percent" in stack_ts
    assert "ArtifactBucketName" in stack_ts

    # V3-OPT-5: bench_sweep executes --reset-cmd per point and auto-collects ASG CPU + CWAgent memory headroom
    marker_file = tmp_path / "reset_log.txt"
    reset_cmd = f'"{sys.executable}" -c "import os, pathlib; pathlib.Path(r\'{marker_file}\').open(\'a\').write(os.environ[\'RSI_LOAD_POINT\'] + \'\\n\')"'
    sweep = run_bench_sweep(
        run_tag="acme-01",
        base_url="http://example.test",
        points=[("L1", 10.0), ("L4", 80.0)],
        scenarios=[{"category_id": "flights"}],
        out_dir=tmp_path / "sweep_out",
        reset_cmd=reset_cmd,
        asg_name="rsi-acme-asg",
        cw_namespace="RSI/AcmeBaseline",
        load_runner=lambda lbl, rps, dur, sc: {
            "total_sent": 100,
            "elapsed_s": dur,
            "window_start_utc": "2026-12-20T00:00:00+00:00",
            "window_end_utc": "2026-12-20T00:01:00+00:00",
            "categories": {},
        },
        cpu_collector=lambda **kw: {"asg_name": kw["asg_name"], "cpu_avg_1m_pct": [42.5]},
        mem_collector=lambda **kw: {"asg_name": kw["asg_name"], "cw_namespace": kw["cw_namespace"], "mem_free_ratio_1m": [0.72]},
    )
    assert marker_file.read_text(encoding="utf-8").splitlines() == ["L1", "L4"]
    assert sweep["results"]["L4"]["host_headroom"]["asg_cpu"]["cpu_avg_1m_pct"] == [42.5]
    assert sweep["results"]["L4"]["host_headroom"]["cwagent_memory"]["mem_free_ratio_1m"] == [0.72]


def test_v3_opt_6_batch_hard_gate_mcp_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rsi_mono2esls.mcp_server.server import run_hard_gate_entries_batch, run_hard_gate_units_batch
    from rsi_mono2esls.schemas import (
        ApiEndpointSpec,
        BusinessFlowSpec,
        CandidateUnit,
        DatabaseProfile,
        DecompositionPlan,
        EntryTopologyPlan,
        MonolithProfile,
        RequestCategorySpec,
        UnitOptionCandidate,
        WorkloadProfile,
    )

    storage = tmp_path / "storage"
    storage.mkdir(parents=True)
    mono = MonolithProfile(
        app_id="demo",
        language="nodejs",
        arm64_compatible=True,
        endpoints=[ApiEndpointSpec(method="GET", path="/api/items", max_req_payload_mb=0.05, max_resp_payload_mb=0.1)],
        database=DatabaseProfile(engine_family="dynamodb", tables=["items"]),
    )
    wl = WorkloadProfile(
        app_id="demo",
        categories=[RequestCategorySpec(category_id="read_items", weight=1.0, critical_path=True)],
        business_flows=[BusinessFlowSpec(flow_id="browse", outcome_unit="item_viewed", request_categories=["read_items"])],
        frozen=True,
    )
    u1 = CandidateUnit(unit_id="U-api", roles=["online-api"], endpoints=["GET /api/items"], seed_ids=["SEED-DECOMP-02"])
    b1 = DecompositionPlan(units=[u1])

    (storage / "monolith_profile.json").write_text(mono.model_dump_json(), encoding="utf-8")
    (storage / "workload_profile.json").write_text(wl.model_dump_json(), encoding="utf-8")
    (storage / "b1_units.json").write_text(b1.model_dump_json(), encoding="utf-8")
    monkeypatch.setenv("RSI_WORKSPACE", str(tmp_path))

    batch_units = json.loads(
        run_hard_gate_units_batch(
            json.dumps(
                [
                    {
                        "unit_id": "U-api",
                        "candidate": UnitOptionCandidate(
                            option_id="o-lambda", compute="lambda_event", seed_ids=["SEED-COMP-01"]
                        ).model_dump(),
                    },
                    {
                        "unit_id": "U-api",
                        "candidate": UnitOptionCandidate(
                            option_id="o-fargate", compute="ecs_fargate", routing="alb_target", seed_ids=["SEED-COMP-02"]
                        ).model_dump(),
                    },
                ]
            )
        )
    )
    assert batch_units["total"] == 2
    assert batch_units["passed_count"] == 2
    assert len(batch_units["results"]) == 2

    batch_entries = json.loads(
        run_hard_gate_entries_batch(
            json.dumps(
                [
                    EntryTopologyPlan(
                        entry_kind="apigw_http_front",
                        auth_placement="gateway_authorizer",
                        rationale="SEED-ENTRY-01 zero fixed cost HTTP API",
                        seed_ids=["SEED-ENTRY-01"],
                    ).model_dump(),
                    EntryTopologyPlan(
                        entry_kind="alb_front",
                        auth_placement="app_middleware",
                        rationale="SEED-ENTRY-02 ALB comparison",
                        seed_ids=["SEED-ENTRY-02"],
                    ).model_dump(),
                ]
            ),
            json.dumps(
                {
                    "U-api": UnitOptionCandidate(
                        option_id="o-lambda", compute="lambda_event", seed_ids=["SEED-COMP-01"]
                    ).model_dump()
                }
            ),
        )
    )
    assert batch_entries["total"] == 2
    assert batch_entries["results"][0]["entry_kind"] == "apigw_http_front"
    assert len(batch_entries["results"]) == 2


def test_v4_opt_1_idle_hang_watchdog_and_prompt_hygiene(tmp_path: Path) -> None:
    import os
    import time

    from rsi_mono2esls.coord.workers import WorkerHandle

    run_dir = tmp_path / "run_dir"
    run_dir.mkdir()
    stream = run_dir / "stream.jsonl"
    stream.write_text('{"type":"init"}\n', encoding="utf-8")
    old_ts = time.time() - 2400.0  # 40 min ago
    os.utime(stream, (old_ts, old_ts))

    h_idle = WorkerHandle("D_LOCAL_v0", 4, "tuner", 99999, old_ts, 9000.0, run_dir)
    assert h_idle.idle_timed_out(idle_timeout_s=2100.0) is True
    assert h_idle.idle_timed_out(idle_timeout_s=0.0) is False

    # Fresh write resets idle clock
    stream.write_text('{"type":"tool_use"}\n', encoding="utf-8")
    assert h_idle.idle_timed_out(idle_timeout_s=2100.0) is False

    spec = TaskSpec(id="D_LOCAL_v2", runner="agent", role="rsi-tuner", stage="D_LOCAL", variant="v2", max_turns=200, timeout_min=120)
    prompt = worker_prompt(spec, tmp_path, tmp_path / "mono" / "app", attempt=1, feedback=[])
    assert "process.exit(code)" in prompt
    assert "window_hygiene" in prompt


def test_v4_opt_2_and_5_winner_ablation_bugfix_dual_regret_and_h_breakeven() -> None:
    from rsi_mono2esls.cost.inflection import select_fair_winner_and_ablation, solve_cost_inflection
    from rsi_mono2esls.schemas import CategoryMetricResult

    def _rows(fail_idx: int | None, fail_ratio: float = 1.04) -> list[CategoryMetricResult]:
        out = []
        for i in range(9):
            passed = i != fail_idx
            out.append(
                CategoryMetricResult(
                    category_id=f"cat_{i}",
                    p50_ms=40.0,
                    p95_ms=70.0,
                    p99_ms=100.0 if passed else 250.0,
                    error_rate=0.0,
                    throughput_rps=20.0,
                    slo_passed=passed,
                    slo_status="pass" if passed else "fail",
                    sample_count=500,
                    slo_ratio=0.7 if passed else fail_ratio,
                )
            )
        return out

    tuned = {
        "v0": DiagnosticEvalReport(
            variant_id="v0", stage_tag="tuned", c3_passed=True, all_slo_passed=True,
            bottleneck_category="cat_8", bottleneck_p99_ms=369.6, target_unit_outcome_cost_usd=4.1858e-5,
            diagnostic_point="L4", window_hygiene="prewarm_45s", points={"L4": _rows(None)},
        ),
        "v1": DiagnosticEvalReport(
            variant_id="v1", stage_tag="tuned", c3_passed=True, all_slo_passed=False,
            bottleneck_category="cat_1", bottleneck_p99_ms=693.0, target_unit_outcome_cost_usd=3.9812e-5,
            diagnostic_point="L4", window_hygiene="cold_start", points={"L4": _rows(1, fail_ratio=3.87)},
        ),
        "v2": DiagnosticEvalReport(
            variant_id="v2", stage_tag="tuned", c3_passed=True, all_slo_passed=False,
            bottleneck_category="cat_2", bottleneck_p99_ms=228.0, target_unit_outcome_cost_usd=4.1115e-5,
            diagnostic_point="L4", window_hygiene="cold_start", points={"L4": _rows(2, fail_ratio=1.04)},
        ),
    }

    summary = select_fair_winner_and_ablation(
        tuned,
        d_local_rounds_by_variant={"v0": 5, "v1": 3, "v2": 5},
    )
    assert summary["winner_variant_id"] == "v0"
    by_cp = {r["checkpoint"]: r for r in summary["ablation_2x2_table"]}
    # V4-OPT-2 (E5-IMP-7): v1 & v2 MUST report real 8/9 and non-zero weighted pass ratio, NEVER "0/0"!
    assert by_cp["v1-tuned (post-D-local)"]["passed_categories"] == "8/9"
    assert by_cp["v1-tuned (post-D-local)"]["weighted_slo_pass_ratio"] == pytest.approx(8 / 9, abs=1e-3)
    assert by_cp["v1-tuned (post-D-local)"]["d_local_rounds_used"] == 3
    assert by_cp["v2-tuned (post-D-local)"]["passed_categories"] == "8/9"
    assert by_cp["v0-tuned (post-D-local)"]["window_hygiene"] == "prewarm_45s"

    # V4-OPT-2 (E5-IMP-4): Dual-domain regret explicitly separates feasible vs unconstrained
    l3 = summary["o7_l3_counterfactual"]
    assert l3["feasible_variants"] == ["v0"]
    assert l3["cost_regret_pct"] == 0.0
    assert l3["unconstrained_best_cost_variant"] == "v1"
    assert l3["unconstrained_cost_regret_pct"] == pytest.approx(5.14, abs=0.05)
    assert l3["worst_slo_ratio_regret"] == 0.0

    # V4-OPT-5 (E5-IMP-9): solve_cost_inflection outputs monthly F_M/F_n breakdown & h_breakeven (~166h/mo, 5.46h/day)
    cal = CalibrationReport(
        slope_u_per_rps=0.5, intercept_u_pct=2.0, r_max_rps=99.898,
        load_points_rps={"L4": 247.37}, steady_slos_by_point={}, burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.1041,
    )
    inf = solve_cost_inflection(0.1041, 2.6e-7, 0.023668, 2.327e-6, cal)
    assert inf["h_breakeven_hours_per_month"] == pytest.approx(165.97, abs=0.5)
    assert inf["h_breakeven_hours_per_day"] == pytest.approx(5.46, abs=0.1)
    burst_p = inf["billing_cycle_n_star"]["burst_daily"]
    assert burst_p["status"] == "never_cheaper_in_profile"
    assert burst_p["f_n_monthly_usd"] > burst_p["f_m_monthly_usd"]
    assert burst_p["f_n_share_of_f_m"] > 1.8


def test_v4_opt_3_and_4_anti_self_anchoring_async_floor_and_inconclusive_verdict() -> None:
    from rsi_mono2esls.metrics.calibration import StepObservation, fit_calibration
    from rsi_mono2esls.schemas import BusinessFlowSpec, RequestCategorySpec, WorkloadProfile

    wl = WorkloadProfile(
        app_id="bookstore",
        categories=[
            RequestCategorySpec(category_id="checkout", weight=1.0, critical_path=True, is_async=True),
        ],
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="order", request_categories=["checkout"])],
        frozen=True,
    )
    steps = [
        StepObservation(target_rps=20.0, achieved_rps=20.0, cpu_1m_pct=[20.0, 20.0], mem_free_ratio_1m=[0.7, 0.7], category_p99_ms={"checkout": 60.0}),
        StepObservation(target_rps=80.0, achieved_rps=80.0, cpu_1m_pct=[70.0, 70.0], mem_free_ratio_1m=[0.6, 0.6], category_p99_ms={"checkout": 80.0}),
    ]
    # Simulate bookstore M-asg L4 degradation (40.694s vs 2.0s at other points)
    cal = fit_calibration(
        steps,
        wl,
        monolith_hourly_fixed_cost_usd=0.1041,
        masg_async_by_point={
            "L1": {"checkout": 2.08},
            "L2": {"checkout": 3.33},
            "L3": {"checkout": 1.78},
            "L4": {"checkout": 40.694},
            "L5": {"checkout": 2.26},
        },
    )
    assert "L4.checkout" in cal.degraded_anchor_overrides
    l4_slo = cal.steady_slos_by_point["L4"][0]
    assert l4_slo.ref_async_s < 5.0
    assert l4_slo.max_allowed_async_s <= 10.0

    # V4-OPT-3: async_completion_rate=0.85 < 0.95 MUST fail SLO even when async p99 is within budget!
    ok_low_rate, rows_low = evaluate_k6_categories(
        {
            "checkout": {
                "p50_ms": 40.0, "p95_ms": 60.0, "p99_ms": 80.0, "error_rate": 0.0,
                "throughput_rps": 50.0, "count": 500, "async_completion_p99_s": 3.0, "async_completion_rate": 0.85,
            }
        },
        [l4_slo],
    )
    assert ok_low_rate is False
    assert rows_low[0].slo_passed is False
    assert rows_low[0].slo_status == "fail"

    # V4-OPT-4: Sparse L1 window (5 samples < 30, 0 errors) returns slo_status="inconclusive"
    ok_sparse, rows_sparse = evaluate_k6_categories(
        {
            "checkout": {
                "p50_ms": 40.0, "p95_ms": 900.0, "p99_ms": 1030.0, "error_rate": 0.0,
                "throughput_rps": 0.5, "count": 5,
            }
        },
        [l4_slo],
        min_samples_per_category=30,
    )
    assert ok_sparse is True
    assert rows_sparse[0].insufficient_samples is True
    assert rows_sparse[0].slo_status == "inconclusive"


def test_v4_opt_6_b4_sqs_esm_floor_and_bidirectional_seed_prose() -> None:
    from rsi_mono2esls.engine.b4_validator import estimate_first_order_cost, validate_b4_global_consistency
    from rsi_mono2esls.engine.seeds import SeedRegistry
    from rsi_mono2esls.schemas import (
        ApiEndpointSpec,
        BusinessFlowSpec,
        CandidateUnit,
        CostStructurePreview,
        DatabaseProfile,
        DecompositionPlan,
        DependencyEdge,
        EntryTopologyPlan,
        MigrationPlan,
        MonolithProfile,
        RequestCategorySpec,
        UnitOptionCandidate,
        WorkloadProfile,
    )

    mono = MonolithProfile(
        app_id="bookstore",
        language="nodejs",
        arm64_compatible=True,
        endpoints=[ApiEndpointSpec(method="POST", path="/api/orders")],
        database=DatabaseProfile(engine_family="dynamodb", tables=["orders"]),
    )
    wl = WorkloadProfile(
        app_id="bookstore",
        categories=[RequestCategorySpec(category_id="checkout", weight=1.0, critical_path=True, is_write=True, is_async=True)],
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="order", request_categories=["checkout"])],
        frozen=True,
    )
    base = BaselineSpec(instance_type="m7g.large", db_engine="dynamodb", db_instance_class="on-demand")
    cal = CalibrationReport(
        slope_u_per_rps=0.5, intercept_u_pct=2.0, r_max_rps=100.0,
        load_points_rps={"L4": 200.0}, steady_slos_by_point={}, burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.1041,
    )
    u_api = CandidateUnit(unit_id="U-api", roles=["online-api"], routes=["POST /api/orders"], seed_ids=["SEED-DECOMP-02"])
    u_worker = CandidateUnit(unit_id="U-worker", roles=["async-worker"], seed_ids=["SEED-DECOMP-02"])
    b1 = DecompositionPlan(units=[u_api, u_worker])

    plan = MigrationPlan(
        app_id="bookstore",
        selected_scenario="steady",
        entry=EntryTopologyPlan(
            entry_kind="apigw_http_front",
            auth_carrier="gateway_authorizer",
            seed_ids=["SEED-ENTRY-01"],
            rationale="Use SEED-ENTRY-01 HTTP API",
        ),
        selected_units={
            "U-api": UnitOptionCandidate(
                option_id="o1", compute="lambda_event", seed_ids=["SEED-COMP-01", "SEED-COMP-02"],
                rationale="Applies SEED-COMP-01 only (omits second ID in prose)",
            ),
            "U-worker": UnitOptionCandidate(
                option_id="o2", compute="lambda_event", seed_ids=["SEED-COMP-01"],
                rationale="Applies SEED-COMP-01 for async SQS consumer",
            ),
        },
        edges=[DependencyEdge(caller="U-api", callee="U-worker", interaction="sqs")],
        cost_preview=CostStructurePreview(f_m_hourly_usd=0.1041, f_n_hourly_usd=0.0, v_n_per_req_est_usd=1e-6, predicted_advantage_regime="low_and_bursty"),
    )

    preview = estimate_first_order_cost(base, cal, plan, workload=wl, decomposition=b1)
    assert preview.f_n_hourly_usd == pytest.approx(0.018, abs=1e-4)
    assert "SQS EventSourceMapping" in preview.notes

    res = validate_b4_global_consistency(mono, wl, base, cal, b1, plan, SeedRegistry.load())
    assert any("[B4-Seed-Prose]" in w and "U-api:SEED-COMP-02" in w for w in res.soft_warnings)




