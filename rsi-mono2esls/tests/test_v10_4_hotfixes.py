"""Regression tests for V10.4 hotfixes: snapshot DEVNULL/timeout, async_canary list delta + pool {id}, canonical F_m pricing, high-load canary gate, RDS CPU collection."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from rsi_mono2esls.aws_ops.async_canary import _run_single_canary_probe
from rsi_mono2esls.aws_ops.bench_driver import run_standard_load_point
from rsi_mono2esls.coord.checks import check_a4_calibration
from rsi_mono2esls.coord.snapshot import Shadow
from rsi_mono2esls.cost.calculator import compute_monolith_fixed_hourly_usd
from rsi_mono2esls.metrics.calibration import StepObservation, fit_calibration
from rsi_mono2esls.schemas import AsyncCanarySpec, BaselineSpec, BusinessFlowSpec, RequestCategorySpec, WorkloadProfile


def test_shadow_preview_changes_uses_devnull_and_handles_timeout(tmp_path: Path) -> None:
    sh = Shadow(tmp_path)
    (sh.git_dir).mkdir(parents=True, exist_ok=True)
    (sh.git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    seen_kwargs: list[dict] = []

    def _fake_run(cmd, **kwargs):
        seen_kwargs.append({"cmd": cmd, **kwargs})
        if "diff" in cmd:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 30))
        return subprocess.CompletedProcess(cmd, 0, stdout="new_file.txt\0", stderr="")

    with patch("rsi_mono2esls.coord.snapshot.subprocess.run", side_effect=_fake_run):
        res = sh.preview_changes("deadbeef", timeout_s=12.0)

    assert res == [("A", "new_file.txt")]
    assert len(seen_kwargs) == 2
    for call in seen_kwargs:
        assert call["stdin"] is subprocess.DEVNULL
        assert call["timeout"] == 12.0


def test_async_canary_numeric_delta_supports_list_and_pool_id() -> None:
    spec = AsyncCanarySpec(
        canary_id="pause_to_flips",
        category_id="flips_list",
        trigger_method="POST",
        trigger_path="/api/v3/checks/{code}/pause",
        poll_method="GET",
        poll_path_template="/api/v3/checks/{code}/flips/",
        expect_status=200,
        expect_json_path="flips",
        expect_numeric_delta=True,
        poll_interval_ms=25,
        timeout_s=1.0,
    )
    calls: list[tuple[str, str]] = []
    flips_state = {"items": [{"id": 1}]}

    def _caller(method: str, url: str, _hdrs: dict, _body: object, _timeout: float) -> tuple[int, str]:
        calls.append((method, url))
        if method == "POST":
            flips_state["items"].append({"id": 2})
            return 200, "{}"
        return 200, json.dumps({"flips": list(flips_state["items"])})

    clock = [0.0]

    def _clk() -> float:
        return clock[0]

    def _slp(dt: float) -> None:
        clock[0] += dt

    out = _run_single_canary_probe(
        "http://example.local",
        spec,
        _caller,
        _slp,
        _clk,
        pool_item={"code": "chk-123"},
    )
    assert out["completed"] is True
    assert calls[0] == ("GET", "http://example.local/api/v3/checks/chk-123/flips/")
    assert calls[1] == ("POST", "http://example.local/api/v3/checks/chk-123/pause")
    assert calls[2] == ("GET", "http://example.local/api/v3/checks/chk-123/flips/")

    # When list does not grow, probe must time out (never falsely pass)
    def _static_caller(method: str, _url: str, _hdrs: dict, _body: object, _timeout: float) -> tuple[int, str]:
        return 200, json.dumps({"flips": [{"id": 1}]})

    clock[0] = 0.0
    out_to = _run_single_canary_probe(
        "http://example.local",
        spec,
        _static_caller,
        _slp,
        _clk,
        pool_item={"code": "chk-456"},
    )
    assert out_to["completed"] is False
    assert out_to["outcome"] == "timeout"


def test_canonical_monolith_cost_and_a4_gates(tmp_path: Path, monkeypatch) -> None:
    base = BaselineSpec(
        instance_type="m7g.large",
        db_engine="rds-postgresql",
        db_instance_class="db.m6g.large",
        asg_min_capacity=1,
    )
    calc = compute_monolith_fixed_hourly_usd(base, storage_gb=20.0)
    expected_fm = round(0.0816 + 0.0225 + 0.171 + (20.0 * 0.10 / 730.0), 6)
    assert abs(calc["monolith_hourly_fixed_cost_usd"] - expected_fm) < 1e-5

    wl = WorkloadProfile(
        app_id="hc-test",
        frozen=True,
        categories=[
            RequestCategorySpec(category_id="ping", weight=0.7, critical_path=True),
            RequestCategorySpec(category_id="fail", weight=0.3, critical_path=True, is_async=True),
        ],
        business_flows=[BusinessFlowSpec(flow_id="f1", outcome_unit="ok", request_categories=["ping"])],
    )
    (tmp_path / "storage").mkdir()
    (tmp_path / "coord").mkdir()
    (tmp_path / "storage" / "workload_profile.json").write_text(wl.model_dump_json(), encoding="utf-8")
    (tmp_path / "storage" / "baseline_spec.json").write_text(base.model_dump_json(), encoding="utf-8")
    (tmp_path / "coord" / "run_config.json").write_text(json.dumps({"async_eval_mode": "full_async"}), encoding="utf-8")

    steps = [
        StepObservation(target_rps=20.0, achieved_rps=20.0, cpu_1m_pct=[20.0] * 10, mem_free_ratio_1m=[0.8] * 10),
        StepObservation(target_rps=80.0, achieved_rps=80.0, cpu_1m_pct=[65.0] * 10, mem_free_ratio_1m=[0.75] * 10),
    ]
    # Wrong hand-typed F_m ($0.24505 vs ~$0.27784) must be blocked
    rep_bad_price = fit_calibration(
        steps, wl, monolith_hourly_fixed_cost_usd=0.24505,
        calibration_mode="slo_relative",
        masg_async_by_point={"L1": {"fail": 1.2}, "L4": {"fail": 2.0}},
    )
    (tmp_path / "storage" / "calibration_report.json").write_text(rep_bad_price.model_dump_json(), encoding="utf-8")
    chk_price = check_a4_calibration(tmp_path)
    assert chk_price.ok is False and "V10.4-PRICE" in chk_price.summary

    # Canonical F_m passes price gate, but missing async_canary on L5/L6_15x under adaptive full_async is caught
    monkeypatch.setenv("RSI_EVAL_PROFILE", "adaptive")
    rep_ok = fit_calibration(
        steps, wl, monolith_hourly_fixed_cost_usd=calc["monolith_hourly_fixed_cost_usd"],
        calibration_mode="slo_relative",
        masg_async_by_point={"L1": {"fail": 1.2}, "L4": {"fail": 2.0}},
    )
    (tmp_path / "storage" / "calibration_report.json").write_text(rep_ok.model_dump_json(), encoding="utf-8")
    for lbl in ("L0", "L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"):
        pdir = tmp_path / "eval" / "masg_baseline" / lbl
        pdir.mkdir(parents=True)
        payload = {"load": {"mode": "adaptive_steady"}}
        if lbl == "L6_15x":
            payload["asg_scale_readiness"] = {"ok": True, "in_service_healthy": 2}
        (pdir / "point.json").write_text(json.dumps(payload), encoding="utf-8")
    chk_can = check_a4_calibration(tmp_path)
    assert chk_can.ok is False and "L5" in chk_can.summary and "L6_15x" in chk_can.summary

    # Adding async_canary to L5 and L6_15x makes check_a4_calibration pass cleanly
    for lbl in ("L5", "L6_15x"):
        pf = tmp_path / "eval" / "masg_baseline" / lbl / "point.json"
        data = json.loads(pf.read_text(encoding="utf-8"))
        data["async_canary"] = {"by_category": {"fail": {"completed_count": 10}}}
        pf.write_text(json.dumps(data), encoding="utf-8")
    assert check_a4_calibration(tmp_path).ok is True


def test_bench_driver_collects_rds_cpu_when_configured() -> None:
    seen: list[str] = []

    def _fake_load(_lbl: str, _rps: float, _dur: float, _sc: list) -> dict:
        return {"total_sent": 50, "elapsed_s": 50.0, "achieved_total_rps": 1.0, "window_start_utc": "2026-12-28T00:00:00Z", "window_end_utc": "2026-12-28T00:01:00Z", "categories": {}}

    def _fake_db(**kwargs) -> dict:
        seen.append(kwargs["rds_instance_id"])
        return {"rds_instance_id": kwargs["rds_instance_id"], "avg_1m_pct": [10.5, 11.2], "max_1m_pct": [12.0, 12.8]}

    pt = run_standard_load_point(
        run_tag="t",
        point_label="L4",
        base_url="http://example.invalid",
        target_rps=50.0,
        scenarios=[{"category_id": "browse", "weight": 1.0, "method": "GET", "path": "/"}],
        rds_instance_id="my-rds-id",
        db_cpu_collector=_fake_db,
        load_runner=_fake_load,
    )
    assert seen == ["my-rds-id"]
    assert pt["host_headroom"]["db_cpu_1m_pct"] == [10.5, 11.2]
