"""V10.6 unit tests for Stage A acceleration & resilience fixes (airline-booking + cross-app run lessons)."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from rsi_mono2esls.aws_ops.baseline_cdk_template import generate_baseline_cdk_project
from rsi_mono2esls.aws_ops.bench_driver import run_bench_sweep, run_standard_load_point
from rsi_mono2esls.aws_ops.snapshot_reset import batch_delete_dynamodb_table, fast_recreate_dynamodb_table
from rsi_mono2esls.coord.dispatcher import Dispatcher
from rsi_mono2esls.schemas import BaselineSpec


def _baseline_spec(db_engine: str = "dynamodb", db_cls: str = "on-demand") -> BaselineSpec:
    return BaselineSpec(
        region="us-east-1",
        primary_az="us-east-1a",
        secondary_subnet_az="us-east-1b",
        instance_type="m7g.large",
        instance_vcpu=2,
        instance_memory_gb=8.0,
        arm64_used=True,
        db_engine=db_engine,
        db_instance_class=db_cls,
        asg_min_capacity=1,
        asg_target_utilization_pct=70.0,
        app_log_level="INFO",
    )


def test_v10_6_baseline_cdk_exports_venv_path_and_execstartpre_bundle(tmp_path: Path) -> None:
    generate_baseline_cdk_project(
        tmp_path,
        _baseline_spec(),
        run_tag="t106",
        app_id="airline-booking",
        app_port=5000,
        health_path="/flights/FL-R0001",
        start_cmd="python3 baseline_serve.py",
        runtime="python",
        runtime_version="3.11",
        use_venv=True,
    )
    stack_ts = (tmp_path / "lib" / "baseline-stack.ts").read_text(encoding="utf-8")
    assert "rsi-fetch-bundle.sh" in stack_ts
    assert "ExecStartPre=/usr/local/bin/rsi-fetch-bundle.sh" in stack_ts
    assert "StartLimitIntervalSec=0" in stack_ts
    assert "export PATH=/opt/monolith/.venv/bin:$PATH;" in stack_ts
    assert ".bundle_ready" in stack_ts


def test_v10_6_l0_skips_adaptive_and_caps_idle_window(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def _fake_open_loop(**kwargs):
        seen.update(kwargs)
        return {
            "target_rps": kwargs["target_rps"],
            "achieved_total_rps": 0.0,
            "total_sent": 0,
            "elapsed_s": kwargs["duration_s"],
            "categories": {},
        }

    def _boom_adaptive(**_kwargs):
        raise AssertionError("L0 must not invoke run_adaptive_steady_load")

    monkeypatch.setattr("rsi_mono2esls.aws_ops.bench_driver.run_in_region_open_loop_load", _fake_open_loop)
    monkeypatch.setattr("rsi_mono2esls.aws_ops.bench_driver.run_adaptive_steady_load", _boom_adaptive)

    res = run_standard_load_point(
        run_tag="t106",
        point_label="L0",
        base_url="http://example.invalid",
        target_rps=0.0,
        scenarios=[{"category_id": "search", "weight": 1.0, "method": "GET", "path": "/"}],
        duration_s=120.0,
        adaptive=True,
    )
    assert res["load"]["elapsed_s"] == 45.0
    assert seen["target_rps"] == 0.0


def test_v10_6_bench_sweep_resume_and_incremental_checkpoint(tmp_path: Path) -> None:
    calls: list[str] = []

    def _fake_runner(label: str, rps: float, _dur: float, _scens: list[dict]):
        calls.append(label)
        return {
            "target_rps": rps,
            "achieved_total_rps": rps,
            "elapsed_s": 60.0,
            "categories": {"search": {"p50_ms": 10.0, "p95_ms": 20.0, "p99_ms": 30.0, "error_rate": 0.0, "count": 100}},
        }

    out = tmp_path / "masg"
    # Pre-seed L1 matching point.json and L2 stale-rps point.json
    (out / "L1").mkdir(parents=True)
    (out / "L1" / "point.json").write_text(
        json.dumps({
            "label": "L1",
            "target_rps": 45.0,
            "load": {"categories": {"search": {"p99_ms": 25.0, "count": 100}}},
        }),
        encoding="utf-8",
    )
    (out / "L2").mkdir(parents=True)
    (out / "L2" / "point.json").write_text(
        json.dumps({
            "label": "L2",
            "target_rps": 999.0,  # mismatched -> MUST re-run
            "load": {"categories": {"search": {"p99_ms": 25.0, "count": 100}}},
        }),
        encoding="utf-8",
    )

    res = run_bench_sweep(
        run_tag="t106",
        base_url="http://example.invalid",
        points=[("L0", 0.0), ("L1", 45.0), ("L2", 180.0)],
        scenarios=[{"category_id": "search", "weight": 1.0}],
        out_dir=out,
        resume_existing=True,
        load_runner=_fake_runner,
    )
    assert res["reused_points"] == ["L1"]
    assert res["executed_points"] == ["L0", "L2"]
    assert calls == ["L0", "L2"]
    ckpt = json.loads((out / "sweep_checkpoint.json").read_text(encoding="utf-8"))
    assert ckpt["completed_points"] == ["L0", "L1", "L2"]


def test_v10_6_fast_recreate_and_parallel_batch_delete() -> None:
    ddb = MagicMock()
    ddb.describe_table.side_effect = [
        {
            "Table": {
                "TableName": "T-Loyalty",
                "TableArn": "arn:aws:dynamodb:us-east-1:123:table/T-Loyalty",
                "KeySchema": [{"AttributeName": "id", "KeyType": "HASH"}],
                "AttributeDefinitions": [
                    {"AttributeName": "id", "AttributeType": "S"},
                    {"AttributeName": "customerId", "AttributeType": "S"},
                ],
                "BillingModeSummary": {"BillingMode": "PAY_PER_REQUEST"},
                "GlobalSecondaryIndexes": [{
                    "IndexName": "customer-idx",
                    "KeySchema": [{"AttributeName": "customerId", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"},
                    "IndexStatus": "ACTIVE",
                }],
            }
        },
        {
            "Table": {
                "TableStatus": "ACTIVE",
                "GlobalSecondaryIndexes": [{"IndexName": "customer-idx", "IndexStatus": "ACTIVE"}],
            }
        },
    ]
    ddb.list_tags_of_resource.return_value = {"Tags": [{"Key": "rsi:run", "Value": "demo"}]}
    out = fast_recreate_dynamodb_table("T-Loyalty", dynamodb_client=ddb, poll_s=0.01)
    assert out["ok"] is True
    assert out["gsis_preserved"] == ["customer-idx"]
    assert out["tags_preserved"] == 1
    ddb.delete_table.assert_called_once_with(TableName="T-Loyalty")
    create_kw = ddb.create_table.call_args.kwargs
    assert create_kw["Tags"] == [{"Key": "rsi:run", "Value": "demo"}]
    assert create_kw["GlobalSecondaryIndexes"][0]["IndexName"] == "customer-idx"

    # Parallel batch delete across 30 items (2 batches: 25 + 5)
    ddb2 = MagicMock()
    ddb2.scan.return_value = {"Items": [{"id": {"S": f"k{i}"}} for i in range(30)]}
    ddb2.batch_write_item.return_value = {"UnprocessedItems": {}}
    deleted = batch_delete_dynamodb_table("T-Loyalty", ["id"], dynamodb_client=ddb2, max_workers=4)
    assert deleted == 30
    assert ddb2.batch_write_item.call_count == 2


def test_v10_6_dispatcher_fallback_260k_disk_ckpt_and_fast_crash_blacklist(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    mono = tmp_path / "mono"
    ws.mkdir()
    mono.mkdir()
    d = Dispatcher(ws, monolith=mono, warm_resume=True, handler=False)
    d.setup()
    # Default fallback aligned with defaults.yaml
    assert d.resume_max_input_tokens == 260_000

    # Seed disk artifacts for A4 timeout handoff
    masg = ws / "eval" / "masg_baseline"
    for lbl, rps in (("L0", 0.0), ("L1", 45.0), ("L2", 180.0)):
        (masg / lbl).mkdir(parents=True)
        (masg / lbl / "point.json").write_text(
            json.dumps({"label": lbl, "target_rps": rps, "async_canary": {"by_canary": {"c1": {}}}}),
            encoding="utf-8",
        )
    (ws / "storage").mkdir(parents=True, exist_ok=True)
    (ws / "storage" / "calibration_report.json").write_text(
        json.dumps({"r_max_rps": 449.73, "bottleneck_resource": "cpu", "r_squared": 0.974}),
        encoding="utf-8",
    )

    spec_a4 = d._spec("A4")
    # Simulate timed_out exit with EMPTY last_summary
    d.events.append(
        "worker_exit",
        task="A4",
        attempt=1,
        crashed=False,
        timed_out=True,
        resume_domain="task:A4",
        resume_hops=0,
        session_id="sid-to",
        last_input_tokens=262000,
        last_summary="",
    )
    dom, sid, handoff = d._resolve_warm_resume(spec_a4)
    assert dom == "task:A4"
    assert sid is None
    assert "磁盘 Checkpoint 摘要" in handoff
    assert "L0(rps=0.0,can=1)" in handoff
    assert "L6_15x" in handoff and "BURST" in handoff
    assert "449.73" in handoff

    # Fast resumed crash (<=60s) must blacklist source session_id
    spec_a3 = d._spec("A3")
    d.events.append(
        "worker_exit",
        task="A3",
        attempt=1,
        crashed=False,
        timed_out=False,
        idle_hang=False,
        resume_domain="task:A3",
        resume_hops=0,
        session_id="sid-flaky",
        last_input_tokens=50000,
        last_summary="almost done",
    )
    d.events.append(
        "worker_exit",
        task="A3",
        attempt=2,
        crashed=True,
        duration_s=12.0,
        resume_domain="task:A3",
        resumed_from_session="sid-flaky",
        resume_hops=1,
        session_id="sid-flaky",
        last_input_tokens=0,
        last_summary="",
    )
    dom3, sid3, _ = d._resolve_warm_resume(spec_a3)
    assert dom3 == "task:A3"
    assert sid3 is None
