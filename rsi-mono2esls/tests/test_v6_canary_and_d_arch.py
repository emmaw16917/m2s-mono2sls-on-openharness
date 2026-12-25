"""Unit tests for V6-OPT-1 (Async Canary trigger_pool & validation) and V6-OPT-2 (D-arch cost+perf attribution ranking)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from rsi_mono2esls.aws_ops.async_canary import run_async_canary_probe
from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.schemas import (
    AsyncCanarySpec,
    CalibrationReport,
    CategoryMetricResult,
    DArchCandidateSpec,
    DiagnosticEvalReport,
)


def test_v6_opt_1_canary_schema_validation_rejects_contradictory_specs() -> None:
    # 1) Mutually exclusive expect flags (reproduces ecommerce-live-02 E7 bug)
    with pytest.raises(ValidationError, match="mutually exclusive"):
        AsyncCanarySpec(
            canary_id="E7_bad_combo",
            category_id="order_update",
            trigger_method="PUT",
            trigger_path="/api/orders/123",
            extract_id_path="order.id",
            poll_path_template="/api/warehouse/packaging-requests/123",
            expect_json_path="packagingRequest.orderId",
            expect_json_contains_id=True,
            expect_numeric_delta=True,
        )

    # 2) expect_json_contains_id=True with empty extract_id_path and no trigger_pool IDs
    with pytest.raises(ValidationError, match="extract_id_path"):
        AsyncCanarySpec(
            canary_id="E7_empty_extract",
            category_id="order_update",
            trigger_method="PUT",
            trigger_path="/api/orders/123",
            extract_id_path="",
            poll_path_template="/api/warehouse/packaging-requests/123",
            expect_json_path="packagingRequest.orderId",
            expect_json_contains_id=True,
        )

    # 3) poll_path_template containing {id} with empty extract_id_path and no pool
    with pytest.raises(ValidationError, match="poll_path_template"):
        AsyncCanarySpec(
            canary_id="E1_missing_extract",
            category_id="order_create",
            trigger_method="POST",
            trigger_path="/api/orders",
            extract_id_path="",
            poll_path_template="/api/warehouse/packaging-requests/{id}",
            expect_status=200,
        )

    # 4) Valid stateful spec using trigger_pool with order_id + expect_json_contains_id
    valid = AsyncCanarySpec(
        canary_id="E7_pool_valid",
        category_id="order_update",
        trigger_method="PUT",
        trigger_path="/api/orders/{order_id}",
        poll_path_template="/api/warehouse/packaging-requests/{order_id}",
        expect_json_path="packagingRequest.orderId",
        expect_json_contains_id=True,
        trigger_pool=[{"order_id": "ord-1"}, {"order_id": "ord-2"}],
    )
    assert len(valid.trigger_pool) == 2


def test_v6_opt_1_canary_trigger_pool_prevents_stateful_replay_and_caps_triggers() -> None:
    """Stateful destructive edge (DELETE /api/orders/{order_id}) consumes each pool item once without replay."""
    clock = {"t": 0.0}
    deleted: set[str] = set()
    seen_triggers: list[str] = []

    def _clock() -> float:
        return clock["t"]

    def _sleep(dt: float) -> None:
        clock["t"] += dt

    def _http(method: str, url: str, headers: dict[str, str], body: Any, timeout_s: float) -> tuple[int, str]:
        assert headers.get("X-RSI-Canary") == "1"
        if method == "DELETE" and "/api/orders/" in url:
            oid = url.rsplit("/", 1)[-1]
            seen_triggers.append(oid)
            if oid in deleted:
                return 404, '{"error":"already deleted"}'
            deleted.add(oid)
            return 200, json.dumps({"deleted": oid})
        if method == "GET" and "/api/warehouse/packaging-requests/" in url:
            oid = url.rsplit("/", 1)[-1]
            if oid in deleted:
                return 404, "{}"
            return 200, json.dumps({"orderId": oid})
        return 500, "unexpected"

    # Duration=10s * 1 rps = 10 planned triggers, but pool has 3 pre-seeded orders -> capped to 3, 100% completion!
    spec = AsyncCanarySpec(
        canary_id="canary_E8_delete",
        category_id="order_cancel",
        trigger_method="DELETE",
        trigger_path="/api/orders/{order_id}",
        poll_method="GET",
        poll_path_template="/api/warehouse/packaging-requests/{order_id}",
        expect_status=404,
        canary_rps=1.0,
        timeout_s=5.0,
        poll_interval_ms=50,
        trigger_pool=[
            {"order_id": "ord-A"},
            {"order_id": "ord-B"},
            {"order_id": "ord-C"},
        ],
    )
    res = run_async_canary_probe(
        "http://example.test",
        [spec],
        duration_s=10.0,
        http_caller=_http,
        sleep_fn=_sleep,
        clock_fn=_clock,
    )
    cm = res["by_canary"]["canary_E8_delete"]
    assert seen_triggers == ["ord-A", "ord-B", "ord-C"]
    assert cm["planned_triggers"] == 10
    assert cm["triggered_count"] == 3
    assert cm["trigger_accepted_count"] == 3
    assert cm["trigger_rejected_count"] == 0
    assert cm["completed_count"] == 3
    assert cm["timeout_count"] == 0
    assert cm["async_completion_rate"] == 1.0
    assert cm["accepted_completion_rate"] == 1.0
    assert cm["pool_capped"] is True
    assert "instrument_warning" not in cm


def test_v6_opt_1_canary_distinguishes_trigger_rejected_vs_true_timeout() -> None:
    """Trigger 409 rejections must be counted in trigger_rejected_count, NOT lumped into timeout_count."""
    clock = {"t": 0.0}
    calls = {"n": 0}

    def _clock() -> float:
        return clock["t"]

    def _sleep(dt: float) -> None:
        clock["t"] += dt

    def _http(method: str, url: str, headers: dict[str, str], body: Any, timeout_s: float) -> tuple[int, str]:
        if method == "POST":
            calls["n"] += 1
            if calls["n"] == 1:
                return 200, "{}"  # succeeds and completes
            if calls["n"] == 2:
                return 200, "{}"  # succeeds at trigger, then times out in poll
            return 409, '{"error":"already completed"}'  # trigger rejected (fixture exhausted)
        if method == "GET":
            if calls["n"] == 1:
                return 200, json.dumps({"status": "DONE"})
            return 200, json.dumps({"status": "PENDING"})
        return 500, "err"

    spec = AsyncCanarySpec(
        canary_id="canary_mixed",
        category_id="warehouse_ops",
        trigger_method="POST",
        trigger_path="/api/warehouse/ord-1/complete",
        poll_method="GET",
        poll_path_template="/api/orders/ord-1",
        expect_status=200,
        expect_json_path="status",
        expect_json_equals="DONE",
        canary_rps=1.0,
        timeout_s=0.3,
        poll_interval_ms=100,
    )
    res = run_async_canary_probe(
        "http://example.test",
        [spec],
        duration_s=4.0,
        http_caller=_http,
        sleep_fn=_sleep,
        clock_fn=_clock,
    )
    cm = res["by_canary"]["canary_mixed"]
    assert cm["triggered_count"] == 4
    assert cm["completed_count"] == 1
    assert cm["timeout_count"] == 1  # strictly the 1 real timeout, NOT 3!
    assert cm["trigger_rejected_count"] == 2  # the two 409 rejections
    assert cm["trigger_accepted_count"] == 2
    assert cm["accepted_completion_rate"] == 0.5
    assert cm["error_breakdown"]["trigger_status_409"] == 2
    assert cm["error_breakdown"]["timeout"] == 1
    assert "instrument_warning" in cm


def test_v6_opt_2_d_arch_ranking_elevates_dominant_cost_driver_over_static_b4_priority() -> None:
    """When v0-tuned proves APIGW REST is 67% of the bill and measured F_n=0, HTTP API (prio=4) beats SQS->EB no-floor (prio=1)."""
    cands = [
        DArchCandidateSpec(
            variant_id="DA-INT-SQS2EB-NOFLOOR",
            axis="compute_interaction_entry",
            description="Replace payment-3p SQS ESM polling with EventBridge to eliminate polling floor",
            target_units=["payment-3p"],
            replacement_summary={"from": "sqs", "to": "eventbridge"},
            source_reason="b4_soft_conflict",
            seed_ids=["SEED-INT-01"],
            priority=1,
            expected_f_n_delta_hourly_usd=-0.018,
        ),
        DArchCandidateSpec(
            variant_id="DA-H5-IDEM-TXN",
            axis="h5_data_layer",
            description="Transactional DynamoDB idempotency store",
            target_units=["orders-checkout", "warehouse-packaging"],
            replacement_summary={"pattern": "idempotency_txn"},
            source_reason="h5_data_candidate",
            seed_ids=["SEED-DATA-01"],
            priority=2,
            expected_f_n_delta_hourly_usd=0.0,
        ),
        DArchCandidateSpec(
            variant_id="DA-H5-GSI-SCANELIM",
            axis="h5_data_layer",
            description="Eliminate DynamoDB Scan via sparse GSI on orders/warehouse/delivery",
            target_units=["orders-checkout", "warehouse-packaging", "delivery-fulfillment"],
            replacement_summary={"pattern": "gsi_scan_elimination"},
            source_reason="h5_data_candidate",
            seed_ids=["SEED-DATA-02"],
            priority=3,
            expected_f_n_delta_hourly_usd=0.0,
        ),
        DArchCandidateSpec(
            variant_id="DA-ENTRY-HTTP-JWT",
            axis="compute_interaction_entry",
            description="Migrate APIGW REST v1 + Lambda Authorizer to APIGW HTTP API v2 + native JWT",
            target_units=["orders-checkout", "catalog-products", "auth-account"],
            replacement_summary={"from_entry": "apigw_rest_front", "to_entry": "apigw_http_front"},
            source_reason="b2_tied_candidate",
            seed_ids=["SEED-ENTRY-02"],
            priority=4,
            expected_f_n_delta_hourly_usd=0.0,
        ),
    ]

    v0_tuned = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="order_read",
        bottleneck_p99_ms=124.7,
        target_unit_outcome_cost_usd=0.00097,
        fixed_hourly_cost_usd=0.0,
        diagnostic_point="L4",
        points={
            "L4": [
                CategoryMetricResult(
                    category_id="order_read",
                    p50_ms=33.1,
                    p95_ms=43.4,
                    p99_ms=124.7,
                    p99_warm_ms=124.7,
                    dominant_tail_cause="warm_execution",
                    error_rate=0.0,
                    throughput_rps=17.6,
                    slo_passed=False,
                    slo_ratio=1.0331,
                ),
            ]
        },
        component_attribution={
            "cost": {
                "fully_measured_this_round": {
                    "component_hourly_usd": {
                        "lambda_event": 0.214408,
                        "api_gateway": 1.3104,
                        "database": 0.412973,
                        "messaging": 0.021062,
                    }
                }
            },
            "lambda_reports_by_function_L4": {
                "orders-checkout": {"gb_s": 43.689, "p99": 101.08, "cold": 0},
                "catalog-products": {"gb_s": 15.23, "p99": 18.77, "cold": 2},
                "warehouse-packaging": {"gb_s": 23.0, "p99": 94.19, "cold": 0},
                "payment-3p": {"gb_s": 8.78, "p99": 14.23, "cold": 1},
            },
        },
    )

    cal = CalibrationReport(
        slope_u_per_rps=0.5,
        intercept_u_pct=2.0,
        r_max_rps=100.0,
        load_points_rps={"L4": 104.0},
        steady_slos_by_point={"L4": []},
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.105,
    )

    picked, details, attr = HybridMigrationFlow._rank_d_arch_candidates_with_details(
        cands, v0_tuned, cost_above_masg=True, max_vars=2, cal=cal
    )
    assert attr["cost_shares"]["entry"] > 0.65
    assert picked[0].variant_id == "DA-ENTRY-HTTP-JWT"
    assert picked[1].variant_id == "DA-H5-GSI-SCANELIM"
    # Verify NOFLOOR was properly discounted because measured F_n == 0.0
    nofloor_row = next(r for r in details if r["variant_id"] == "DA-INT-SQS2EB-NOFLOOR")
    assert any("measured_F_n_already_zero" in r for r in nofloor_row["cost_reasons"])


def test_v6_opt_2_d_arch_ranking_elevates_perf_bottleneck_when_cost_is_ok() -> None:
    """When cost is already below M-asg and only a severe warm DB/transaction bottleneck fails SLO, perf attribution leads."""
    cands = [
        DArchCandidateSpec(
            variant_id="DA-ENTRY-MINOR",
            axis="compute_interaction_entry",
            description="Minor entry tweak",
            target_units=["catalog-products"],
            source_reason="b2_tied_candidate",
            seed_ids=["SEED-ENTRY-01"],
            priority=1,
            expected_f_n_delta_hourly_usd=0.0,
        ),
        DArchCandidateSpec(
            variant_id="DA-DATA-CHECKOUT-GSI-TXN",
            axis="h5_data_layer",
            description="Replace checkout scan + fix DynamoDB transaction contention with GSI + idempotent txn",
            target_units=["orders-checkout"],
            replacement_summary={"pattern": "gsi_and_txn"},
            source_reason="h5_data_candidate",
            seed_ids=["SEED-DATA-03"],
            priority=3,
            expected_f_n_delta_hourly_usd=0.0,
        ),
    ]

    v0_tuned = DiagnosticEvalReport(
        variant_id="v0",
        stage_tag="tuned",
        c3_passed=True,
        all_slo_passed=False,
        bottleneck_category="checkout_order",
        bottleneck_p99_ms=420.0,
        target_unit_outcome_cost_usd=0.00001,
        fixed_hourly_cost_usd=0.0,
        diagnostic_point="L4",
        points={
            "L4": [
                CategoryMetricResult(
                    category_id="checkout_order",
                    p50_ms=90.0,
                    p95_ms=260.0,
                    p99_ms=420.0,
                    p99_warm_ms=410.0,
                    dominant_tail_cause="warm_execution",
                    error_rate=0.025,
                    throughput_rps=30.0,
                    slo_passed=False,
                    slo_ratio=2.4,
                ),
            ]
        },
        component_attribution={
            "lambda_reports_by_function_L4": {
                "orders-checkout": {"gb_s": 80.0, "p99": 320.0, "cold": 0},
                "catalog-products": {"gb_s": 10.0, "p99": 15.0, "cold": 0},
            }
        },
    )

    picked, details, _ = HybridMigrationFlow._rank_d_arch_candidates_with_details(
        cands, v0_tuned, cost_above_masg=False, max_vars=1
    )
    assert picked[0].variant_id == "DA-DATA-CHECKOUT-GSI-TXN"
    top = details[0]
    assert top["perf_weight"] == 1.4
    assert top["perf_attr_score"] > 5.0


def test_worker_denied_commands_block_bulk_kill_python(tmp_path) -> None:
    import fnmatch

    from rsi_mono2esls.coord.workers import WorkerJob, worker_settings

    job = WorkerJob(
        task_id="E_INIT_v1",
        attempt=1,
        role="rsi-benchmarker",
        ws=tmp_path,
        coord_dir=tmp_path / "coord",
        system_prompt="sys",
        prompt="go",
        scope=("eval/**",),
        max_turns=10,
        timeout_s=60.0,
    )
    denied = worker_settings(job, [])["permission"]["denied_commands"]

    blocked = [
        'Get-Process python -ErrorAction SilentlyContinue | Stop-Process -Force',
        'Get-Process -Name python | kill -Force',
        'Stop-Process -Name python -Force',
        'taskkill /F /IM python.exe',
        'taskkill /f /im oh.exe',
        'pkill -f python',
    ]
    for cmd in blocked:
        assert any(fnmatch.fnmatch(cmd, pat) for pat in denied), f"Expected blocked: {cmd}"

    allowed = [
        'Stop-Process -Id 12345 -Force',
        'Stop-Process -Id 12345 -Force; python run.py',
        'taskkill /PID 12345 /F',
        'Get-Process python | Select-Object Id,StartTime',
    ]
    for cmd in allowed:
        assert not any(fnmatch.fnmatch(cmd, pat) for pat in denied), f"Expected allowed: {cmd}"


def test_v6_opt_4_and_bench_driver_canary_refresh_and_exact_burst_merge(tmp_path) -> None:
    from pathlib import Path
    from rsi_mono2esls.aws_ops.bench_driver import run_bench_sweep
    from rsi_mono2esls.aws_ops.in_region_loadgen import merge_shard_category_metrics
    from rsi_mono2esls.coord.template import load_template

    # 1. Nested merge preserves samples_ms when preserve_samples=True (no fallback_max_shard on BURST)
    s1 = {"categories": {"c1": {"count": 10, "p50_ms": 10, "p95_ms": 20, "p99_ms": 30, "samples_ms": [float(i) for i in range(1, 11)]}}}
    s2 = {"categories": {"c1": {"count": 10, "p50_ms": 50, "p95_ms": 90, "p99_ms": 100, "samples_ms": [float(i) for i in range(91, 101)]}}}
    m1 = merge_shard_category_metrics([s1], ["c1"], 10.0, preserve_samples=True)
    m2 = merge_shard_category_metrics([s2], ["c1"], 10.0, preserve_samples=True)
    assert "samples_ms" in m1["c1"] and "samples_ms" in m2["c1"]
    final_m = merge_shard_category_metrics([{"categories": m1}, {"categories": m2}], ["c1"], 20.0, preserve_samples=False)
    assert final_m["c1"]["aggregation"] == "exact_merged_samples"
    assert "samples_ms" not in final_m["c1"]

    # 2. run_bench_sweep supports tuple render_hook (scenarios, canary_specs) & burst_canary_duration_s
    seen_canary_calls: list[tuple[str, int, float]] = []

    def _render(lbl: str, rps: float, dur: float):
        return ([{"category_id": "c1", "weight": 1.0}], [{"canary_id": f"can-{lbl}"}])

    def _canary_runner(base_url: str, specs: list, dur: float):
        seen_canary_calls.append((specs[0]["canary_id"], len(specs), dur))
        return {"by_category": {}, "q2_canary_requests_total": 2}

    def _load_runner(lbl: str, rps: float, dur: float, sc: list):
        return {"total_sent": 40, "elapsed_s": dur, "categories": {"c1": {"count": 40, "p50_ms": 10, "p95_ms": 20, "p99_ms": 30, "error_rate": 0.0}}}

    run_bench_sweep(
        run_tag="t",
        base_url="http://example.test",
        points=[("L4", 10.0), ("BURST", 20.0)],
        scenarios=[{"category_id": "c1", "weight": 1.0}],
        out_dir=tmp_path / "sweep",
        duration_s=60.0,
        burst_canary_duration_s=150.0,
        render_hook=_render,
        canary_runner=_canary_runner,
        load_runner=_load_runner,
    )
    assert seen_canary_calls == [("can-L4", 1, 60.0), ("can-BURST", 1, 150.0)]

    # 3. V6-OPT-4: hybrid_ae.yaml allows loadtest/rendered/** in A4 / E_INIT_v0 / D_LOCAL_v0 / E_FULL
    tpl = load_template("hybrid_ae")
    by_id = {t.id: t for t in tpl.tasks}
    for tid in ("A4", "E_INIT_v0", "D_LOCAL_v0", "E_FULL"):
        assert "loadtest/rendered/**" in by_id[tid].scope, f"Missing loadtest/rendered/** in {tid}"

