"""V11 Stage A Overhaul Regression Suite (Batches 1, 2, and 3).

Covers:
  - Batch 1: 4xx error counting, PoolManager keep-alive & 4000-sample cap, per-point canary budget scaling,
    30s warmup + weighted-coverage adaptive convergence, honest ASG-aware event-driven BURST (no high-error flatline
    early stop, L2 baseline), Python threads=8 grid, negative-intercept OLS guard, degraded L6 p99 anti-self-anchoring
    guard, and automatic archived `point.json` SLO reconciliation.
  - Batch 2: `baseline_cdk_template` production defaults & shared CDK `node_modules` junction cache, `check_a2_workload`
    static/CLI/DDB-wire/canary gates, `check_a4_calibration` CPU-bound L6 scale gate, `export_eval_suite` live
    secret/endpoint auto-sanitization + `sweep_summary.json` backfill + `[V11-FREEZE-SYNC]`, and Windows Git Bash env.
  - Batch 3: Pipelined CloudWatch collection (`overlap_cw_collection`), `scan_monolith_codebase` (A1),
    `verify_a3_baseline_all` (A3), and `run_stage_a4_auto` (A4 end-to-end deterministic orchestrator).
"""
from __future__ import annotations

import json
import os
import types
from pathlib import Path
from typing import Any

import pytest

from rsi_mono2esls.aws_ops.async_canary import scale_canary_specs_for_point
from rsi_mono2esls.aws_ops.baseline_cdk_template import ensure_cached_cdk_deps, generate_baseline_cdk_project
from rsi_mono2esls.aws_ops.in_region_loadgen import (
    _PROBE_CODE,
    run_adaptive_steady_load,
    run_event_driven_burst_load,
)
from rsi_mono2esls.aws_ops.stage_a_accel import (
    run_stage_a4_auto,
    scan_monolith_codebase,
    verify_a3_baseline_all,
)
from rsi_mono2esls.coord.checks import check_a2_workload, check_a4_calibration
from rsi_mono2esls.coord.workers import detect_windows_git_bash
from rsi_mono2esls.eval_suite import export_eval_suite
from rsi_mono2esls.metrics.calibration import (
    StepObservation,
    fit_calibration,
    recommend_concurrency_grid,
    reconcile_archived_points_with_calibration,
)
from rsi_mono2esls.schemas import (
    AsyncCanarySpec,
    BaselineSpec,
    BusinessFlowSpec,
    MonolithProfile,
    RequestCategorySpec,
    WorkloadProfile,
)


def _exec_probe_module() -> types.ModuleType:
    mod = types.ModuleType("probe_v11")
    exec(_PROBE_CODE, mod.__dict__)
    return mod


def test_v11_probe_code_4xx_error_counting_max_triggers_and_sample_cap() -> None:
    mod = _exec_probe_module()

    # 1. Verify 401/404/429 count as errors by default, while explicit expected_max_status=404 succeeds
    class FakeResp:
        def __init__(self, status: int, body: bytes = b"{}"):
            self.status = status
            self.data = body
            self.headers: dict[str, str] = {}

    class FakePool:
        def request(self, method: str, url: str, body=None, headers=None, timeout=None, redirect=False):
            if "/unauth" in url:
                return FakeResp(401)
            if "/expected-miss" in url:
                return FakeResp(404)
            return FakeResp(200)

    mod._HTTP_POOL = FakePool()
    _cid1, _dur1, err_401, st_401, _cold1 = mod._one_call(
        {"category_id": "order", "method": "POST", "url": "http://example.invalid/unauth"}
    )
    assert st_401 == 401
    assert err_401 is True

    _cid2, _dur2, err_404_ok, st_404_ok, _cold2 = mod._one_call(
        {
            "category_id": "neg_lookup",
            "method": "GET",
            "url": "http://example.invalid/expected-miss",
            "expected_max_status": 404,
        }
    )
    assert st_404_ok == 404
    assert err_404_ok is False

    # 2. Verify max_triggers=3 caps async canary triggers even on a longer window
    trig_calls = [0]

    def _fake_canary_http(method: str, url: str, _headers: dict, _body, _timeout: float):
        if method == "POST":
            trig_calls[0] += 1
            return 201, json.dumps({"id": f"item-{trig_calls[0]}"})
        return 200, json.dumps({"status": "READY"})

    mod._canary_http = _fake_canary_http
    can_out = mod.handler(
        {
            "mode": "async_canary",
            "base_url": "http://example.invalid",
            "duration_s": 2.5,
            "canary_specs": [
                {
                    "canary_id": "c-cap",
                    "category_id": "order",
                    "trigger_method": "POST",
                    "trigger_path": "/orders",
                    "extract_id_path": "id",
                    "poll_path_template": "/orders/{id}",
                    "expect_json_path": "status",
                    "expect_json_equals": "READY",
                    "canary_rps": 10.0,
                    "max_triggers": 3,
                    "poll_interval_ms": 20,
                    "timeout_s": 2.0,
                }
            ],
        },
        None,
    )
    assert can_out["by_canary"]["c-cap"]["triggered"] == 3
    assert can_out["by_canary"]["c-cap"]["completed"] == 3


def test_v11_scale_canary_specs_for_point_l0_low_rps_and_steady() -> None:
    specs = [
        {"canary_id": "c1", "category_id": "cat1", "canary_rps": 1.0},
        {"canary_id": "c2", "category_id": "cat2", "canary_rps": 1.0},
    ]
    # L0 idle point: strictly capped to 3 smoke triggers per canary
    l0_specs = scale_canary_specs_for_point(specs, point_label="L0", target_rps=0.0, duration_s=45.0)
    assert all(s["max_triggers"] == 3 for s in l0_specs)

    # Low-RPS shopping-cart L1 (2.125 rps): total canary_rps scaled down to <= 5% of max(target_rps, 10) = 0.5 rps
    l1_specs = scale_canary_specs_for_point(specs, point_label="L1", target_rps=2.125, duration_s=120.0)
    total_l1_rps = sum(float(s["canary_rps"]) for s in l1_specs)
    assert total_l1_rps <= 0.5001
    assert all(10 <= int(s["max_triggers"]) <= 40 for s in l1_specs)

    # High-RPS L4 (200 rps, 240s): triggers bounded to <= 40 per canary
    l4_specs = scale_canary_specs_for_point(specs, point_label="L4", target_rps=200.0, duration_s=240.0)
    assert all(10 <= int(s["max_triggers"]) <= 40 for s in l4_specs)


def test_v11_adaptive_steady_warmup_30s_and_weighted_coverage_micro_category() -> None:
    slice_durations: list[float] = []

    def _fake_slice_runner(rps: float, dur_s: float) -> dict[str, Any]:
        slice_durations.append(dur_s)
        return {
            "target_rps": rps,
            "achieved_total_rps": rps,
            "total_sent": int(rps * dur_s),
            "total_errors": 0,
            "elapsed_s": dur_s,
            "window_start_utc": "2026-12-30T10:00:00+00:00",
            "window_end_utc": "2026-12-30T10:01:00+00:00",
            "categories": {
                # 99.5% core category gets plenty of samples; 0.5% micro category (like kutt domain_management) gets 4/slice
                "redirect": {"p50_ms": 12.0, "p95_ms": 20.0, "p99_ms": 25.0, "error_rate": 0.0, "count": 120, "errors": 0, "samples_ms": [12.0] * 100 + [25.0] * 20},
                "domain_mgmt": {"p50_ms": 30.0, "p95_ms": 40.0, "p99_ms": 45.0, "error_rate": 0.0, "count": 4, "errors": 0, "samples_ms": [30.0, 35.0, 40.0, 45.0]},
            },
        }

    scenarios = [
        {"category_id": "redirect", "weight": 0.995, "method": "GET", "path": "/r"},
        {"category_id": "domain_mgmt", "weight": 0.005, "method": "POST", "path": "/domains"},
    ]
    out = run_adaptive_steady_load(
        run_tag="v11-test",
        base_url="http://example.invalid",
        target_rps=40.0,
        scenarios=scenarios,
        slice_s=60.0,
        warmup_slice_s=30.0,
        skip_warmup_slices=1,
        max_duration_s=240.0,
        min_samples_per_category=100,
        window_runner=_fake_slice_runner,
    )
    # 1 warmup slice (30s) + 2 steady slices (60s + 60s) -> stops early on converged p99 despite 0.5% micro-category having 8 samples!
    assert slice_durations == [30.0, 60.0, 60.0]
    assert out["stop_reason"] == "converged_and_sampled"
    assert out["measured_cw_buckets"] == 2
    assert out["slices_executed"] == 3


def test_v11_event_driven_burst_rejects_high_error_flatline_and_tracks_asg_cooldown() -> None:
    # Case 1: High-error 15s timeout flatline (like coffee-v107 45% error rate) MUST NOT stop early as `scaled_and_stable`
    def _error_flatline_runner(rps: float, dur_s: float) -> dict[str, Any]:
        is_peak = rps > 50.0
        return {
            "target_rps": rps,
            "achieved_total_rps": rps,
            "total_sent": 100,
            "total_errors": 45 if is_peak else 0,
            "overall_error_rate": 0.45 if is_peak else 0.0,
            "elapsed_s": dur_s,
            "window_start_utc": "2026-12-30T10:00:00+00:00",
            "window_end_utc": "2026-12-30T10:01:00+00:00",
            "categories": {
                "order": {
                    "p50_ms": 15000.0 if is_peak else 25.0,
                    "p95_ms": 15000.0 if is_peak else 40.0,
                    "p99_ms": 15000.0 if is_peak else 50.0,
                    "error_rate": 0.45 if is_peak else 0.0,
                    "count": 100,
                    "errors": 45 if is_peak else 0,
                    "samples_ms": [15000.0 if is_peak else 25.0] * 100,
                }
            },
        }

    err_probe_calls = [0]

    def _err_cap_probe() -> dict[str, Any]:
        err_probe_calls[0] += 1
        # Initial probe = 1 instance; peak & cooldown stay at 2 instances (honest ASG 300s cooldown)
        if err_probe_calls[0] == 1:
            return {"running": 1, "desired": 1, "max_capacity": 4}
        return {"running": 2, "desired": 2, "max_capacity": 4}

    out_err = run_event_driven_burst_load(
        run_tag="v11-burst-err",
        base_url="http://example.invalid",
        baseline_rps=20.0,
        peak_rps=150.0,
        scenarios=[{"category_id": "order", "weight": 1.0}],
        slice_s=60.0,
        peak_max_s=180.0,
        cooldown_max_s=120.0,
        capacity_probe=_err_cap_probe,
        window_runner=_error_flatline_runner,
    )
    assert out_err["peak_stop_reason"] == "peak_max_reached"
    assert out_err["cooldown_stop_reason"] == "asg_cooldown_window_completed"

    # Case 2: Clean low-error scale-out 1 -> 2 converges `scaled_and_stable`, then scale-in 2 -> 1 reports `returned_to_baseline_capacity`
    phase_calls = [0]

    def _dynamic_cap_probe() -> dict[str, Any]:
        phase_calls[0] += 1
        # Initial probe = 1 instance; peak probes = 2 instances; cooldown probes = 1 instance
        if phase_calls[0] == 1:
            return {"running": 1, "desired": 1, "max_capacity": 4}
        if phase_calls[0] <= 3:
            return {"running": 2, "desired": 2, "max_capacity": 4}
        return {"running": 1, "desired": 1, "max_capacity": 4}

    def _clean_runner(rps: float, dur_s: float) -> dict[str, Any]:
        return {
            "target_rps": rps,
            "achieved_total_rps": rps,
            "total_sent": 100,
            "total_errors": 0,
            "overall_error_rate": 0.0,
            "elapsed_s": dur_s,
            "window_start_utc": "2026-12-30T10:00:00+00:00",
            "window_end_utc": "2026-12-30T10:01:00+00:00",
            "categories": {
                "order": {
                    "p50_ms": 20.0,
                    "p95_ms": 35.0,
                    "p99_ms": 42.0,
                    "error_rate": 0.0,
                    "count": 100,
                    "errors": 0,
                    "samples_ms": [20.0] * 95 + [42.0] * 5,
                }
            },
        }

    out_ok = run_event_driven_burst_load(
        run_tag="v11-burst-ok",
        base_url="http://example.invalid",
        baseline_rps=40.0,
        peak_rps=150.0,
        scenarios=[{"category_id": "order", "weight": 1.0}],
        slice_s=60.0,
        peak_max_s=360.0,
        cooldown_max_s=180.0,
        capacity_probe=_dynamic_cap_probe,
        window_runner=_clean_runner,
    )
    assert out_ok["peak_stop_reason"] == "scaled_and_stable"
    assert out_ok["peak_slices"] == 2
    assert out_ok["cooldown_stop_reason"] == "returned_to_baseline_capacity"
    assert out_ok["initial_instances"] == 1
    assert out_ok["peak_instances"] == 2
    assert out_ok["end_instances"] == 1


def test_v11_fit_calibration_degraded_l6_guard_negative_intercept_and_reconciliation(tmp_path: Path) -> None:
    # 1. Python concurrency grid includes threads=8 & gunicorn_args
    py_grid = recommend_concurrency_grid("python", vcpu=2)
    assert any(item["threads"] == 8 and "--threads 8" in item["gunicorn_args"] for item in py_grid)

    # 2. Negative OLS intercept guard + degraded L6_15x p99 anti-self-anchoring guard
    wl = WorkloadProfile(
        app_id="ab",
        frozen=True,
        categories=[RequestCategorySpec(category_id="book", weight=1.0, critical_path=True, is_async=True, async_kind="eventual_decouplable")],
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="booking", request_categories=["book"], outcomes_per_request_mix=1.0)],
        async_canary_specs=[
            AsyncCanarySpec(
                canary_id="c-book",
                category_id="book",
                async_kind="eventual_decouplable",
                trigger_method="POST",
                trigger_path="/bookings",
                extract_id_path="id",
                poll_path_template="/bookings/{id}",
            )
        ],
    )
    # High-load steep slope that would otherwise have negative intercept (-20% at 0 rps): (50 -> 15%, 100 -> 65%)
    steps = [
        StepObservation(target_rps=50.0, achieved_rps=50.0, cpu_1m_pct=[15.0], mem_free_ratio_1m=[0.8], category_p99_ms={"book": 80.0}),
        StepObservation(target_rps=100.0, achieved_rps=100.0, cpu_1m_pct=[65.0], mem_free_ratio_1m=[0.75], category_p99_ms={"book": 120.0}),
    ]
    cal = fit_calibration(
        steps=steps,
        workload=wl,
        monolith_hourly_fixed_cost_usd=0.11,
        calibration_mode="slo_relative",
        masg_p99_by_point={
            "L1": {"book": 60.0},
            "L4": {"book": 100.0},
            "L5": {"book": 120.0},
            "L6_15x": {"book": 4243.0},  # Degraded unscaled/queued spike like airline-booking-v12!
        },
        masg_async_by_point={"L1": {"book": 0.3}, "L4": {"book": 0.5}, "L6_15x": {"book": 28.0}},
    )
    assert cal.intercept_u_pct >= 0.0
    l6_slo = cal.steady_slos_by_point["L6_15x"][0]
    # Guard clamps degraded L6_15x ref_p99_ms (4243.0ms) to 2.0 * L4 (200.0ms), max_allowed = 300.0ms (NOT 6364.5ms!)
    assert l6_slo.ref_p99_ms == 200.0
    assert l6_slo.max_allowed_p99_ms == 300.0

    # 3. reconcile_archived_points_with_calibration updates stale archived point.json verdicts
    ws = tmp_path / "ws"
    l4_file = ws / "eval" / "masg_baseline" / "L4" / "point.json"
    l4_file.parent.mkdir(parents=True, exist_ok=True)
    l4_file.write_text(
        json.dumps(
            {
                "label": "L4",
                "target_rps": cal.load_points_rps["L4"],
                "all_slo_passed": False,
                "load": {
                    "categories": {
                        "book": {
                            "p50_ms": 40.0,
                            "p95_ms": 80.0,
                            "p99_ms": 105.0,
                            "error_rate": 0.0,
                            "throughput_rps": cal.load_points_rps["L4"],
                            "count": 200,
                            "async_completion_p99_s": 0.5,
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    reconciled = reconcile_archived_points_with_calibration(ws, cal)
    assert "L4" in reconciled
    updated_l4 = json.loads(l4_file.read_text(encoding="utf-8"))
    assert updated_l4["all_slo_passed"] is True


def test_v11_baseline_cdk_production_defaults_and_deps_cache(tmp_path: Path) -> None:
    spec = BaselineSpec(instance_type="m7g.large", instance_vcpu=2, db_engine="postgresql", db_instance_class="db.m6g.large")
    infra_dir = tmp_path / "baseline_infra"
    res = generate_baseline_cdk_project(
        infra_dir,
        spec,
        run_tag="v11-app",
        app_id="shop",
        runtime="nodejs",
        runtime_version="22",
        postgres_mode="rds",
    )
    assert res["ok"] is True
    stack_ts = (infra_dir / "lib" / "baseline-stack.ts").read_text(encoding="utf-8")
    assert "StandardOutput=append:/var/log/monolith-access.log" in stack_ts
    assert "/etc/logrotate.d/monolith" in stack_ts
    assert "LimitNOFILE=65536" in stack_ts
    assert "rsi-node-cluster.cjs" in stack_ts
    assert "rsi-node-keepalive.cjs" in stack_ts
    assert "65000" in stack_ts and "66000" in stack_ts
    assert "RdsInstanceId" in stack_ts
    cdk_ctx = json.loads((infra_dir / "cdk.json").read_text(encoding="utf-8"))["context"]
    assert cdk_ctx["envVars"]["AUTH_DEV_MODE"] == "false"
    assert len(cdk_ctx["envVars"]["JWT_SECRET_KEY"]) >= 32

    # Verify shared CDK deps directory junction cache links in <50ms without npm install when cache is warm
    cache_root = tmp_path / "cdk_cache"
    pkg_bytes = (infra_dir / "package.json").read_bytes()
    import hashlib

    pkg_hash = hashlib.sha256(pkg_bytes).hexdigest()[:12]
    fake_cached_cdk = cache_root / pkg_hash / "node_modules" / "aws-cdk-lib"
    fake_cached_cdk.mkdir(parents=True)
    (fake_cached_cdk / "index.js").write_text("module.exports = {};\n", encoding="utf-8")

    link_res = ensure_cached_cdk_deps(infra_dir, cache_root=cache_root, install_if_missing=False)
    assert link_res["ok"] is True
    assert link_res["linked_from_cache"] is True
    assert (infra_dir / "node_modules" / "aws-cdk-lib" / "index.js").is_file()


def test_v11_a2_preflight_gates_a4_l6_gate_and_eval_suite_sanitization(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "storage" / "stage_reports").mkdir(parents=True)
    (ws / "tests" / "functional").mkdir(parents=True)
    (ws / "seed_data").mkdir(parents=True)
    (ws / "loadtest").mkdir(parents=True)

    # 1. [V11-A2-CANARY-COV]: 2 async categories where `checkout` (async_kind set) lacks a canary MUST fail check_a2_workload
    wl_missing_can = WorkloadProfile(
        app_id="shop",
        frozen=True,
        categories=[
            RequestCategorySpec(category_id="sync_browse", weight=0.6, critical_path=True, is_async=False),
            RequestCategorySpec(category_id="notify", weight=0.1, critical_path=False, is_async=True, async_kind="monolith_async"),
            RequestCategorySpec(category_id="checkout", weight=0.3, critical_path=True, is_async=True, async_kind="eventual_decouplable"),
        ],
        business_flows=[
            BusinessFlowSpec(flow_id="f1", outcome_unit="order", request_categories=["checkout"], outcomes_per_request_mix=0.3),
            BusinessFlowSpec(flow_id="f2", outcome_unit="alert", request_categories=["notify"], outcomes_per_request_mix=0.1),
        ],
        async_canary_specs=[
            AsyncCanarySpec(
                canary_id="c-not",
                category_id="notify",
                async_kind="monolith_async",
                trigger_method="POST",
                trigger_path="/notify",
                extract_id_path="id",
                poll_path_template="/notify/{id}",
            )
        ],
    )
    (ws / "storage" / "workload_profile.json").write_text(wl_missing_can.model_dump_json(), encoding="utf-8")
    chk1 = check_a2_workload(ws)
    assert not chk1.ok and "V11-A2-CANARY-COV" in chk1.summary

    # Add missing checkout canary, test [V11-A2-RUNNER] when only run_all.py exists
    wl_ok = wl_missing_can.model_copy(
        update={
            "async_canary_specs": [
                *wl_missing_can.async_canary_specs,
                AsyncCanarySpec(
                    canary_id="c-chk",
                    category_id="checkout",
                    async_kind="eventual_decouplable",
                    trigger_method="POST",
                    trigger_path="/checkout",
                    extract_id_path="orderId",
                    poll_path_template="/orders/{id}",
                ),
            ]
        }
    )
    (ws / "storage" / "workload_profile.json").write_text(wl_ok.model_dump_json(), encoding="utf-8")
    (ws / "tests" / "functional" / "run_all.py").write_text("print('hi')\n", encoding="utf-8")
    chk2 = check_a2_workload(ws)
    assert not chk2.ok and "V11-A2-RUNNER" in chk2.summary

    # Add proper run_tests.py using tempfile, then test [V11-A2-DDB-WIRE] on raw batch_write_item
    (ws / "tests" / "functional" / "run_tests.py").write_text(
        "import tempfile\nOUT = tempfile.gettempdir() + '/report.json'\n", encoding="utf-8"
    )
    (ws / "seed_data" / "bad_seed.py").write_text(
        "import boto3\nboto3.client('dynamodb').batch_write_item(RequestItems={'T': [{'PutRequest': {'Item': {'id': '1'}}}]})\n",
        encoding="utf-8",
    )
    chk3 = check_a2_workload(ws)
    assert not chk3.ok and "V11-A2-DDB-WIRE" in chk3.summary

    # Fix seed script to use Table.batch_writer(), then test [V11-A2-PREPARE-CLI]
    (ws / "seed_data" / "bad_seed.py").unlink()
    (ws / "seed_data" / "reset.py").write_text(
        "import boto3\n# uses boto3.resource('dynamodb').Table('T').batch_writer()\n", encoding="utf-8"
    )
    (ws / "loadtest" / "prepare_point.py").write_text("print('missing flags')\n", encoding="utf-8")
    chk4 = check_a2_workload(ws)
    assert not chk4.ok and "V11-A2-PREPARE-CLI" in chk4.summary

    (ws / "loadtest" / "prepare_point.py").write_text(
        "# CLI: --base-url --label --target-rps --duration --pool-size --out-dir --skip-reset\n", encoding="utf-8"
    )
    chk5 = check_a2_workload(ws)
    assert chk5.ok, chk5.summary

    # 2. [V11-A4-L6-SCALE] + export_eval_suite auto-sanitization & [V11-FREEZE-SYNC]
    mp = MonolithProfile(app_id="shop", language="nodejs", framework="express", endpoints=[{"id": "E1", "method": "POST", "path": "/checkout"}])
    bs = BaselineSpec(
        region="us-east-1", primary_az="us-east-1a", secondary_subnet_az="us-east-1b",
        instance_type="m7g.large", instance_vcpu=2, instance_memory_gb=8.0, arm64_used=True,
        db_engine="dynamodb", db_instance_class="on-demand", asg_min_capacity=1, asg_target_utilization_pct=70.0,
    )
    steps = [
        StepObservation(target_rps=20.0, achieved_rps=20.0, cpu_1m_pct=[25.0], mem_free_ratio_1m=[0.8]),
        StepObservation(target_rps=60.0, achieved_rps=60.0, cpu_1m_pct=[68.0], mem_free_ratio_1m=[0.75]),
    ]
    cal = fit_calibration(steps, wl_ok, 0.1041, calibration_mode="slo_relative", masg_async_by_point={"L1": {"checkout": 0.2}})
    (ws / "storage" / "monolith_profile.json").write_text(mp.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "baseline_spec.json").write_text(bs.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "calibration_report.json").write_text(cal.model_dump_json(), encoding="utf-8")

    for lbl in ("L0", "L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"):
        pdir = ws / "eval" / "masg_baseline" / lbl
        pdir.mkdir(parents=True, exist_ok=True)
        pd: dict[str, Any] = {
            "label": lbl,
            "target_rps": 0.0 if lbl == "L0" else float(cal.load_points_rps.get(lbl, cal.load_points_rps["L6_15x"])),
            "load": {
                "mode": "event_driven_burst" if lbl == "BURST" else "adaptive_steady",
                "categories": {"checkout": {"p99_ms": 40.0, "count": 100}, "notify": {"p99_ms": 30.0, "count": 50}},
            },
            "async_canary": {
                "by_canary": {
                    "c-chk": {"triggered": 15, "async_completion_rate": 1.0},
                    "c-not": {"triggered": 15, "async_completion_rate": 1.0},
                }
            },
        }
        if lbl == "L6_15x":
            pd["asg_scale_readiness"] = {"ok": False, "in_service_healthy": 1}
        (pdir / "point.json").write_text(json.dumps(pd), encoding="utf-8")

    # CPU-bound L6_15x with in_service_healthy=1 MUST fail check_a4_calibration!
    chk_a4_unscaled = check_a4_calibration(ws)
    assert not chk_a4_unscaled.ok and "V11-A4-L6-SCALE" in chk_a4_unscaled.summary

    # Fix L6_15x scale readiness, inject live JWT + ELB URL + AWS account ARN into seed_data/keys.json, and test stale A4.json
    l6_p = ws / "eval" / "masg_baseline" / "L6_15x" / "point.json"
    l6_d = json.loads(l6_p.read_text(encoding="utf-8"))
    l6_d["asg_scale_readiness"] = {"ok": True, "in_service_healthy": 2}
    l6_p.write_text(json.dumps(l6_d), encoding="utf-8")
    assert check_a4_calibration(ws).ok

    fake_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyLTEyMzQ1Njc4OTAifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    (ws / "seed_data" / "keys.json").write_text(
        json.dumps(
            {
                "token": fake_jwt,
                "alb": "http://rsi-shop-alb-123456789.us-east-1.elb.amazonaws.com/api",
                "role_arn": "arn:aws:iam::295488948091:role/rsi-shop-role",
            }
        ),
        encoding="utf-8",
    )

    # Stale load_points_rps in A4.json MUST be blocked by [V11-FREEZE-SYNC]
    (ws / "storage" / "stage_reports" / "A4.json").write_text(
        json.dumps(
            {
                "status": "COMPLETE",
                "calibration_headline": {
                    "r_max_rps": cal.r_max_rps,
                    "load_points_rps": {**cal.load_points_rps, "L4": cal.load_points_rps["L4"] + 25.0},
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="V11-FREEZE-SYNC"):
        export_eval_suite(ws, tmp_path / "suite_stale_a4")

    # Sync A4.json and verify clean freeze + automatic sanitization + sweep_summary.json backfill
    (ws / "storage" / "stage_reports" / "A4.json").write_text(
        json.dumps(
            {
                "status": "COMPLETE",
                "calibration_headline": {"r_max_rps": cal.r_max_rps, "load_points_rps": dict(cal.load_points_rps)},
            }
        ),
        encoding="utf-8",
    )
    suite_out = tmp_path / "suite_clean"
    manifest = export_eval_suite(ws, suite_out)
    assert manifest["frozen"] is True
    assert (suite_out / "eval" / "masg_baseline" / "sweep_summary.json").is_file()
    scrubbed_keys = (suite_out / "seed_data" / "keys.json").read_text(encoding="utf-8")
    assert fake_jwt not in scrubbed_keys
    assert ".elb.amazonaws.com" not in scrubbed_keys
    assert "295488948091" not in scrubbed_keys
    assert "<REDACTED_JWT_REFRESH_AT_RUNTIME>" in scrubbed_keys
    assert "000000000000" in scrubbed_keys


def test_v11_git_bash_detection_and_stage_a_accelerators_a1_a3_a4(tmp_path: Path) -> None:
    if os.name == "nt":
        gb = detect_windows_git_bash()
        if Path(r"C:\Program Files\Git\bin\bash.exe").is_file():
            assert gb is not None and gb.name.lower() == "bash.exe"

    # 1. Stage A1 deterministic scanner
    mono = tmp_path / "monolith"
    (mono / "src").mkdir(parents=True)
    (mono / "package.json").write_text(
        json.dumps(
            {
                "name": "ecommerce-demo",
                "engines": {"node": ">=20"},
                "dependencies": {"express": "^4.19.0", "@aws-sdk/client-dynamodb": "^3.0.0", "jsonwebtoken": "^9.0.0", "sharp": "^0.33.0"},
                "scripts": {"start": "node src/app.js"},
            }
        ),
        encoding="utf-8",
    )
    (mono / "src" / "app.js").write_text(
        """
const express = require('express');
const jwt = require('jsonwebtoken');
const { SendMessageCommand } = require('@aws-sdk/client-sqs');
const app = express();
const ORDERS_TABLE = process.env.ORDERS_TABLE;
app.get('/health', (req, res) => res.json({ ok: true }));
app.post('/api/orders', (req, res) => res.status(201).json({ id: '1' }));
setInterval(() => {}, 60000);
""",
        encoding="utf-8",
    )
    scan_res = scan_monolith_codebase(mono)
    assert scan_res["ok"] is True
    assert scan_res["language"] == "nodejs"
    assert scan_res["framework"] == "express"
    assert "sharp" in scan_res["native_or_heavy_packages"]
    assert "dynamodb" in scan_res["database_engines_detected"]
    assert "ORDERS_TABLE" in scan_res["table_or_env_hints"]
    assert "stateless_jwt" in scan_res["auth_signals_detected"]
    assert scan_res["discovered_routes_count"] == 2
    assert len(scan_res["monolith_async_clues"]) >= 2

    # 2. Stage A3 all-in-one verifier + Stage A4 deterministic end-to-end auto-orchestrator
    ws = tmp_path / "ws_auto"
    (ws / "storage" / "stage_reports").mkdir(parents=True)
    (ws / "baseline_infra" / "cdk.out").mkdir(parents=True)
    (ws / "loadtest" / "rendered").mkdir(parents=True)
    (ws / "tests" / "functional").mkdir(parents=True)

    mp = MonolithProfile(
        app_id="ecom",
        language="nodejs",
        framework="express",
        endpoints=[
            {"id": "E1", "method": "GET", "path": "/api/products"},
            {"id": "E2", "method": "POST", "path": "/api/orders"},
        ],
    )
    wl = WorkloadProfile(
        app_id="ecom",
        frozen=True,
        categories=[
            RequestCategorySpec(category_id="browse", weight=0.8, critical_path=True, is_async=False),
            RequestCategorySpec(category_id="checkout", weight=0.2, critical_path=True, is_async=True, async_kind="monolith_async"),
        ],
        business_flows=[
            BusinessFlowSpec(flow_id="purchase", outcome_unit="order", request_categories=["checkout"], outcomes_per_request_mix=0.2)
        ],
        async_canary_specs=[
            AsyncCanarySpec(
                canary_id="c-order",
                category_id="checkout",
                async_kind="monolith_async",
                trigger_method="POST",
                trigger_path="/api/orders",
                extract_id_path="id",
                poll_path_template="/api/orders/{id}",
            )
        ],
    )
    bs = BaselineSpec(
        region="us-east-1",
        primary_az="us-east-1a",
        secondary_subnet_az="us-east-1b",
        instance_type="m7g.large",
        instance_vcpu=2,
        instance_memory_gb=8.0,
        arm64_used=True,
        db_engine="dynamodb",
        db_instance_class="on-demand",
        asg_min_capacity=1,
        asg_target_utilization_pct=70.0,
        background_worker_mode="external_queue",
    )
    (ws / "storage" / "monolith_profile.json").write_text(mp.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "workload_profile.json").write_text(wl.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "baseline_spec.json").write_text(bs.model_dump_json(), encoding="utf-8")
    (ws / "tests" / "functional" / "run_tests.py").write_text(
        "import tempfile\nOUT = tempfile.gettempdir() + '/rep.json'\n", encoding="utf-8"
    )
    (ws / "loadtest" / "prepare_point.py").write_text(
        "# CLI: --base-url --label --target-rps --duration --pool-size --out-dir --skip-reset canary_specs\n",
        encoding="utf-8",
    )
    (ws / "baseline_infra" / "cdk_outputs.json").write_text(
        json.dumps(
            {
                "rsi-ecom-baseline": {
                    "AlbUrl": "http://example.invalid",
                    "AsgName": "rsi-ecom-asg",
                    "CwNamespace": "RSI/Baseline",
                    "TablesJson": json.dumps({"orders": "rsi-ecom-orders"}),
                }
            }
        ),
        encoding="utf-8",
    )
    # Minimal compliant CFN template in baseline_infra/cdk.out
    (ws / "baseline_infra" / "cdk.out" / "rsi-ecom-baseline.template.json").write_text(
        json.dumps(
            {
                "Resources": {
                    "LT": {"Type": "AWS::EC2::LaunchTemplate", "Properties": {"LaunchTemplateData": {"InstanceType": "m7g.large"}}},
                    "ASG": {"Type": "AWS::AutoScaling::AutoScalingGroup", "Properties": {"MinSize": "1", "MaxSize": "4"}},
                }
            }
        ),
        encoding="utf-8",
    )

    a3_verdict = verify_a3_baseline_all(
        ws,
        http_probe_fn=lambda _url: (200, ""),
        telemetry_probe_fn=lambda _asg, _ns, _reg: {
            "asg_in_service": 1,
            "alb_healthy_targets": 1,
            "ec2_cpu_datapoints": 3,
            "cwagent_mem_datapoints": 3,
        },
        smoke_runner_fn=lambda _ws, _url, rep_p, _cov_p: {"ok": True, "report_path": str(rep_p)},
    )
    assert a3_verdict["ok"] is True
    assert (ws / "storage" / "cdk_compliance.json").is_file()
    assert not (ws / "tests" / "functional" / "report.json").exists()

    # Run Stage A4 end-to-end deterministic auto-orchestrator with mocked probes & pipelined CW overlap
    def _mock_reset(lbl: str, rps: float, _dur: float) -> None:
        (ws / "loadtest" / "rendered" / f"scenarios_{lbl}.json").write_text(
            json.dumps(
                [
                    {"category_id": "browse", "weight": 0.8, "method": "GET", "path": "/api/products"},
                    {"category_id": "checkout", "weight": 0.2, "method": "POST", "path": "/api/orders"},
                ]
            ),
            encoding="utf-8",
        )
        (ws / "loadtest" / "rendered" / f"canary_specs_{lbl}.json").write_text(
            json.dumps([sp.model_dump() for sp in wl.async_canary_specs]),
            encoding="utf-8",
        )

    def _mock_load(lbl: str, rps: float, dur_s: float, _scens: list[dict[str, Any]]) -> dict[str, Any]:
        # Simulate SLO wall above 100 rps during single-instance M-ref probing
        over_wall = lbl.startswith("PROBE_") and rps > 100.0
        return {
            "mode": "event_driven_burst" if lbl == "BURST" else "adaptive_steady",
            "target_rps": rps,
            "achieved_rps": rps * (0.65 if over_wall else 1.0),
            "achieved_total_rps": rps * (0.65 if over_wall else 1.0),
            "total_sent": max(1, int(rps * dur_s)),
            "overall_error_rate": 0.12 if over_wall else 0.0,
            "window_start_utc": "2026-12-30T10:00:00+00:00",
            "window_end_utc": "2026-12-30T10:01:00+00:00",
            "categories": {
                "browse": {"p50_ms": 15.0, "p95_ms": 30.0, "p99_ms": 45.0, "error_rate": 0.0, "throughput_rps": rps * 0.8, "count": 160},
                "checkout": {"p50_ms": 35.0, "p95_ms": 70.0, "p99_ms": 6200.0 if over_wall else 95.0, "error_rate": 0.12 if over_wall else 0.0, "throughput_rps": rps * 0.2, "count": 110},
            },
        }

    last_rps_Holder = [40.0]

    def _mock_load_tracked(lbl: str, rps: float, dur_s: float, scens: list[dict[str, Any]]) -> dict[str, Any]:
        last_rps_Holder[0] = rps
        return _mock_load(lbl, rps, dur_s, scens)

    a4_res = run_stage_a4_auto(
        ws,
        start_rps=40.0,
        max_probe_steps=5,
        overlap_cw=True,
        golden_runner_fn=lambda _ws, _url, rep_p, _cov_p: {"ok": True, "report_path": str(rep_p)},
        asg_pin_fn=lambda asg_n, mn, mx, ds: {"asg": asg_n, "min": mn, "max": mx, "desired": ds},
        reset_runner_fn=_mock_reset,
        load_probe_fn=_mock_load_tracked,
        cpu_collector=lambda **_kw: {"avg_1m_pct": [min(95.0, round(0.75 * last_rps_Holder[0], 2))]},
        mem_collector=lambda **_kw: {"mem_free_ratio_1m": [0.65]},
        dynamodb_collector=lambda **_kw: {"total_rru": 5000.0, "total_wru": 1000.0, "dynamodb_var_cost_usd": 0.00125, "per_request_var_cost_usd": 0.0000005},
    )
    assert a4_res["ok"] is True, a4_res
    assert set(a4_res["executed_points"]) == {"L0", "L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"}
    assert check_a4_calibration(ws).ok

    # Verify pipelined CW telemetry was written into point.json AND suite freezes cleanly with zero human edits!
    l4_pt = json.loads((ws / "eval" / "masg_baseline" / "L4" / "point.json").read_text(encoding="utf-8"))
    assert "host_headroom" in l4_pt
    assert l4_pt["per_request_var_cost_usd"] > 0.0
    assert l4_pt["all_slo_passed"] is True

    frozen_manifest = export_eval_suite(ws, tmp_path / "frozen_ecom_v11")
    assert frozen_manifest["frozen"] is True
    assert frozen_manifest["async_eval_mode"] == "full_async"


def test_v11_1_one_shot_disjoint_partition_and_dynamic_uuid_seq() -> None:
    from rsi_mono2esls.aws_ops.in_region_loadgen import _partition_scenarios_disjoint

    # 1. Verify disjoint partitioning across 5 adaptive slices (proportional durations) & 3 shards -> 0% overlap + preserved weight
    scenarios = [{"category_id": "browse", "weight": 0.8, "method": "GET", "path": "/books"}] + [
        {"category_id": "pkg_start", "weight": 0.2 / 50.0, "method": "POST", "path": f"/pkg/{i}/start", "one_shot": True}
        for i in range(50)
    ]
    durs = [30.0, 60.0, 60.0, 60.0, 60.0]
    seen_paths: set[str] = set()
    for s_idx in range(len(durs)):
        part = _partition_scenarios_disjoint(scenarios, len(durs), s_idx, part_weights=durs)
        pkg_items = [x for x in part if x["category_id"] == "pkg_start"]
        assert abs(sum(x["weight"] for x in pkg_items) - 0.2) < 1e-6
        for it in pkg_items:
            assert it["path"] not in seen_paths, f"Duplicate one-shot ID across slices: {it['path']}"
            seen_paths.add(it["path"])
    assert len(seen_paths) == 50

    shard_paths: set[str] = set()
    for sh in range(3):
        sp = _partition_scenarios_disjoint(scenarios, 3, sh)
        pkg_items = [x for x in sp if x["category_id"] == "pkg_start"]
        assert abs(sum(x["weight"] for x in pkg_items) - 0.2) < 1e-6
        for it in pkg_items:
            assert it["path"] not in shard_paths
            shard_paths.add(it["path"])
    assert len(shard_paths) == 50

    # 2. Verify _PROBE_CODE consumes one-shot category entries sequentially (0 duplicates) and expands {{uuid}}/{{seq}}
    mod = _exec_probe_module()
    seen_urls: list[str] = []
    seen_bodies: list[dict[str, Any]] = []

    class FakeResp:
        def __init__(self):
            self.status = 200
            self.data = b"{}"
            self.headers: dict[str, str] = {}

    class FakePool:
        def request(self, method: str, url: str, body=None, headers=None, timeout=None, redirect=False):
            seen_urls.append(url)
            if body:
                seen_bodies.append(json.loads(body.decode("utf-8")))
            return FakeResp()

    mod._HTTP_POOL = FakePool()
    out = mod.handler(
        {
            "base_url": "http://example.invalid",
            "target_rps": 10.0,
            "duration_s": 1.0,
            "scenarios": [
                {
                    "category_id": "pkg_start",
                    "weight": 0.1,
                    "method": "POST",
                    "path": f"/pkg/{i}/start",
                    "body": {"email": "u-{{uuid}}-{{seq}}@bench.test"},
                }
                for i in range(10)
            ],
        },
        None,
    )
    assert out["categories"]["pkg_start"]["count"] == 10
    assert out["categories"]["pkg_start"]["error_rate"] == 0.0
    # Strictly without-replacement: all 10 paths and all 10 {{uuid}} emails are distinct!
    assert len(set(seen_urls)) == 10
    emails = [b["email"] for b in seen_bodies]
    assert len(set(emails)) == 10 and all("{{" not in e for e in emails)


def test_v11_1_adaptive_15ms_noise_floor_and_ddb_float_gate_and_eval_tmp(tmp_path: Path) -> None:
    from rsi_mono2esls.coord.dispatcher import ALWAYS_ALLOWED

    assert "eval/tmp/**" in ALWAYS_ALLOWED

    # 1. Fast app with 5ms jitter (22ms -> 27ms = 22.7% > 8%) MUST still converge at 2 slices via 15ms noise floor!
    call_n = [0]

    def _jitter_runner(rps: float, dur_s: float) -> dict[str, Any]:
        call_n[0] += 1
        p99_v = 22.0 if call_n[0] % 2 == 0 else 27.0
        return {
            "target_rps": rps,
            "achieved_total_rps": rps,
            "total_sent": 200,
            "elapsed_s": dur_s,
            "window_start_utc": "2026-12-30T10:00:00+00:00",
            "window_end_utc": "2026-12-30T10:01:00+00:00",
            "categories": {
                "book_detail": {
                    "p50_ms": 8.0,
                    "p95_ms": 15.0,
                    "p99_ms": p99_v,
                    "error_rate": 0.0,
                    "count": 200,
                    "samples_ms": [8.0] * 195 + [p99_v] * 5,
                }
            },
        }

    out = run_adaptive_steady_load(
        run_tag="v11-1-jitter",
        base_url="http://example.invalid",
        target_rps=100.0,
        scenarios=[{"category_id": "book_detail", "weight": 1.0, "method": "GET", "path": "/books/1"}],
        slice_s=60.0,
        warmup_slice_s=30.0,
        skip_warmup_slices=1,
        max_duration_s=240.0,
        min_samples_per_category=100,
        window_runner=_jitter_runner,
    )
    assert out["stop_reason"] == "converged_and_sampled"
    assert out["measured_cw_buckets"] == 2

    # 2. [V11-A2-DDB-FLOAT] catches json.load + batch_writer without Decimal
    ws = tmp_path / "ws_ddb_float"
    (ws / "storage").mkdir(parents=True)
    (ws / "seed_data").mkdir(parents=True)
    wl = WorkloadProfile(
        app_id="book",
        frozen=True,
        categories=[RequestCategorySpec(category_id="browse", weight=1.0, critical_path=True, is_async=False)],
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="view", request_categories=["browse"], outcomes_per_request_mix=1.0)],
    )
    (ws / "storage" / "workload_profile.json").write_text(wl.model_dump_json(), encoding="utf-8")
    (ws / "seed_data" / "seed_ddb.py").write_text(
        "import json, boto3\ndata = json.load(open('books.json'))\nwith boto3.resource('dynamodb').Table('B').batch_writer() as b:\n    b.put_item(Item=data[0])\n",
        encoding="utf-8",
    )
    chk_bad = check_a2_workload(ws)
    assert not chk_bad.ok and "V11-A2-DDB-FLOAT" in chk_bad.summary

    (ws / "seed_data" / "seed_ddb.py").write_text(
        "import json, boto3\nfrom decimal import Decimal\ndata = json.load(open('books.json'), parse_float=Decimal)\nwith boto3.resource('dynamodb').Table('B').batch_writer() as b:\n    b.put_item(Item=data[0])\n",
        encoding="utf-8",
    )
    assert check_a2_workload(ws).ok


def test_v11_1_stage_a4_auto_real_cw_keys_strict_rmax_and_masg_refit(tmp_path: Path) -> None:
    ws = tmp_path / "ws_a4_v11_1"
    (ws / "storage" / "stage_reports").mkdir(parents=True)
    (ws / "baseline_infra").mkdir(parents=True)
    (ws / "loadtest" / "rendered").mkdir(parents=True)

    wl = WorkloadProfile(
        app_id="book",
        frozen=True,
        categories=[RequestCategorySpec(category_id="browse", weight=1.0, critical_path=True, is_async=False)],
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="view", request_categories=["browse"], outcomes_per_request_mix=1.0)],
    )
    bs = BaselineSpec(
        region="us-east-1",
        primary_az="us-east-1a",
        secondary_subnet_az="us-east-1b",
        instance_type="m7g.large",
        instance_vcpu=2,
        instance_memory_gb=8.0,
        arm64_used=True,
        db_engine="dynamodb",
        db_instance_class="on-demand",
        asg_min_capacity=1,
        asg_target_utilization_pct=70.0,
    )
    (ws / "storage" / "workload_profile.json").write_text(wl.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "baseline_spec.json").write_text(bs.model_dump_json(), encoding="utf-8")
    (ws / "baseline_infra" / "cdk_outputs.json").write_text(
        json.dumps({"rsi-book": {"AlbUrl": "http://example.invalid", "AsgName": "book-asg", "CwNamespace": "RSI/Baseline"}}),
        encoding="utf-8",
    )
    (ws / "loadtest" / "scenarios.json").write_text(
        json.dumps([{"category_id": "browse", "weight": 1.0, "method": "GET", "path": "/api/books"}]),
        encoding="utf-8",
    )

    last_rps = [100.0]

    def _mock_load(lbl: str, rps: float, dur_s: float, _scens: list[dict[str, Any]]) -> dict[str, Any]:
        last_rps[0] = rps
        # Simulate bookstore knee: <= 200 rps healthy (p99=120ms, err=0), > 200 rps degraded (p99=3200ms, err=0.05)
        over = lbl.startswith("PROBE_") and rps > 200.0
        return {
            "mode": "event_driven_burst" if lbl == "BURST" else "adaptive_steady",
            "target_rps": rps,
            "achieved_total_rps": rps * (0.85 if over else 1.0),
            "total_sent": max(1, int(rps * dur_s)),
            "window_start_utc": "2026-12-30T10:00:00+00:00",
            "window_end_utc": "2026-12-30T10:01:00+00:00",
            "categories": {
                "browse": {
                    "p50_ms": 20.0,
                    "p95_ms": 60.0,
                    "p99_ms": 3200.0 if over else 120.0,
                    "error_rate": 0.05 if over else 0.0,
                    "errors": 5 if over else 0,
                    "count": 100,
                    "throughput_rps": rps * (0.85 if over else 1.0),
                }
            },
        }

    # Return REAL key `cpu_avg_1m_pct` (like collect_asg_1m_cpu_metrics!) and distinct real memory headroom 0.94
    a4_res = run_stage_a4_auto(
        ws,
        start_rps=100.0,
        max_probe_steps=5,
        skip_golden=True,
        overlap_cw=True,
        asg_pin_fn=lambda a, mn, mx, ds: {"asg": a, "min": mn, "max": mx, "desired": ds},
        load_probe_fn=_mock_load,
        cpu_collector=lambda **_kw: {"cpu_avg_1m_pct": [round(4.0 + 0.30 * last_rps[0], 2)]},
        mem_collector=lambda **_kw: {"mem_free_ratio_1m": [0.94]},
    )
    assert a4_res["ok"] is True, a4_res
    # Strict knee gate MUST reject 3200ms/5%-error probes above 200 rps!
    assert a4_res["r_max_rps"] <= 205.0
    cal = json.loads((ws / "storage" / "calibration_report.json").read_text(encoding="utf-8"))
    # Real CW telemetry (NOT fake [45.0] / [0.55] placeholders!)
    assert cal["min_observed_memory_headroom"] == 0.94
    assert abs(cal["intercept_u_pct"] - 4.0) < 2.0
    assert abs(cal["slope_u_per_rps"] - 0.30) < 0.02
    probes = json.loads((ws / "eval" / "masg_baseline" / "_rmax_probes.json").read_text(encoding="utf-8"))["probes"]
    over_probes = [p for p in probes if p["target_rps"] > 200.0]
    assert over_probes and all(p["slo_valid"] is False and p["error_rate"] == 0.05 for p in over_probes)

