"""V10.8 unit tests: per-point {label} reload after reset, under-load ASG warmup,
slo_relative fraction + degraded canary gates in check_a4_calibration, and
AL2023 awscli + dynamodb:ListTables in baseline_cdk_template.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from rsi_mono2esls.aws_ops.baseline_cdk_template import generate_baseline_cdk_project
from rsi_mono2esls.aws_ops.bench_driver import run_standard_load_point
from rsi_mono2esls.cli import main as cli_main
from rsi_mono2esls.coord.checks import check_a4_calibration
from rsi_mono2esls.schemas import (
    BaselineSpec,
    BusinessFlowSpec,
    CalibrationReport,
    CategorySloEntry,
    RequestCategorySpec,
    WorkloadProfile,
)


def _write_minimal_ws(tmp_path: Path, *, load_points_rps: dict[str, float], r_max: float = 40.0) -> Path:
    (tmp_path / "storage").mkdir(parents=True, exist_ok=True)
    wp = WorkloadProfile(
        app_id="demo",
        mix_source="synthesized_core_flow",
        frozen=True,
        categories=[
            RequestCategorySpec(category_id="read", endpoints=["GET /a"], weight=0.6, critical_path=True),
            RequestCategorySpec(category_id="write", endpoints=["POST /b"], weight=0.4, critical_path=True, is_write=True, is_async=True),
        ],
        business_flows=[
            BusinessFlowSpec(flow_id="f1", outcome_unit="item", request_categories=["read", "write"], outcomes_per_request_mix=1.0)
        ],
    )
    (tmp_path / "storage" / "workload_profile.json").write_text(wp.model_dump_json(indent=2), encoding="utf-8")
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
        app_log_level="INFO",
    )
    (tmp_path / "storage" / "baseline_spec.json").write_text(bs.model_dump_json(indent=2), encoding="utf-8")
    slo_rows = [
        CategorySloEntry(category_id="read", critical_path=True, ref_p99_ms=50.0, max_allowed_p99_ms=100.0, is_async=False),
        CategorySloEntry(
            category_id="write",
            critical_path=True,
            ref_p99_ms=80.0,
            max_allowed_p99_ms=130.0,
            is_async=True,
            ref_async_s=0.25,
            max_allowed_async_s=5.0,
        ),
    ]
    cal = CalibrationReport(
        bottleneck_resource="cpu",
        memory_headroom_ok=True,
        min_observed_memory_headroom=0.9,
        slope_u_per_rps=1.5,
        intercept_u_pct=10.0,
        r_squared=0.99,
        r_max_rps=r_max,
        load_points_rps=load_points_rps,
        steady_slos_by_point={k: slo_rows for k in ("L1", "L2", "L3", "L4", "L5")},
        burst_slos_anchored_l4=slo_rows,
        monolith_hourly_fixed_cost_usd=0.1041,
        monolith_per_request_var_cost_usd=4.5e-6,
        calibration_mode="slo_relative",
    )
    (tmp_path / "storage" / "calibration_report.json").write_text(cal.model_dump_json(indent=2), encoding="utf-8")
    return tmp_path


def test_v10_8_cli_bench_sweep_reloads_label_files_after_reset(tmp_path: Path, monkeypatch):
    """--scenarios / --canary-specs with {label} are loaded AFTER --reset-cmd creates them."""
    ws = _write_minimal_ws(
        tmp_path,
        load_points_rps={"L0": 0.0, "L1": 4.0, "L2": 16.0, "L3": 26.0, "L4": 34.0, "L5": 40.0, "L6_15x": 60.0},
    )
    rendered_dir = ws / "loadtest" / "rendered"
    rendered_dir.mkdir(parents=True, exist_ok=True)
    # Create a tiny python reset script that writes scenarios_<label>.json and canary_specs_<label>.json
    reset_py = ws / "reset_point.py"
    reset_py.write_text(
        "import json, pathlib, sys\n"
        "lbl = sys.argv[1]\n"
        "d = pathlib.Path(sys.argv[2])\n"
        "(d / f'scenarios_{lbl}.json').write_text(json.dumps([{'category_id': 'read', 'weight': 1.0, 'path': f'/p/{lbl}'}]), encoding='utf-8')\n"
        "(d / f'canary_specs_{lbl}.json').write_text(json.dumps([{'canary_id': f'can_{lbl}', 'category_id': 'write', 'trigger_pool': [{'id': lbl}]}]), encoding='utf-8')\n",
        encoding="utf-8",
    )

    seen_calls: list[tuple[str, str, str]] = []

    def _fake_sweep(**kwargs):
        rh = kwargs["render_hook"]
        ch = kwargs["canary_render_hook"]
        reset_cmd = kwargs["reset_cmd"]
        from rsi_mono2esls.aws_ops.bench_driver import build_subprocess_reset_hook

        reset_hook = build_subprocess_reset_hook(reset_cmd, cwd=ws)
        for lbl, rps in kwargs["points"]:
            reset_hook(lbl)
            sc = rh(lbl, rps, 60.0)
            ca = ch(lbl, rps, 60.0)
            seen_calls.append((lbl, sc[0]["path"], ca[0]["trigger_pool"][0]["id"]))
        return {"executed_points": [p[0] for p in kwargs["points"]], "reused_points": []}

    monkeypatch.setattr("rsi_mono2esls.aws_ops.bench_driver.run_bench_sweep", _fake_sweep)
    rc = cli_main(
        [
            "bench-sweep",
            "--ws",
            str(ws),
            "--base-url",
            "http://example.invalid",
            "--scenarios",
            "loadtest/rendered/scenarios_{label}.json",
            "--canary-specs",
            "loadtest/rendered/canary_specs_{label}.json",
            "--reset-cmd",
            f'"{sys.executable}" "{reset_py}" {{label}} "{rendered_dir}"',
            "--points",
            "L1:4.0,L2:16.0",
            "--out-dir",
            str(ws / "eval" / "masg_baseline"),
        ]
    )
    assert rc == 0
    assert seen_calls == [("L1", "/p/L1", "L1"), ("L2", "/p/L2", "L2")]


def test_v10_8_under_load_asg_warmup_drives_traffic_during_scale_wait(tmp_path: Path):
    """When min_healthy_instances >= 2, warmup_runner fires concurrently while waiting for ASG scale-out."""
    warmup_calls: list[tuple[float, float]] = []
    warmup_started = threading.Event()

    def _fake_warmup(rps: float, dur: float, _scenarios: list[dict]):
        warmup_calls.append((rps, dur))
        warmup_started.set()
        time.sleep(0.05)

    def _fake_waiter(asg_name: str, min_h: int) -> dict:
        assert warmup_started.wait(timeout=2.0), "warmup traffic was not launched during ASG scale wait!"
        return {"ok": True, "timed_out": False, "in_service_healthy": min_h, "desired": min_h, "elapsed_s": 0.1}

    def _fake_load(lbl: str, rps: float, dur: float, _sc: list[dict]) -> dict:
        return {
            "achieved_total_rps": rps,
            "total_sent": 100,
            "elapsed_s": 10.0,
            "categories": {"read": {"p50_ms": 20.0, "p95_ms": 30.0, "p99_ms": 40.0, "error_rate": 0.0, "count": 100}},
        }

    res = run_standard_load_point(
        run_tag="demo",
        point_label="L6_15x",
        base_url="http://example.invalid",
        target_rps=60.0,
        scenarios=[{"category_id": "read", "weight": 1.0, "path": "/a"}],
        min_healthy_instances=2,
        asg_name="demo-asg",
        asg_waiter=_fake_waiter,
        warmup_runner=_fake_warmup,
        load_runner=_fake_load,
        cpu_collector=lambda **_: {"cpu_max_1m_pct": [55.0]},
        mem_collector=lambda **_: {"min_mem_free_ratio_1m": 0.9},
        out_path=tmp_path / "L6_15x" / "point.json",
    )
    assert res["asg_scale_readiness"]["ok"] is True
    assert res["asg_scale_readiness"]["warmup_traffic_sent"] is True
    assert res["asg_scale_readiness"]["warmup_slices"] >= 1
    assert warmup_calls and warmup_calls[0][0] == 60.0


def test_v10_8_check_a4_calibration_rejects_bad_fractions_burst_and_broken_canary(tmp_path: Path):
    # 1. BURST inside load_points_rps rejected
    ws1 = _write_minimal_ws(
        tmp_path / "w1",
        load_points_rps={"L0": 0.0, "L1": 4.0, "L2": 16.0, "L3": 26.0, "L4": 34.0, "L5": 40.0, "L6_15x": 60.0, "BURST": 60.0},
    )
    r1 = check_a4_calibration(ws1)
    assert not r1.ok and "V10.8-FRACTIONS" in r1.summary

    # 2. Hand-edited 0.25/0.50/0.75/1.00/1.25 fractions rejected
    ws2 = _write_minimal_ws(
        tmp_path / "w2",
        load_points_rps={"L0": 0.0, "L1": 10.0, "L2": 20.0, "L3": 30.0, "L4": 40.0, "L5": 50.0, "L6_15x": 60.0},
    )
    r2 = check_a4_calibration(ws2)
    assert not r2.ok and "V10.8-FRACTIONS" in r2.summary

    # 3. Canonical fractions pass, then broken 0.0 canary in L1 fails [V10.8-CANARY]
    ws3 = _write_minimal_ws(
        tmp_path / "w3",
        load_points_rps={"L0": 0.0, "L1": 4.0, "L2": 16.0, "L3": 26.0, "L4": 34.0, "L5": 40.0, "L6_15x": 60.0},
    )
    assert check_a4_calibration(ws3).ok
    for lbl in ("L0", "L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"):
        pdir = ws3 / "eval" / "masg_baseline" / lbl
        pdir.mkdir(parents=True, exist_ok=True)
        rate = 0.0 if lbl == "L1" else 1.0
        (pdir / "point.json").write_text(
            json.dumps(
                {
                    "label": lbl,
                    "target_rps": 0.0 if lbl == "L0" else 10.0,
                    "load": {"mode": "adaptive_steady"},
                    "asg_scale_readiness": {"ok": True} if lbl == "L6_15x" else None,
                    "async_canary": {"by_canary": {"canary_migrate": {"async_completion_rate": rate}}},
                }
            ),
            encoding="utf-8",
        )
    r3 = check_a4_calibration(ws3)
    assert not r3.ok and "V10.8-CANARY" in r3.summary


def test_v10_8_baseline_cdk_template_includes_awscli_and_list_tables(tmp_path: Path):
    spec = BaselineSpec(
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
        app_log_level="INFO",
    )
    generate_baseline_cdk_project(
        out_dir=tmp_path / "infra",
        run_tag="shop-test",
        app_id="shop",
        spec=spec,
        runtime="python",
        app_port=5000,
        health_path="/product",
        start_cmd="gunicorn app:app",
        dynamodb_tables=[{"name": "shop", "partitionKey": "pk", "sortKey": "sk"}],
    )
    stack_ts = (tmp_path / "infra" / "lib" / "baseline-stack.ts").read_text(encoding="utf-8")
    assert "dnf install -y awscli" in stack_ts
    assert "dynamodb:ListTables" in stack_ts


def test_v10_8_1_burst_resets_asg_to_single_instance(monkeypatch):
    """V10.8.1: reset_asg_to_single_instance scales ASG back to DesiredCapacity=1 before BURST."""
    from rsi_mono2esls.aws_ops.bench_driver import reset_asg_to_single_instance

    calls = {"set_desired": 0, "desc": 0}

    class _FakeAsg:
        def describe_auto_scaling_groups(self, AutoScalingGroupNames):
            calls["desc"] += 1
            if calls["set_desired"] == 0:
                return {"AutoScalingGroups": [{"DesiredCapacity": 2, "Instances": [{"LifecycleState": "InService"}, {"LifecycleState": "InService"}]}]}
            return {"AutoScalingGroups": [{"DesiredCapacity": 1, "Instances": [{"LifecycleState": "InService"}]}]}

        def set_desired_capacity(self, AutoScalingGroupName, DesiredCapacity, HonorCooldown):
            assert DesiredCapacity == 1 and HonorCooldown is False
            calls["set_desired"] += 1

    import boto3

    monkeypatch.setattr(boto3, "client", lambda svc, region_name="us-east-1": _FakeAsg())
    res = reset_asg_to_single_instance("demo-asg", poll_s=0.01, timeout_s=5.0)
    assert res["ok"] is True and res["scaled_down"] is True and res["in_service"] == 1 and calls["set_desired"] == 1

