"""V10.7 unit tests: in-region Lambda async canary mode, DynamoDB RRU/WRU variable cost, and [V10.7-FREEZE] gate."""
from __future__ import annotations

import io
import json
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from rsi_mono2esls.aws_ops.bench_driver import collect_dynamodb_consumed_capacity, run_standard_load_point
from rsi_mono2esls.aws_ops.in_region_loadgen import _PROBE_CODE, run_in_region_async_canary_probe
from rsi_mono2esls.eval_suite import export_eval_suite
from rsi_mono2esls.metrics.calibration import StepObservation, fit_calibration
from rsi_mono2esls.schemas import (
    AsyncCanarySpec,
    BaselineSpec,
    BusinessFlowSpec,
    MonolithProfile,
    RequestCategorySpec,
    WorkloadProfile,
)


def test_v10_7_probe_code_async_canary_mode_in_process() -> None:
    mod = types.ModuleType("probe_mod")
    exec(_PROBE_CODE, mod.__dict__)

    calls: list[tuple[str, str]] = []

    def _fake_http(method: str, url: str, _headers: dict, _body, _timeout: float):
        calls.append((method, url))
        if method == "POST" and "/bookings" in url:
            return 201, json.dumps({"bookingId": "b-123"})
        if method == "GET" and "/bookings/b-123" in url:
            return 200, json.dumps({"id": "b-123", "status": "CONFIRMED"})
        if method == "GET" and "/loyalty/u1" in url:
            n = sum(1 for m, u in calls if m == "GET" and "/loyalty/u1" in u)
            return 200, json.dumps({"points": 10 if n == 1 else 160})
        if method == "POST" and "/loyalty/u1/points" in url:
            return 200, json.dumps({"ok": True})
        return 404, "{}"

    mod._canary_http = _fake_http
    out = mod.handler(
        {
            "mode": "async_canary",
            "base_url": "http://example.invalid",
            "duration_s": 1.0,
            "canary_specs": [
                {
                    "canary_id": "c-book",
                    "category_id": "booking_checkout",
                    "trigger_method": "POST",
                    "trigger_path": "/bookings",
                    "extract_id_path": "bookingId",
                    "poll_path_template": "/bookings/{id}",
                    "expect_json_path": "status",
                    "expect_json_equals": "CONFIRMED",
                    "canary_rps": 1.0,
                    "poll_interval_ms": 50,
                    "timeout_s": 5.0,
                },
                {
                    "canary_id": "c-loy",
                    "category_id": "loyalty_adjust",
                    "trigger_method": "POST",
                    "trigger_path": "/loyalty/{cid}/points",
                    "poll_path_template": "/loyalty/{cid}",
                    "expect_json_path": "points",
                    "expect_numeric_delta": True,
                    "canary_rps": 1.0,
                    "poll_interval_ms": 50,
                    "timeout_s": 5.0,
                    "trigger_pool": [{"cid": "u1"}],
                },
            ],
        },
        None,
    )
    assert out["execution_location"] == "in_region_lambda"
    assert out["by_canary"]["c-book"]["async_completion_rate"] == 1.0
    assert out["by_canary"]["c-loy"]["async_completion_rate"] == 1.0
    assert out["q2_canary_requests_total"] == 5  # book(2) + loy(prepoll+trig+poll=3)


def test_v10_7_run_in_region_async_canary_wrapper_and_bench_driver_default(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class FakeLambda:
        def invoke(self, FunctionName: str, Payload: bytes):
            seen["fn"] = FunctionName
            seen["payload"] = json.loads(Payload.decode("utf-8"))
            return {
                "Payload": io.BytesIO(
                    json.dumps({
                        "by_canary": {"c1": {"async_completion_rate": 1.0, "triggered": 2}},
                        "by_category": {"booking_checkout": {"async_completion_p50_s": 0.04, "async_completion_p99_s": 0.09, "async_completion_rate": 1.0}},
                        "q2_canary_requests_total": 4,
                    }).encode("utf-8")
                )
            }

    out = run_in_region_async_canary_probe(
        "demo",
        "http://example.invalid",
        [{"canary_id": "c1", "category_id": "booking_checkout"}],
        5.0,
        lambda_client=FakeLambda(),
    )
    assert out["execution_location"] == "in_region_lambda"
    assert seen["payload"]["mode"] == "async_canary"

    # Verify run_standard_load_point routes to in-region canary by default when load_runner is None
    called = {"in_region": 0}
    monkeypatch.setattr(
        "rsi_mono2esls.aws_ops.bench_driver.run_in_region_open_loop_load",
        lambda **kw: {
            "target_rps": kw["target_rps"],
            "achieved_total_rps": kw["target_rps"],
            "total_sent": 100,
            "elapsed_s": 10.0,
            "window_start_utc": "2026-12-30T10:00:00+00:00",
            "window_end_utc": "2026-12-30T10:01:00+00:00",
            "categories": {"booking_checkout": {"p50_ms": 10.0, "p95_ms": 20.0, "p99_ms": 30.0, "error_rate": 0.0, "count": 100}},
        },
    )

    def _fake_in_region_can(_run_tag, _url, _specs, _dur, **_kw):
        called["in_region"] += 1
        return {
            "by_canary": {"c1": {"async_completion_rate": 1.0, "triggered": 2}},
            "by_category": {"booking_checkout": {"async_completion_p50_s": 0.03, "async_completion_p99_s": 0.08, "async_completion_rate": 1.0}},
            "q2_canary_requests_total": 4,
            "execution_location": "in_region_lambda",
        }

    monkeypatch.setattr("rsi_mono2esls.aws_ops.bench_driver.run_in_region_async_canary_probe", _fake_in_region_can)
    pt = run_standard_load_point(
        run_tag="demo",
        point_label="L1",
        base_url="http://example.invalid",
        target_rps=10.0,
        scenarios=[{"category_id": "booking_checkout", "weight": 1.0}],
        canary_specs=[{"canary_id": "c1", "category_id": "booking_checkout"}],
    )
    assert called["in_region"] == 1
    assert pt["async_canary"]["execution_location"] == "in_region_lambda"


def test_v10_7_dynamodb_consumed_capacity_cost() -> None:
    cw = MagicMock()

    def _stats(**kwargs):
        if kwargs["MetricName"] == "ConsumedReadCapacityUnits":
            return {"Datapoints": [{"Sum": 1_000_000.0}]}
        return {"Datapoints": [{"Sum": 100_000.0}]}

    cw.get_metric_statistics.side_effect = _stats
    res = collect_dynamodb_consumed_capacity(
        table_names=["T-Flight", "T-Loyalty"],
        start_utc="2026-12-30T10:00:00+00:00",
        end_utc="2026-12-30T10:02:00+00:00",
        total_sent=10_000,
        prices={"dynamodb": {"on_demand_rru_per_million": 0.125, "on_demand_wru_per_million": 0.625}},
        cw_client=cw,
    )
    # 2 tables * (1M RRU * 0.125 + 0.1M WRU * 0.625) = 2 * (0.125 + 0.0625) = 0.375
    assert res["total_rru"] == 2_000_000.0
    assert res["total_wru"] == 200_000.0
    assert abs(res["dynamodb_var_cost_usd"] - 0.375) < 1e-6
    assert abs(res["per_request_var_cost_usd"] - 0.0000375) < 1e-9


def test_v10_7_export_eval_suite_rejects_degraded_or_missing_canaries(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "storage" / "stage_reports").mkdir(parents=True)
    mp = MonolithProfile(app_id="ab", language="python", framework="flask", endpoints=[{"id": "E1", "method": "GET", "path": "/flights"}])
    wl = WorkloadProfile(
        app_id="ab",
        frozen=True,
        categories=[RequestCategorySpec(category_id="book", weight=1.0, critical_path=True, is_async=True)],
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="booking", request_categories=["book"], outcomes_per_request_mix=1.0)],
        async_canary_specs=[
            AsyncCanarySpec(
                canary_id="c-book",
                category_id="book",
                trigger_method="POST",
                trigger_path="/bookings",
                extract_id_path="id",
                poll_path_template="/bookings/{id}",
                requires_external_network=False,
            )
        ],
    )
    bs = BaselineSpec(
        region="us-east-1", primary_az="us-east-1a", secondary_subnet_az="us-east-1b",
        instance_type="m7g.large", instance_vcpu=2, instance_memory_gb=8.0, arm64_used=True,
        db_engine="dynamodb", db_instance_class="on-demand", asg_min_capacity=1,
        asg_target_utilization_pct=70.0, app_log_level="INFO",
    )
    steps = [
        StepObservation(target_rps=30.0, achieved_rps=30.0, cpu_1m_pct=[15.0], mem_free_ratio_1m=[0.9], category_p99_ms={"book": 50.0}),
        StepObservation(target_rps=100.0, achieved_rps=100.0, cpu_1m_pct=[55.0], mem_free_ratio_1m=[0.88], category_p99_ms={"book": 90.0}),
    ]
    cal = fit_calibration(
        steps, wl, 0.1041, calibration_mode="slo_relative",
        masg_async_by_point={"L1": {"book": 0.2}, "L4": {"book": 0.4}},
    )
    (ws / "storage" / "monolith_profile.json").write_text(mp.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "workload_profile.json").write_text(wl.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "baseline_spec.json").write_text(bs.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "calibration_report.json").write_text(cal.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "stage_reports" / "A4.json").write_text(
        json.dumps({"status": "COMPLETE", "calibration_headline": {"r_max_rps": cal.r_max_rps}}), encoding="utf-8"
    )

    # Seed all 8 points with degraded L1 canary (0.13) -> MUST block freeze
    for lbl in ("L0", "L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"):
        pdir = ws / "eval" / "masg_baseline" / lbl
        pdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "label": lbl,
            "target_rps": 0.0 if lbl == "L0" else 10.0,
            "load": {"mode": "event_driven_burst" if lbl == "BURST" else "adaptive_steady", "categories": {"book": {"p99_ms": 50.0}}},
            "async_canary": {"by_canary": {"c-book": {"triggered": 30, "async_completion_rate": 0.13 if lbl == "L1" else 1.0}}},
        }
        if lbl == "L6_15x":
            payload["asg_scale_readiness"] = {"ok": True, "in_service_healthy": 2}
        (pdir / "point.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="V10\\.7-FREEZE|V10\\.8-CANARY"):
        export_eval_suite(ws, tmp_path / "suite_bad")

    # Fix L1 canary to 1.0, and verify L6_15x genuine overload (0.76) is allowed while 0.0 is blocked
    (ws / "eval" / "masg_baseline" / "L1" / "point.json").write_text(
        json.dumps({
            "label": "L1",
            "target_rps": 10.0,
            "load": {"mode": "adaptive_steady", "categories": {"book": {"p99_ms": 50.0}}},
            "async_canary": {"by_canary": {"c-book": {"triggered": 30, "async_completion_rate": 1.0}}},
        }),
        encoding="utf-8",
    )
    (ws / "eval" / "masg_baseline" / "L6_15x" / "point.json").write_text(
        json.dumps({
            "label": "L6_15x",
            "target_rps": 150.0,
            "load": {"mode": "adaptive_steady", "categories": {"book": {"p99_ms": 120.0}}},
            "asg_scale_readiness": {"ok": True, "in_service_healthy": 2},
            "async_canary": {"by_canary": {"c-book": {"triggered": 30, "async_completion_rate": 0.76}}},
        }),
        encoding="utf-8",
    )
    manifest = export_eval_suite(ws, tmp_path / "suite_ok")
    assert manifest["frozen"] is True


def test_v10_7_1_ensure_in_region_probe_skips_matching_sha() -> None:
    import base64
    import hashlib
    from rsi_mono2esls.aws_ops.in_region_loadgen import _build_probe_zip, ensure_in_region_probe

    sha = base64.b64encode(hashlib.sha256(_build_probe_zip()).digest()).decode("ascii")
    lam = MagicMock()
    lam.get_function.return_value = {"Configuration": {"CodeSha256": sha}}
    fn = ensure_in_region_probe("demo", lambda_client=lam, iam_client=MagicMock())
    assert fn == "rsi-loadprobe-demo"
    lam.update_function_code.assert_not_called()
