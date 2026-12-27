from __future__ import annotations

import json
from pathlib import Path

from rsi_mono2esls.coord.checks import check_a3_baseline, check_a4_calibration
from rsi_mono2esls.metrics.calibration import (
    StepObservation,
    diagnose_early_wall,
    evaluate_db_rightsize,
    fit_calibration,
    next_rmax_probe_rps,
    recommend_concurrency_grid,
)
from rsi_mono2esls.schemas import BusinessFlowSpec, RequestCategorySpec, WorkloadProfile


def _workload() -> WorkloadProfile:
    return WorkloadProfile(
        app_id="linkding-test",
        categories=[
            RequestCategorySpec(category_id="browse", weight=0.6, critical_path=True),
            RequestCategorySpec(category_id="capture", weight=0.4, critical_path=True, is_async=True),
        ],
        business_flows=[
            BusinessFlowSpec(flow_id="f1", outcome_unit="bookmark_saved", request_categories=["capture"])
        ],
    )


def test_concurrency_grid_covers_languages() -> None:
    py_grid = recommend_concurrency_grid("python", vcpu=2)
    assert any(item["processes"] == 4 and item["threads"] == 2 for item in py_grid)
    assert all("uwsgi_args" in item and "gunicorn_args" in item for item in py_grid)

    node_grid = recommend_concurrency_grid("nodejs", vcpu=2)
    assert [g["workers"] for g in node_grid] == [1, 2, 4]

    java_grid = recommend_concurrency_grid("java", vcpu=2)
    assert len(java_grid) >= 3

    go_grid = recommend_concurrency_grid("go", vcpu=4)
    assert [g["gomaxprocs"] for g in go_grid] == [4, 8]


def test_next_rmax_probe_exponential_then_bisect_converges() -> None:
    # Start
    p0 = next_rmax_probe_rps([], start_rps=10.0)
    assert p0["done"] is False and p0["phase"] == "expand" and p0["next_rps"] == 10.0

    # Expand
    obs = [
        {"target_rps": 10.0, "achieved_rps": 10.0, "slo_valid": True},
        {"target_rps": 20.0, "achieved_rps": 20.0, "slo_valid": True},
        {"target_rps": 40.0, "achieved_rps": 40.0, "slo_valid": True},
    ]
    p_exp = next_rmax_probe_rps(obs, start_rps=10.0)
    assert p_exp["phase"] == "expand" and p_exp["next_rps"] == 80.0

    # Hit SLO wall at 80 -> bisect [40, 80] -> 60
    obs.append({"target_rps": 80.0, "achieved_rps": 68.0, "slo_valid": False})
    p_b1 = next_rmax_probe_rps(obs, start_rps=10.0, max_bisect_steps=4, tol_ratio=0.08)
    assert p_b1["phase"] == "bisect" and p_b1["next_rps"] == 60.0

    # Narrow down to converged
    obs.append({"target_rps": 60.0, "achieved_rps": 60.0, "slo_valid": True})
    obs.append({"target_rps": 70.0, "achieved_rps": 67.0, "slo_valid": False})
    obs.append({"target_rps": 65.0, "achieved_rps": 64.9, "slo_valid": True})
    p_done = next_rmax_probe_rps(obs, start_rps=10.0, max_bisect_steps=4, tol_ratio=0.08)
    assert p_done["done"] is True and p_done["r_max_rps"] == 64.9


def test_detects_linkding_early_wall_and_blocks_a4_gate(tmp_path: Path) -> None:
    wl = _workload()
    # Exact linkding-pg failure mode: default uWSGI 2x2 failed at 42 rps with CPU 31.25% & mem free 94.2%
    steps = [
        StepObservation(
            target_rps=12.0, achieved_rps=12.011, cpu_1m_pct=[11.76] * 3,
            mem_free_ratio_1m=[0.9423] * 3, db_cpu_1m_pct=[8.0] * 3, error_rate=0.0,
        ),
        StepObservation(
            target_rps=26.0, achieved_rps=26.002, cpu_1m_pct=[21.23] * 3,
            mem_free_ratio_1m=[0.9421] * 3, db_cpu_1m_pct=[12.0] * 3, error_rate=0.00064,
        ),
        StepObservation(
            target_rps=42.0, achieved_rps=41.976, cpu_1m_pct=[31.25] * 3,
            mem_free_ratio_1m=[0.9420] * 3, db_cpu_1m_pct=[16.0] * 3, error_rate=0.00198,
        ),
    ]
    diag = diagnose_early_wall(steps[-1])
    assert diag["early_wall_detected"] is True

    rep = fit_calibration(
        steps, wl, monolith_hourly_fixed_cost_usd=0.3663,
        calibration_mode="slo_relative",
        concurrency_config={"processes": 2, "threads": 2},
        current_db_class="db.m6g.large",
    )
    assert rep.early_wall_detected is True
    assert rep.bottleneck_resource == "concurrency_or_lock_capped"
    assert rep.db_rightsize_recommendation["status"] == "low_util_sensitivity"
    assert rep.db_rightsize_recommendation["changes_primary_baseline"] is False

    (tmp_path / "storage").mkdir()
    (tmp_path / "storage" / "calibration_report.json").write_text(
        json.dumps(rep.model_dump()), encoding="utf-8"
    )
    check = check_a4_calibration(tmp_path)
    assert check.ok is False
    assert check.detail.get("early_wall_detected") is True
    assert "早撞墙" in check.relay


def test_slo_relative_mode_anchors_to_measured_rmax_without_extrapolation() -> None:
    wl = _workload()
    steps = [
        StepObservation(
            target_rps=20.0, achieved_rps=20.0, cpu_1m_pct=[18.0] * 12,
            mem_free_ratio_1m=[0.75] * 12, db_cpu_1m_pct=[10.0] * 12, error_rate=0.0,
        ),
        StepObservation(
            target_rps=80.0, achieved_rps=80.0, cpu_1m_pct=[68.0] * 12,
            mem_free_ratio_1m=[0.65] * 12, db_cpu_1m_pct=[32.0] * 12, error_rate=0.0002,
        ),
        StepObservation(
            target_rps=100.0, achieved_rps=92.0, cpu_1m_pct=[96.0] * 12,
            mem_free_ratio_1m=[0.55] * 12, db_cpu_1m_pct=[40.0] * 12, error_rate=0.004,
        ),
    ]
    rep = fit_calibration(
        steps, wl, monolith_hourly_fixed_cost_usd=0.28,
        calibration_mode="slo_relative",
        current_db_class="db.r6g.large",
    )
    assert rep.early_wall_detected is False
    assert rep.bottleneck_resource == "cpu"
    assert rep.r_max_rps == 80.0
    assert rep.calibration_mode == "slo_relative"
    assert rep.load_points_rps["L1"] == 8.0
    assert rep.load_points_rps["L2"] == 32.0
    assert rep.load_points_rps["L3"] == 52.0
    assert rep.load_points_rps["L4"] == 68.0
    assert rep.load_points_rps["L5"] == 80.0
    assert rep.load_points_rps["L6_15x"] == 120.0
    assert rep.db_rightsize_recommendation["status"] == "healthy"


def test_evaluate_db_rightsize_cases() -> None:
    low = evaluate_db_rightsize("db.m6g.large", 18.0)
    assert low["status"] == "low_util_sensitivity"
    assert low["changes_primary_baseline"] is False
    assert low["recommended_db_class"] == "db.m6g.large"

    high = evaluate_db_rightsize("db.m6g.large", 72.0)
    assert high["status"] == "db_bound"
    assert high["action"] == "upgrade_and_recalibrate"
    assert high["recommended_db_class"] == "db.r6g.large"

    top = evaluate_db_rightsize("db.r6g.large", 72.0)
    assert top["status"] == "db_bound"
    assert top["recommended_db_class"] == "db.r6g.large"


def test_check_a3_baseline_blocks_on_disk_db_for_scalable_masg(tmp_path: Path) -> None:
    st = tmp_path / "storage"
    infra = tmp_path / "baseline_infra"
    st.mkdir()
    infra.mkdir()

    # Scalable M-asg (asgMax=4) + sqlite-on-host -> MUST fail
    (infra / "cdk.json").write_text(json.dumps({"context": {"asgMax": 4}}), encoding="utf-8")
    (st / "baseline_spec.json").write_text(
        json.dumps({"instance_type": "m7g.large", "db_engine": "sqlite-on-host", "db_instance_class": "none"}),
        encoding="utf-8",
    )
    assert check_a3_baseline(tmp_path).ok is False

    # Scalable M-asg + managed RDS PostgreSQL (symmetric db.m6g.large) -> PASS
    (st / "baseline_spec.json").write_text(
        json.dumps({"instance_type": "m7g.large", "db_engine": "rds-postgresql", "db_instance_class": "db.m6g.large"}),
        encoding="utf-8",
    )
    assert check_a3_baseline(tmp_path).ok is True

    # Native DynamoDB on-demand -> PASS
    (st / "baseline_spec.json").write_text(
        json.dumps({"instance_type": "m7g.large", "db_engine": "dynamodb", "db_instance_class": "on-demand"}),
        encoding="utf-8",
    )
    assert check_a3_baseline(tmp_path).ok is True

    # Explicit single-node exception (asgMax=1 AND external_db_unsupported=true) -> PASS
    (infra / "cdk.json").write_text(json.dumps({"context": {"asgMax": 1}}), encoding="utf-8")
    (st / "baseline_spec.json").write_text(
        json.dumps({
            "instance_type": "m7g.large",
            "db_engine": "sqlite-on-host",
            "db_instance_class": "none",
            "app_concurrency_config": {"external_db_unsupported": True},
        }),
        encoding="utf-8",
    )
    assert check_a3_baseline(tmp_path).ok is True


def test_wait_for_asg_healthy_and_skip_warmup_forwarding() -> None:
    from unittest.mock import patch

    from rsi_mono2esls.aws_ops.bench_driver import run_standard_load_point, wait_for_asg_healthy

    seq = iter([
        {"in_service_healthy": 1, "desired": 2, "total_instances": 2, "target_healthy": 1},
        {"in_service_healthy": 2, "desired": 2, "total_instances": 2, "target_healthy": 1},
        {"in_service_healthy": 2, "desired": 2, "total_instances": 2, "target_healthy": 2},
    ])
    ok_res = wait_for_asg_healthy("fake-asg", min_healthy=2, timeout_s=5.0, poll_s=0.0, probe_fn=lambda: next(seq))
    assert ok_res["ok"] is True and ok_res["timed_out"] is False and ok_res["target_healthy"] == 2

    # DB-bound timeout never raises
    to_res = wait_for_asg_healthy(
        "fake-asg",
        min_healthy=2,
        timeout_s=0.01,
        poll_s=0.0,
        probe_fn=lambda: {"in_service_healthy": 1, "desired": 1, "total_instances": 1, "target_healthy": 1},
    )
    assert to_res["ok"] is False and to_res["timed_out"] is True and to_res["in_service_healthy"] == 1

    # Verify run_standard_load_point calls asg_waiter and forwards skip_warmup_slices
    waited: list[tuple[str, int]] = []
    seen_warmup: list[int] = []

    def _fake_adaptive(**kwargs):
        seen_warmup.append(int(kwargs.get("skip_warmup_slices", -1)))
        return {"total_sent": 100, "elapsed_s": 60.0, "achieved_total_rps": 1.67, "categories": {}}

    with patch("rsi_mono2esls.aws_ops.bench_driver.run_adaptive_steady_load", side_effect=_fake_adaptive):
        pt = run_standard_load_point(
            run_tag="t",
            point_label="L6_15x",
            base_url="http://example.invalid",
            target_rps=100.0,
            scenarios=[{"category_id": "browse", "weight": 1.0, "method": "GET", "path": "/"}],
            adaptive=True,
            skip_warmup_slices=1,
            asg_name="fake-asg",
            min_healthy_instances=2,
            asg_waiter=lambda name, n: (waited.append((name, n)) or {"ok": True, "in_service_healthy": n}),
        )
    assert waited == [("fake-asg", 2)]
    assert seen_warmup == [1]
    assert pt["asg_scale_readiness"]["ok"] is True


def test_eval_profile_protocol_lock_and_a4_gate(tmp_path: Path, monkeypatch) -> None:
    import argparse

    import pytest

    from rsi_mono2esls.cli import _resolve_sweep_protocol

    # Default (unlocked): adaptive=True, skip_warmup=1, min_healthy_l6=2
    monkeypatch.delenv("RSI_EVAL_PROFILE", raising=False)
    ns = argparse.Namespace(adaptive=True, no_adaptive=False, skip_warmup_slices=1, min_healthy_l6=2, min_samples=30)
    p_def = _resolve_sweep_protocol(ns)
    assert p_def["adaptive"] is True and p_def["skip_warmup_slices"] == 1 and p_def["min_healthy_l6"] == 2

    # Locked adaptive rejects --no-adaptive
    monkeypatch.setenv("RSI_EVAL_PROFILE", "adaptive")
    ns_bad = argparse.Namespace(adaptive=True, no_adaptive=True, skip_warmup_slices=0, min_healthy_l6=0, min_samples=30)
    with pytest.raises(SystemExit):
        _resolve_sweep_protocol(ns_bad)

    # Locked paper raises min_samples floor to 200
    monkeypatch.setenv("RSI_EVAL_PROFILE", "paper")
    p_paper = _resolve_sweep_protocol(ns)
    assert p_paper["min_samples"] == 200 and p_paper["adaptive"] is True

    # check_a4_calibration rejects non-adaptive L1..L5 under RSI_EVAL_PROFILE=adaptive
    monkeypatch.setenv("RSI_EVAL_PROFILE", "adaptive")
    wl = _workload()
    steps = [
        StepObservation(
            target_rps=20.0,
            achieved_rps=20.0,
            cpu_1m_pct=[18.0] * 12,
            mem_free_ratio_1m=[0.75] * 12,
            category_async_p99_s={"capture": 0.35},
        ),
        StepObservation(
            target_rps=80.0,
            achieved_rps=80.0,
            cpu_1m_pct=[68.0] * 12,
            mem_free_ratio_1m=[0.65] * 12,
            category_async_p99_s={"capture": 0.6},
        ),
    ]
    rep = fit_calibration(
        steps,
        wl,
        monolith_hourly_fixed_cost_usd=0.28,
        calibration_mode="slo_relative",
        masg_async_by_point={"L1": {"capture": 0.35}, "L4": {"capture": 0.6}},
    )
    (tmp_path / "storage").mkdir()
    (tmp_path / "storage" / "calibration_report.json").write_text(json.dumps(rep.model_dump()), encoding="utf-8")
    for lbl in ("L0", "L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"):
        d = tmp_path / "eval" / "masg_baseline" / lbl
        d.mkdir(parents=True)
        (d / "point.json").write_text(json.dumps({"load": {"mode": "fixed_window"}}), encoding="utf-8")
    chk = check_a4_calibration(tmp_path)
    assert chk.ok is False and "adaptive_steady" in chk.relay
