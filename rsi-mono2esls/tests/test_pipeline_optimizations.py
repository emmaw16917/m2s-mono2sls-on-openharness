"""Comprehensive tests for all 18 pipeline optimizations & bug fixes from docs-workspace/流水线优化计划.md."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from rsi_mono2esls.aws_ops.baseline_cdk_template import generate_baseline_cdk_project
from rsi_mono2esls.aws_ops.bench_driver import (
    normalize_cw_1m_cpu_bucket,
    populate_fixture_pool_concurrent,
    run_bench_sweep,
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
from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.coord.prompts import worker_prompt
from rsi_mono2esls.coord.template import TaskSpec
from rsi_mono2esls.cost.calculator import compute_hourly_cost_from_usage
from rsi_mono2esls.cost.inflection import select_fair_winner_and_ablation
from rsi_mono2esls.engine.b4_validator import estimate_first_order_cost
from rsi_mono2esls.metrics.k6_parser import evaluate_k6_categories
from rsi_mono2esls.schemas import (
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
    # Weighted v_n should be ~2e-6 (well below old unweighted 1.5e-5!)
    assert preview.v_n_per_req_est_usd < 3.5e-6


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
