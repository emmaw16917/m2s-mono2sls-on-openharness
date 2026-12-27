"""Unit tests for V10.2 async fairness contract (`full_async` default, CLI-only `--sync-only`, A2/A3/A4 gates)."""
from __future__ import annotations

import json
from pathlib import Path

from rsi_mono2esls.coord.checks import check_a2_workload, check_a3_baseline, check_a4_calibration
from rsi_mono2esls.coord.dispatcher import Dispatcher
from rsi_mono2esls.eval_suite import export_eval_suite


def _write_basic_a2(ws: Path, *, requires_external: bool = False, trigger_body: dict | None = None) -> None:
    (ws / "storage").mkdir(parents=True, exist_ok=True)
    (ws / "storage" / "workload_profile.json").write_text(
        json.dumps(
            {
                "app_id": "linkding",
                "frozen": True,
                "categories": [
                    {"category_id": "browse", "endpoints": ["GET /api/bookmarks/"], "weight": 0.8, "critical_path": True},
                    {"category_id": "create", "endpoints": ["POST /api/bookmarks/"], "weight": 0.2, "critical_path": True, "is_write": True, "is_async": True},
                ],
                "business_flows": [{"flow_id": "f1", "outcome_unit": "bookmark", "request_categories": ["create"], "outcomes_per_request_mix": 0.2}],
                "async_canary_specs": [
                    {
                        "canary_id": "c1",
                        "category_id": "create",
                        "trigger_path": "/api/bookmarks/",
                        "trigger_body": trigger_body or {"url": "https://example.org/a"},
                        "extract_id_path": "id",
                        "poll_path_template": "/api/bookmarks/{id}/",
                        "expect_json_path": "status",
                        "expect_json_equals": "ready",
                        "requires_external_network": requires_external,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def _write_basic_a3(ws: Path, *, worker_mode: str = "db_leader_lock", extra: dict | None = None) -> None:
    (ws / "storage").mkdir(parents=True, exist_ok=True)
    payload = {
        "instance_type": "m7g.large",
        "instance_vcpu": 2,
        "instance_memory_gb": 8.0,
        "db_engine": "rds-postgresql",
        "db_instance_class": "db.m6g.large",
        "asg_target_utilization_pct": 70.0,
        "background_worker_mode": worker_mode,
    }
    if extra:
        payload.update(extra)
    (ws / "storage" / "baseline_spec.json").write_text(json.dumps(payload), encoding="utf-8")


def _write_basic_a4(ws: Path, *, ref_async_s: float | None = 0.25) -> None:
    (ws / "storage").mkdir(parents=True, exist_ok=True)
    row = {
        "category_id": "create",
        "critical_path": True,
        "ref_p99_ms": 60.0,
        "max_allowed_p99_ms": 110.0,
        "is_async": True,
        "ref_async_s": ref_async_s,
        "max_allowed_async_s": 10.0,
    }
    (ws / "storage" / "calibration_report.json").write_text(
        json.dumps(
            {
                "slope_u_per_rps": 0.2,
                "intercept_u_pct": 1.0,
                "r_max_rps": 100.0,
                "load_points_rps": {"L0": 0.0, "L1": 10.0, "L2": 30.0, "L3": 60.0, "L4": 80.0, "L5": 100.0},
                "steady_slos_by_point": {"L1": [row], "L4": [row]},
                "burst_slos_anchored_l4": [row],
                "monolith_hourly_fixed_cost_usd": 0.28,
            }
        ),
        encoding="utf-8",
    )


def _lock_mode(ws: Path, mode: str) -> None:
    (ws / "coord").mkdir(parents=True, exist_ok=True)
    (ws / "coord" / "run_config.json").write_text(json.dumps({"async_eval_mode": mode}), encoding="utf-8")


def test_full_async_gates_block_shortcuts_and_allow_fair_baseline(tmp_path: Path) -> None:
    # External-only canary rejected under full_async
    ws_ext = tmp_path / "ext"
    _lock_mode(ws_ext, "full_async")
    _write_basic_a2(ws_ext, requires_external=True)
    r_ext = check_a2_workload(ws_ext)
    assert not r_ext.ok and "V10.2-ASYNC" in r_ext.summary

    # .invalid placeholder domain rejected under full_async
    ws_inv = tmp_path / "inv"
    _lock_mode(ws_inv, "full_async")
    _write_basic_a2(ws_inv, requires_external=False, trigger_body={"url": "https://rsi-seed.invalid/a"})
    r_inv = check_a2_workload(ws_inv)
    assert not r_inv.ok and ".invalid" in r_inv.summary

    # Disabled background worker rejected under full_async (both explicit field and legacy free-text flag)
    ws_dis = tmp_path / "dis"
    _lock_mode(ws_dis, "full_async")
    _write_basic_a2(ws_dis)
    _write_basic_a3(ws_dis, worker_mode="disabled_sync_only")
    assert not check_a3_baseline(ws_dis).ok

    ws_leg = tmp_path / "leg"
    _lock_mode(ws_leg, "full_async")
    _write_basic_a2(ws_leg)
    _write_basic_a3(ws_leg, worker_mode="none", extra={"app_concurrency_config": {"background_tasks": "disabled (LD_DISABLE_BACKGROUND_TASKS=True)"}})
    assert not check_a3_baseline(ws_leg).ok

    # All-None ref_async_s rejected under full_async
    ws_none = tmp_path / "none"
    _lock_mode(ws_none, "full_async")
    _write_basic_a4(ws_none, ref_async_s=None)
    r_a4 = check_a4_calibration(ws_none)
    assert not r_a4.ok and "ref_async_s" in r_a4.summary

    # Fair baseline passes all three gates
    ws_ok = tmp_path / "ok"
    _lock_mode(ws_ok, "full_async")
    _write_basic_a2(ws_ok)
    _write_basic_a3(ws_ok, worker_mode="db_leader_lock")
    _write_basic_a4(ws_ok, ref_async_s=0.186)
    assert check_a2_workload(ws_ok).ok
    assert check_a3_baseline(ws_ok).ok
    assert check_a4_calibration(ws_ok).ok


def test_sync_only_relaxes_gates_and_propagates_to_run_config_and_manifest(tmp_path: Path) -> None:
    ws = tmp_path / "sync_run"
    mono = tmp_path / "mono"
    mono.mkdir()
    d = Dispatcher(ws, monolith=mono, async_eval_mode="sync_only", handler=False)
    d.setup()
    rc = json.loads((ws / "coord" / "run_config.json").read_text(encoding="utf-8"))
    assert rc["async_eval_mode"] == "sync_only"

    (ws / "storage").mkdir(parents=True, exist_ok=True)
    (ws / "storage" / "monolith_profile.json").write_text(
        json.dumps(
            {
                "app_id": "linkding",
                "language": "python",
                "endpoints": [{"method": "GET", "path": "/health", "max_req_payload_mb": 0.01, "max_resp_payload_mb": 0.01}],
                "database": {"engine_family": "sqlite", "tables": ["bookmarks"]},
            }
        ),
        encoding="utf-8",
    )
    _write_basic_a2(ws, requires_external=True)
    _write_basic_a3(ws, worker_mode="disabled_sync_only")
    _write_basic_a4(ws, ref_async_s=None)
    assert check_a2_workload(ws).ok
    assert check_a3_baseline(ws).ok
    assert check_a4_calibration(ws).ok

    manifest = export_eval_suite(ws, tmp_path / "suite_sync")
    assert manifest["async_eval_mode"] == "sync_only"
