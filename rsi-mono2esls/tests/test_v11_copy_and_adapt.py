"""Unit tests for V11 Copy-and-Adapt priority and C1 mutation-loop discipline."""
from __future__ import annotations

from pathlib import Path

from rsi_mono2esls.coord.prompts import STAGE_SUMMARIES


def test_rsi_developer_prompt_enforces_copy_and_adapt_and_forbids_mutation_loops() -> None:
    agent_md = Path(__file__).resolve().parents[1] / "agents" / "rsi-developer.md"
    text = agent_md.read_text(encoding="utf-8")
    assert "Copy-and-Adapt" in text
    assert "framework-free" in text
    assert "变异测试" in text
    assert "max_turns" in text


def test_stage_summaries_c1_and_c1_unit_enforce_copy_and_adapt_and_forbid_mutation_loops() -> None:
    for stage in ("C1_UNIT", "C1"):
        goal = STAGE_SUMMARIES[stage]
        assert "Copy-and-Adapt" in goal
        assert "framework-free" in goal
        assert "变异测试" in goal
        assert "submit_task" in goal


def test_write_scope_preflight_ignores_sibling_closed_after_spawn(tmp_path: Path, monkeypatch) -> None:
    import json

    from rsi_mono2esls.coord import tools
    from rsi_mono2esls.coord.board import TaskBoard
    from rsi_mono2esls.coord.events import EventLog
    from rsi_mono2esls.coord.snapshot import Shadow

    ws = tmp_path / "ws"
    coord = ws / "coord"
    (ws / "output" / "repo" / "services" / "core-api").mkdir(parents=True)
    (ws / "output" / "repo" / "services" / "meta").mkdir(parents=True)
    board = TaskBoard(coord)
    board.init()
    board.add_task({"id": "C1_core", "scope": ["output/repo/services/core-api/**"]}, [])
    board.add_task({"id": "C1_meta", "scope": ["output/repo/services/meta/**"]}, [])
    board.set_status("C1_core", "in_progress")
    board.set_status("C1_meta", "in_progress")
    board.set_status("C1_meta", "checking")
    board.report_gate("C1_meta", True)
    board.close("C1_meta")  # already closed before C1_core calls submit_task

    shadow = Shadow(ws)
    shadow.init()
    base_snap = shadow.snapshot("base")
    (ws / "output" / "repo" / "services" / "meta" / "consumer.py").write_text("ok = True\n", encoding="utf-8")

    ev = EventLog(coord / "events.jsonl")
    ev.append("spawn", task="C1_core", attempt=1, snapshot=base_snap)
    ev.append("status", task="C1_meta", to="closed")

    monkeypatch.setenv("RSI_COORD_DIR", str(coord))
    monkeypatch.setenv("RSI_BASE_SNAPSHOT", base_snap)
    monkeypatch.setenv("RSI_TASK_SCOPE_JSON", json.dumps(["output/repo/services/core-api/**"]))
    assert tools._check_write_scope_preflight(ws, "C1_core") == []

    # Truly out-of-scope file must still be flagged
    (ws / "output" / "repo" / "services" / "stray.py").write_text("bad = True\n", encoding="utf-8")
    assert tools._check_write_scope_preflight(ws, "C1_core") == ["output/repo/services/stray.py"]


def test_shadow_restore_skips_windows_locked_file_and_continues(tmp_path: Path, monkeypatch) -> None:
    from rsi_mono2esls.coord.snapshot import Shadow

    ws = tmp_path / "ws"
    (ws / "storage").mkdir(parents=True)
    shadow = Shadow(ws)
    shadow.init()
    snap = shadow.snapshot("base")

    locked = ws / "storage" / "build_locked.log"
    unlocked = ws / "storage" / "build_unlocked.log"
    locked.write_text("busy", encoding="utf-8")
    unlocked.write_text("gone", encoding="utf-8")

    orig_unlink = Path.unlink

    def fake_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "build_locked.log":
            raise PermissionError(32, "file in use", str(self))
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fake_unlink)
    monkeypatch.setattr("rsi_mono2esls.coord.snapshot.time.sleep", lambda _s: None)

    shadow.restore(snap, [("A", "storage/build_locked.log"), ("A", "storage/build_unlocked.log")])
    assert locked.exists()
    assert not unlocked.exists()
