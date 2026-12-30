"""V10.5 unit tests for root-cause fixes surfaced during kutt-v10-a Stage A."""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ConnectionClosedError

from rsi_mono2esls.aws_ops.baseline_cdk_template import generate_baseline_cdk_project
from rsi_mono2esls.aws_ops.bench_driver import _padded_utc_window
from rsi_mono2esls.aws_ops.in_region_loadgen import run_in_region_open_loop_load
from rsi_mono2esls.coord.checks import check_a2_workload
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


def _sample_workload(*, empty_body: bool = False) -> WorkloadProfile:
    return WorkloadProfile(
        app_id="kutt-test",
        frozen=True,
        categories=[
            RequestCategorySpec(category_id="redir", weight=0.8, critical_path=True, is_async=True),
            RequestCategorySpec(category_id="prot", weight=0.2, critical_path=True, is_async=True),
        ],
        business_flows=[
            BusinessFlowSpec(flow_id="f1", outcome_unit="click", request_categories=["redir", "prot"], outcomes_per_request_mix=1.0),
        ],
        async_canary_specs=[
            AsyncCanarySpec(
                canary_id="ac-prot",
                category_id="prot",
                trigger_method="POST",
                trigger_path="/api/v2/links/{id}/protected",
                trigger_body={"password": "" if empty_body else "{password}"},
                poll_path_template="/api/v2/links?search={address}",
                expect_numeric_delta=True,
            ),
        ],
    )


def test_v10_5_check_a2_rejects_empty_canary_trigger_body_literal(tmp_path: Path) -> None:
    (tmp_path / "storage").mkdir(parents=True)
    (tmp_path / "storage" / "workload_profile.json").write_text(
        _sample_workload(empty_body=True).model_dump_json(indent=2), encoding="utf-8"
    )
    res_bad = check_a2_workload(tmp_path)
    assert not res_bad.ok
    assert "V10.5-CANARY" in res_bad.summary
    assert "ac-prot.password" in res_bad.summary

    (tmp_path / "storage" / "workload_profile.json").write_text(
        _sample_workload(empty_body=False).model_dump_json(indent=2), encoding="utf-8"
    )
    res_ok = check_a2_workload(tmp_path)
    assert res_ok.ok


def test_v10_5_calibration_preserves_l6_and_moderate_async_p99() -> None:
    wl = _sample_workload(empty_body=False)
    steps = [
        StepObservation(target_rps=30.0, achieved_rps=30.0, cpu_1m_pct=[15.0], mem_free_ratio_1m=[0.9], category_p99_ms={"redir": 200.0, "prot": 500.0}),
        StepObservation(target_rps=110.0, achieved_rps=110.0, cpu_1m_pct=[55.0], mem_free_ratio_1m=[0.88], category_p99_ms={"redir": 400.0, "prot": 700.0}),
    ]
    cal = fit_calibration(
        steps,
        wl,
        monolith_hourly_fixed_cost_usd=0.27784,
        masg_async_by_point={
            "L1": {"redir": 14.668, "prot": 13.982},
            "L2": {"redir": 2.606, "prot": 1.996},
            "L3": {"redir": 3.160, "prot": 2.884},
            "L4": {"redir": 4.433, "prot": 2.930},
            "L5": {"redir": 3.727, "prot": 3.576},
            "L6_15x": {"redir": 13.925, "prot": 17.119},
        },
        calibration_mode="slo_relative",
    )
    # Must NOT clamp L6_15x or L1 below M-asg's own measurements
    assert "L6_15x.redir" not in cal.degraded_anchor_overrides
    assert "L6_15x.prot" not in cal.degraded_anchor_overrides
    assert "L1.redir" not in cal.degraded_anchor_overrides
    l6_map = {r.category_id: r for r in cal.steady_slos_by_point["L6_15x"]}
    assert l6_map["redir"].max_allowed_async_s >= 13.925 * 2.0 - 0.01
    assert l6_map["prot"].max_allowed_async_s >= 17.119 * 2.0 - 0.01


def test_v10_5_in_region_loadgen_retries_transient_shard_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    class FakeLambda:
        def invoke(self, FunctionName: str, Payload: bytes):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionClosedError(endpoint_url="https://lambda.us-east-1.amazonaws.com")
            body = json.dumps({
                "total_sent": 100,
                "elapsed_s": 10.0,
                "categories": {"redir": {"samples_ms": [10.0, 20.0, 30.0], "errors": 0, "count": 100}},
            }).encode("utf-8")
            return {"Payload": io.BytesIO(body)}

    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda _s: None)
    res = run_in_region_open_loop_load(
        "unit-test",
        "http://example.invalid",
        10.0,
        10.0,
        [{"category_id": "redir", "weight": 1.0, "method": "GET", "path": "/"}],
        max_shard_retries=2,
        lambda_client=FakeLambda(),
    )
    assert calls["n"] == 2
    assert res["total_sent"] == 100


def test_v10_5_baseline_cdk_template_hardened_bootstrap_and_grace(tmp_path: Path) -> None:
    spec = BaselineSpec(
        region="us-east-1",
        primary_az="us-east-1a",
        secondary_subnet_az="us-east-1b",
        instance_type="m7g.large",
        instance_vcpu=2,
        instance_memory_gb=8.0,
        arm64_used=True,
        db_engine="rds-postgresql",
        db_instance_class="db.m6g.large",
        asg_min_capacity=1,
        asg_target_utilization_pct=70.0,
        app_log_level="INFO",
    )
    generate_baseline_cdk_project(
        tmp_path,
        spec,
        run_tag="t105",
        app_id="kutt",
        app_port=3000,
        health_path="/api/v2/health",
        start_cmd="node server/server.js --production",
        runtime="nodejs",
        runtime_version="22",
        pre_start_cmd="npm run migrate",
        postgres_mode="rds",
    )
    stack_ts = (tmp_path / "lib" / "baseline-stack.ts").read_text(encoding="utf-8")
    assert "global-bundle.pem" in stack_ts
    assert "NODE_EXTRA_CA_CERTS=/etc/ssl/rds-ca.pem" in stack_ts
    assert "grace: cdk.Duration.seconds(600)" in stack_ts
    # monolith.service must be written BEFORE preStartCmd runs non-fatally
    assert stack_ts.index("/etc/systemd/system/monolith.service") < stack_ts.index("monolith-prestart.log")
    verify_py = (tmp_path / "scripts" / "verify_baseline.py").read_text(encoding="utf-8")
    assert "alb_healthy_targets" in verify_py


def test_v10_5_asymmetric_cw_padding() -> None:
    s, e = _padded_utc_window({
        "window_start_utc": "2026-12-29T10:00:00+00:00",
        "window_end_utc": "2026-12-29T10:04:00+00:00",
    })
    assert s == "2026-12-29T09:59:45+00:00"
    assert e == "2026-12-29T10:04:45+00:00"


def test_v10_5_export_eval_suite_rejects_stale_a4_json(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "storage" / "stage_reports").mkdir(parents=True)
    mp = MonolithProfile(
        app_id="kutt-t", language="nodejs", framework="express",
        endpoints=[{"id": "E1", "method": "GET", "path": "/health"}],
    )
    wl = _sample_workload(empty_body=False)
    bs = BaselineSpec(
        region="us-east-1", primary_az="us-east-1a", secondary_subnet_az="us-east-1b",
        instance_type="m7g.large", instance_vcpu=2, instance_memory_gb=8.0, arm64_used=True,
        db_engine="rds-postgresql", db_instance_class="db.m6g.large", asg_min_capacity=1,
        asg_target_utilization_pct=70.0, app_log_level="INFO",
    )
    steps = [
        StepObservation(target_rps=30.0, achieved_rps=30.0, cpu_1m_pct=[15.0], mem_free_ratio_1m=[0.9], category_p99_ms={"redir": 200.0, "prot": 500.0}),
        StepObservation(target_rps=110.0, achieved_rps=110.0, cpu_1m_pct=[55.0], mem_free_ratio_1m=[0.88], category_p99_ms={"redir": 400.0, "prot": 700.0}),
    ]
    cal = fit_calibration(
        steps, wl, 0.27784, calibration_mode="slo_relative",
        masg_async_by_point={"L1": {"redir": 2.0, "prot": 2.5}, "L4": {"redir": 3.0, "prot": 3.5}},
    )
    (ws / "storage" / "monolith_profile.json").write_text(mp.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "workload_profile.json").write_text(wl.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "baseline_spec.json").write_text(bs.model_dump_json(), encoding="utf-8")
    (ws / "storage" / "calibration_report.json").write_text(cal.model_dump_json(), encoding="utf-8")

    # Partial A4.json must block freeze
    (ws / "storage" / "stage_reports" / "A4.json").write_text(
        json.dumps({"status": "partial", "calibration_headline": {"r_max_rps": 110.0}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="V10.5-FREEZE"):
        export_eval_suite(ws, tmp_path / "suite_bad1")

    # Stale r_max_rps must block freeze
    (ws / "storage" / "stage_reports" / "A4.json").write_text(
        json.dumps({"status": "COMPLETE", "calibration_headline": {"r_max_rps": 32.3}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="V10.5-FREEZE"):
        export_eval_suite(ws, tmp_path / "suite_bad2")

    # Matching COMPLETE A4.json passes
    (ws / "storage" / "stage_reports" / "A4.json").write_text(
        json.dumps({"status": "COMPLETE", "calibration_headline": {"r_max_rps": cal.r_max_rps}}), encoding="utf-8"
    )
    manifest = export_eval_suite(ws, tmp_path / "suite_ok")
    assert manifest["frozen"] is True
