"""Regression tests for V8-OPT-1..5 (derived from bookstore-bench-v2 Stage A audit)."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from rsi_mono2esls.aws_ops.async_canary import run_async_canary_probe
from rsi_mono2esls.aws_ops.snapshot_reset import (
    batch_delete_dynamodb_table,
    reset_postgres_via_sql,
    resolve_table_name,
)
from rsi_mono2esls.coord.checks import check_a2_workload, check_a4_calibration
from rsi_mono2esls.metrics.calibration import derive_category_slos
from rsi_mono2esls.schemas import (
    AsyncCanarySpec,
    BusinessFlowSpec,
    CalibrationReport,
    CategorySloEntry,
    RequestCategorySpec,
    WorkloadProfile,
)


def _async_workload() -> WorkloadProfile:
    return WorkloadProfile(
        app_id="test-async",
        mix_source="synthesized_core_flow",
        frozen=True,
        categories=[
            RequestCategorySpec(category_id="read", endpoints=["/items"], weight=0.9, is_async=False),
            RequestCategorySpec(category_id="checkout", endpoints=["/orders"], weight=0.1, is_write=True, is_async=True),
        ],
        business_flows=[
            BusinessFlowSpec(flow_id="f1", outcome_unit="order", request_categories=["checkout"], outcomes_per_request_mix=0.1)
        ],
        async_canary_specs=[
            AsyncCanarySpec(
                canary_id="c1",
                category_id="checkout",
                trigger_path="/orders",
                extract_id_path="id",
                poll_path_template="/orders/{id}",
            )
        ],
    )


def test_v8_opt_1_shared_bounded_view_warning() -> None:
    specs = [
        AsyncCanarySpec(
            canary_id="c1",
            category_id="checkout",
            trigger_path="/orders",
            poll_path_template="/bestsellers",
            expect_json_contains_id=False,
            canary_rps=1.5,
            bounded_view_capacity=20,
        ),
        AsyncCanarySpec(
            canary_id="c2",
            category_id="checkout",
            trigger_path="/orders",
            poll_path_template="/bestsellers",
            expect_json_contains_id=False,
            canary_rps=1.0,
            bounded_view_capacity=20,
        ),
    ]

    def fake_http(method, url, headers, body, timeout):
        return (200, json.dumps({"ok": True}))

    res = run_async_canary_probe("http://example.invalid", specs, duration_s=1.0, http_caller=fake_http)
    warns = res.get("bounded_view_warnings") or []
    assert warns, "Expected bounded_view_warnings for 2 canaries competing on /bestsellers at 2.5 rps"
    assert any("[V8-OPT-1]" in w for w in warns)


def test_v8_opt_3_batch_delete_ddb_and_postgres_reset(tmp_path: Path, monkeypatch) -> None:
    ddb = MagicMock()
    ddb.scan.return_value = {
        "Items": [{"id": {"S": f"k{i}"}} for i in range(60)],
    }
    ddb.batch_write_item.return_value = {"UnprocessedItems": {}}
    deleted = batch_delete_dynamodb_table("tbl", ["id"], dynamodb_client=ddb)
    assert deleted == 60
    # 60 rows => 25 + 25 + 10 = 3 batch_write_item calls (NOT 60!)
    assert ddb.batch_write_item.call_count == 3

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        m = MagicMock()
        m.returncode = 0
        m.stdout = ""
        m.stderr = ""
        return m

    seed_sql = tmp_path / "seed.sql"
    seed_sql.write_text("INSERT INTO t VALUES (1);", encoding="utf-8")
    pg_res = reset_postgres_via_sql("postgresql://u:p@h:5432/db", ["links", "visits"], seed_sql_path=seed_sql, runner=fake_run)
    assert pg_res["ok"] and pg_res["seed_reloaded"]
    assert len(calls) == 2 and "TRUNCATE TABLE links, visits RESTART IDENTITY CASCADE;" in calls[0][-1]

    monkeypatch.setenv("RSI_TABLE_MAP_JSON", json.dumps({"links": "custom-links-prod"}))
    assert resolve_table_name("links", table_prefix="old-") == "custom-links-prod"
    assert resolve_table_name("users", table_prefix="old-") == "old-users"


def test_v8_opt_5_async_slo_never_null_and_checks(tmp_path: Path) -> None:
    wl = _async_workload()
    slos = derive_category_slos(wl, {"read": 20.0, "checkout": 40.0}, ref_async_by_cat={})
    checkout_slo = next(s for s in slos if s.category_id == "checkout")
    assert checkout_slo.max_allowed_async_s is not None and checkout_slo.max_allowed_async_s >= 5.0

    # check_a4_calibration rejects null max_allowed_async_s on is_async=True
    ws = tmp_path / "ws"
    (ws / "storage").mkdir(parents=True)
    bad_cal = CalibrationReport(
        bottleneck_resource="cpu",
        memory_headroom_ok=True,
        min_observed_memory_headroom=0.6,
        db_saturated_early=False,
        slope_u_per_rps=0.5,
        intercept_u_pct=1.0,
        r_squared=0.98,
        r_max_rps=100.0,
        load_points_rps={"L0": 0, "L1": 5, "L2": 20, "L3": 50, "L4": 70, "L5": 90},
        steady_slos_by_point={
            "L4": [
                CategorySloEntry(
                    category_id="checkout",
                    critical_path=True,
                    ref_p99_ms=40.0,
                    max_allowed_p99_ms=90.0,
                    is_async=True,
                    max_allowed_async_s=None,
                )
            ]
        },
        burst_slos_anchored_l4=[],
        monolith_hourly_fixed_cost_usd=0.25,
    )
    (ws / "storage" / "calibration_report.json").write_text(bad_cal.model_dump_json(), encoding="utf-8")
    r_bad = check_a4_calibration(ws)
    assert not r_bad.ok and "V8-OPT-5" in r_bad.summary

    # Fix async cap, but provide incomplete masg_baseline archives -> must fail
    good_cal = bad_cal.model_copy(
        update={
            "steady_slos_by_point": {
                "L4": [bad_cal.steady_slos_by_point["L4"][0].model_copy(update={"ref_async_s": 0.5, "max_allowed_async_s": 10.0})]
            }
        }
    )
    (ws / "storage" / "calibration_report.json").write_text(good_cal.model_dump_json(), encoding="utf-8")
    for pt in ("L0", "L1", "L2", "L4"):
        (ws / "eval" / "masg_baseline" / pt).mkdir(parents=True, exist_ok=True)
        (ws / "eval" / "masg_baseline" / pt / "point.json").write_text("{}", encoding="utf-8")
    r_inc = check_a4_calibration(ws)
    assert not r_inc.ok and "incomplete masg_baseline" in r_inc.summary

    # Add remaining points -> must pass
    for pt in ("L3", "L5", "L6_15x", "BURST"):
        (ws / "eval" / "masg_baseline" / pt).mkdir(parents=True, exist_ok=True)
        (ws / "eval" / "masg_baseline" / pt / "point.json").write_text("{}", encoding="utf-8")
    r_ok = check_a4_calibration(ws)
    assert r_ok.ok, r_ok.summary

    # check_a2_workload warns on inconsistent outcomes_per_request_mix
    wl_skew = wl.model_copy(
        update={
            "business_flows": [
                BusinessFlowSpec(flow_id="f1", outcome_unit="order", request_categories=["checkout"], outcomes_per_request_mix=0.39)
            ]
        }
    )
    (ws / "storage" / "workload_profile.json").write_text(wl_skew.model_dump_json(), encoding="utf-8")
    r_a2 = check_a2_workload(ws)
    assert r_a2.ok and "warn outcomes_mix" in r_a2.summary
