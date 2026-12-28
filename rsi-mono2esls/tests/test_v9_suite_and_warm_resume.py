"""Unit tests for V9-OPT-1 (frozen eval suites), V9-OPT-2 (scoped warm resume), and V9-OPT-3 (submit preflight & watchdog)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from rsi_mono2esls.coord.dispatcher import Dispatcher, warm_resume_domain
from rsi_mono2esls.coord.template import TaskSpec
from rsi_mono2esls.coord.tools import preflight_submission, submit_task
from rsi_mono2esls.coord.workers import OhLauncher, WorkerJob, extract_stream_telemetry, worker_settings
from rsi_mono2esls.eval_suite import export_eval_suite, import_eval_suite, verify_eval_suite


def _populate_valid_stage_a(ws: Path) -> None:
    (ws / "storage" / "stage_reports").mkdir(parents=True, exist_ok=True)
    (ws / "tests" / "functional").mkdir(parents=True, exist_ok=True)
    (ws / "loadtest" / "rendered").mkdir(parents=True, exist_ok=True)
    (ws / "seed_data").mkdir(parents=True, exist_ok=True)
    for pt in ("L0", "L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST"):
        pdir = ws / "eval" / "masg_baseline" / pt
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "point.json").write_text(json.dumps({"label": pt}), encoding="utf-8")

    (ws / "tests" / "functional" / "run.cjs").write_text("// stub\n", encoding="utf-8")
    (ws / "loadtest" / "scenarios.template.json").write_text("{}", encoding="utf-8")
    (ws / "loadtest" / "rendered" / "should_skip.json").write_text("{}", encoding="utf-8")
    (ws / "loadtest" / "debug.log").write_text("skip me\n", encoding="utf-8")
    (ws / "seed_data" / "seed.json").write_text("[]", encoding="utf-8")

    for st in ("A1", "A2", "A3", "A4"):
        (ws / "storage" / "stage_reports" / f"{st}.json").write_text(json.dumps({"stage": st}), encoding="utf-8")

    (ws / "storage" / "monolith_profile.json").write_text(
        json.dumps(
            {
                "app_id": "demo-app",
                "language": "nodejs",
                "runtime_version": "nodejs22.x",
                "framework": "express",
                "arm64_compatible": True,
                "endpoints": [{"method": "GET", "path": "/health", "max_req_payload_mb": 0.01, "max_resp_payload_mb": 0.01}],
                "database": {"engine_family": "dynamodb", "tables": ["items"]},
            }
        ),
        encoding="utf-8",
    )
    (ws / "storage" / "workload_profile.json").write_text(
        json.dumps(
            {
                "app_id": "demo-app",
                "frozen": True,
                "reference_traffic_pattern": "bursty",
                "categories": [{"category_id": "browse", "endpoints": ["GET /health"], "weight": 1.0, "critical_path": True}],
                "business_flows": [{"flow_id": "f1", "outcome_unit": "item", "request_categories": ["browse"]}],
            }
        ),
        encoding="utf-8",
    )
    (ws / "storage" / "baseline_spec.json").write_text(
        json.dumps(
            {
                "instance_type": "m7g.large",
                "instance_vcpu": 2,
                "instance_memory_gb": 8.0,
                "db_engine": "dynamodb",
                "db_instance_class": "on-demand",
                "asg_target_utilization_pct": 70.0,
            }
        ),
        encoding="utf-8",
    )
    (ws / "storage" / "calibration_report.json").write_text(
        json.dumps(
            {
                "bottleneck_resource": "cpu",
                "memory_headroom_ok": True,
                "min_observed_memory_headroom": 0.85,
                "slope_u_per_rps": 0.5,
                "intercept_u_pct": 3.0,
                "r_squared": 0.99,
                "r_max_rps": 100.0,
                "load_points_rps": {
                    "L0": 0.0,
                    "L1": 4.0,
                    "L2": 34.0,
                    "L3": 94.0,
                    "L4": 134.0,
                    "L5": 174.0,
                    "L6_15x": 150.0,
                    "L6_20x": 200.0,
                },
                "steady_slos_by_point": {},
                "burst_slos_anchored_l4": [],
                "monolith_hourly_fixed_cost_usd": 0.1041,
                "monolith_per_request_var_cost_usd": 0.0,
            }
        ),
        encoding="utf-8",
    )


def test_export_verify_import_frozen_eval_suite(tmp_path: Path) -> None:
    src_ws = tmp_path / "src_run"
    _populate_valid_stage_a(src_ws)

    suite_dir = tmp_path / "eval-suites" / "demo-v1"
    manifest = export_eval_suite(src_ws, suite_dir)
    assert manifest["frozen"] is True
    assert manifest["app_id"] == "demo-app"
    assert manifest["r_max_rps"] == 100.0
    assert not (suite_dir / "loadtest" / "rendered").exists()
    assert not (suite_dir / "loadtest" / "debug.log").exists()
    assert (suite_dir / "tests" / "functional" / "run.cjs").is_file()
    assert len(manifest["masg_archived_points"]) == 8

    # Integrity verification succeeds
    assert verify_eval_suite(suite_dir)["suite_id"] == "demo-v1"

    # Import into fresh run workspace
    dst_ws = tmp_path / "dst_run"
    imported = import_eval_suite(suite_dir, dst_ws)
    assert imported["skipped_tasks"] == ["A1", "A2", "A3", "A4"]
    assert (dst_ws / "storage" / "calibration_report.json").is_file()

    # Tamper detection rejects modified frozen JSON
    (suite_dir / "storage" / "calibration_report.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_eval_suite(suite_dir)


def test_warm_resume_domain_enforces_strict_isolation() -> None:
    assert warm_resume_domain(TaskSpec(id="A2", stage="A2")) == "task:A2"
    assert warm_resume_domain(TaskSpec(id="C1_v0", stage="C1", variant="v0")) == "variant:v0:impl"
    assert warm_resume_domain(TaskSpec(id="C2_v0", stage="C2", variant="v0")) == "variant:v0:impl"
    assert warm_resume_domain(TaskSpec(id="C3_v0", stage="C3", variant="v0")) == "variant:v0:impl"
    # Cross-variant strictly isolated
    assert warm_resume_domain(TaskSpec(id="C1_v1", stage="C1", variant="v1")) == "variant:v1:impl"
    assert warm_resume_domain(TaskSpec(id="C1_v0", stage="C1", variant="v0")) != warm_resume_domain(
        TaskSpec(id="C1_v1", stage="C1", variant="v1")
    )
    # D_LOCAL separate from impl, independent evaluator & handler always cold
    assert warm_resume_domain(TaskSpec(id="D_LOCAL_v0", stage="D_LOCAL", variant="v0")) == "variant:v0:dlocal"
    assert warm_resume_domain(TaskSpec(id="E5", stage="E5")) is None
    assert warm_resume_domain(TaskSpec(id="E_FULL", stage="E_FULL")) is None
    assert warm_resume_domain(TaskSpec(id="case-1", role="handler")) is None


def test_dispatcher_skips_stage_a_with_eval_suite_and_resolves_stage_idle_timeout(tmp_path: Path) -> None:
    src_ws = tmp_path / "src_a"
    _populate_valid_stage_a(src_ws)
    suite_dir = tmp_path / "suite"
    export_eval_suite(src_ws, suite_dir)

    run_ws = tmp_path / "new_run"
    mono = tmp_path / "mono"
    mono.mkdir()
    d = Dispatcher(run_ws, monolith=mono, eval_suite_dir=suite_dir, handler=False)
    d.setup()

    for tid in ("A1", "A2", "A3", "A4"):
        assert d.board.status(tid) == "closed"
    assert d.board.status("B1") == "open"
    assert d._idle_timeout_s_for("B1") == 15.0 * 60.0
    assert d._idle_timeout_s_for("C3_v0") == 15.0 * 60.0
    assert d._idle_timeout_s_for("C2_v0") == 35.0 * 60.0


def test_warm_resume_respects_hop_and_token_limits_and_extracts_telemetry(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    mono = tmp_path / "mono"
    ws.mkdir()
    mono.mkdir()
    d = Dispatcher(ws, monolith=mono, warm_resume=True, resume_max_hops=2, resume_max_input_tokens=50_000, handler=False)
    d.setup()

    run_dir = tmp_path / "r1"
    run_dir.mkdir()
    (run_dir / "stream.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"type": "status", "session_id": "sid-abc", "message": "ok"}),
                json.dumps({"type": "assistant_complete", "text": "Implemented route parity", "usage": {"input_tokens": 12000}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    tel = extract_stream_telemetry(run_dir)
    assert tel["session_id"] == "sid-abc"
    assert tel["last_input_tokens"] == 12000

    spec_c1 = d._spec("C1_v0")
    spec_c2 = d._spec("C2_v0")
    spec_e5 = d._spec("E5")
    d.events.append(
        "worker_exit",
        task="C1_v0",
        attempt=1,
        crashed=False,
        resume_domain="variant:v0:impl",
        resume_hops=0,
        session_id="sid-abc",
        last_input_tokens=12000,
        last_summary="Implemented route parity",
    )
    dom, sid, handoff = d._resolve_warm_resume(spec_c2)
    assert dom == "variant:v0:impl"
    assert sid == "sid-abc"
    assert "sid-abc" in handoff

    # Exceeding token cap drops native session_id but keeps compact handoff
    d.events.append(
        "worker_exit",
        task="C2_v0",
        attempt=1,
        crashed=False,
        resume_domain="variant:v0:impl",
        resume_hops=1,
        session_id="sid-abc",
        last_input_tokens=90000,
        last_summary="Deployed v0 stack",
    )
    dom2, sid2, handoff2 = d._resolve_warm_resume(spec_c1)
    assert dom2 == "variant:v0:impl"
    assert sid2 is None
    assert "Deployed v0 stack" in handoff2

    # E5 stays strictly cold
    assert d._resolve_warm_resume(spec_e5) == (None, None, "")

    # V10.1b: idle_hang / timed_out / crashed sessions must NEVER be natively resumed
    spec_b1 = d._spec("B1")
    d.events.append(
        "worker_exit",
        task="B1",
        attempt=1,
        crashed=False,
        idle_hang=True,
        resume_domain="task:B1",
        resume_hops=0,
        session_id="sid-dead",
        last_input_tokens=1000,
        last_summary="hung in submit",
    )
    assert d._resolve_warm_resume(spec_b1) == ("task:B1", None, "")


def test_writable_paths_dual_slash_and_oh_resume_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    coord = ws / "coord"
    job = WorkerJob(
        task_id="C1_v0",
        attempt=1,
        role="rsi-developer",
        ws=ws,
        coord_dir=coord,
        system_prompt="sys",
        prompt="hello",
        scope=("output/repo/**",),
        max_turns=50,
        timeout_s=600,
        resume_session_id="sid-xyz",
    )
    settings = worker_settings(job, [])
    wp = settings["permission"]["writable_paths"]
    assert any("output/repo/*" in p for p in wp)

    captured: list[str] = []

    def _fake_popen(argv: list[str], *_args: object, **_kwargs: object) -> object:
        captured.extend(argv)
        raise RuntimeError("stop after capture")

    monkeypatch.setattr("rsi_mono2esls.coord.workers._popen", _fake_popen)
    with pytest.raises(RuntimeError, match="stop after capture"):
        OhLauncher(settings_file=tmp_path / "missing.json").start(job)
    assert "--resume" in captured
    assert captured[captured.index("--resume") + 1] == "sid-xyz"


def test_submit_task_preflight_catches_bom_and_missing_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    coord = ws / "coord"
    ws.mkdir()
    (ws / "storage").mkdir()
    # Write a BOM-prefixed monolith_profile.json
    (ws / "storage" / "monolith_profile.json").write_bytes(b"\xef\xbb\xbf{}")
    monkeypatch.setenv("RSI_WORKSPACE", str(ws))
    monkeypatch.setenv("RSI_COORD_DIR", str(coord))
    monkeypatch.setenv("RSI_TASK_ID", "A1")
    monkeypatch.setenv("RSI_ATTEMPT", "1")
    monkeypatch.setenv("RSI_ROLE", "rsi-analyzer")
    monkeypatch.delenv("RSI_DISABLE_SUBMIT_PREFLIGHT", raising=False)

    issues = preflight_submission(ws, "A1")
    assert any(i["check"] == "utf8_no_bom" for i in issues)
    assert any(i["check"] == "check_a1_profile" for i in issues)

    resp = submit_task(summary="done")
    assert resp["ok"] is False
    assert resp["preflight_failed"] is True
    assert not (coord / "submissions" / "A1-a1.json").exists()


def test_submit_task_preflight_catches_out_of_scope_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rsi_mono2esls.coord.snapshot import Shadow

    ws = tmp_path / "ws"
    coord = ws / "coord"
    (ws / "tests" / "functional").mkdir(parents=True)
    (ws / "loadtest" / "rendered").mkdir(parents=True)
    (ws / "tests" / "functional" / "run_tests.py").write_text("# frozen\n", encoding="utf-8")

    shadow = Shadow(ws)
    base = shadow.snapshot("before A4 a1")

    # Worker accidentally writes a relative JSON report inside tests/functional/
    stray = ws / "tests" / "functional" / "loadtest" / "rendered" / "a4d_golden.json"
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_text('{"ok": true}', encoding="utf-8")
    # Plus an in-scope file
    (ws / "loadtest" / "rendered" / "ok.json").write_text('{"ok": true}', encoding="utf-8")

    # preview_changes must be read-only (HEAD unchanged)
    preview = shadow.preview_changes(base)
    assert ("A", "tests/functional/loadtest/rendered/a4d_golden.json") in preview
    assert shadow._git("rev-parse", "HEAD").strip() == base

    job = WorkerJob(
        task_id="A4",
        attempt=1,
        role="rsi-benchmarker",
        ws=ws,
        coord_dir=coord,
        system_prompt="sys",
        prompt="p",
        scope=("loadtest/rendered/**", "storage/stage_reports/A4.json"),
        max_turns=10,
        timeout_s=60,
        base_snapshot=base,
        always_allowed=("coord/**",),
    )
    for k, v in job.env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("RSI_DISABLE_SUBMIT_PREFLIGHT", raising=False)

    issues = preflight_submission(ws, "A4")
    ws_issue = [i for i in issues if i["check"] == "write_scope"]
    assert len(ws_issue) == 1
    assert "a4d_golden.json" in ws_issue[0]["summary"]

    # After worker deletes the stray file in-session, write_scope preflight passes
    stray.unlink()
    issues_after = preflight_submission(ws, "A4")
    assert not any(i["check"] == "write_scope" for i in issues_after)
