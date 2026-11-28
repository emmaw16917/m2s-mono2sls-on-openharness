"""Offline regressions for the November integration failures (no model/AWS)."""
import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import judge
from coord import locks
from coord.dispatcher import Dispatcher, EXIT_ERROR
from coord.events import EventLog
from coord.template import TaskSpec


def _node_app(root, deps):
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(json.dumps({"dependencies": deps}), encoding="utf-8")
    return root


def _install(root, name):
    pkg = root / "node_modules" / name
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"name": name, "main": "index.js"}), encoding="utf-8")
    (pkg / "index.js").write_text("throw Error('dependency code must not run during preflight');", encoding="utf-8")


@pytest.mark.parametrize("name", ["dotenv", "@example/library"])
def test_dependency_missing_then_restored(tmp_path, name):
    root = _node_app(tmp_path / "应用", {name: "*"})
    with pytest.raises(judge.JudgeError, match=name):
        judge.check_monolith_dependencies(root)
    _install(root, name)
    judge.check_monolith_dependencies(root)


def test_dependency_preflight_does_not_require_dev_or_optional_packages(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({
        "dependencies": {"optional": "*"}, "optionalDependencies": {"optional": "*"},
        "devDependencies": {"dev-only": "*"}}), encoding="utf-8")
    judge.check_monolith_dependencies(tmp_path)


def test_dependency_preflight_accepts_hoisted_and_exported_packages(tmp_path):
    root = _node_app(tmp_path / "app", {"lib": "*"})
    _install(tmp_path, "lib")
    (tmp_path / "node_modules/lib/package.json").write_text(
        json.dumps({"name": "lib", "exports": {"import": "./index.js"}}), encoding="utf-8")
    judge.check_monolith_dependencies(root)


def test_non_node_preparation_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(judge.verify, "_run", lambda *a, **k: pytest.fail("must not install or execute"))
    judge.check_monolith_dependencies(tmp_path)


@pytest.mark.parametrize("resume", [False, True])
def test_missing_dependencies_stop_before_any_worker(tmp_path, monkeypatch, resume):
    root = _node_app(tmp_path / "app", {"missing-test-dep": "*"})
    d = Dispatcher(tmp_path / "ws", None if resume else root, "v2-split")
    if resume:
        d.events.append("run_start", monolith=str(root))
    monkeypatch.setattr(d, "setup", lambda: pytest.fail("must stop before setup/handler/worker"))
    assert d.run() == EXIT_ERROR
    assert d.events.count("spawn") == 0
    _install(root, "missing-test-dep")
    class ReachedSetup(Exception):
        pass
    def setup():
        raise ReachedSetup
    monkeypatch.setattr(d, "setup", setup)
    with pytest.raises(ReachedSetup):
        d.run()


def test_analysis_only_run_keeps_existing_behavior(tmp_path, monkeypatch):
    root = _node_app(tmp_path / "app", {"missing-test-dep": "*"})
    d = Dispatcher(tmp_path / "ws", root, "v2-split", stop_after="F1")
    class ReachedSetup(Exception):
        pass
    def setup():
        raise ReachedSetup
    monkeypatch.setattr(d, "setup", setup)
    with pytest.raises(ReachedSetup):
        d.run()


def test_monolith_failure_reaches_event_and_exception_card(tmp_path, monkeypatch):
    monkeypatch.setattr(judge, "Facts", lambda ws: SimpleNamespace(monolith_root=str(tmp_path)))
    monkeypatch.setattr(judge, "check_judge_assets", lambda ws: {"status": "PASS"})
    monkeypatch.setattr(judge, "load_assets", lambda ws: {"run_config": None, "identities": {}})
    monkeypatch.setattr(judge, "inputs_sha", lambda ws: "digest")
    monkeypatch.setattr(judge, "effective_run_config", lambda *a, **k: {})
    monkeypatch.setattr(judge, "monolith_table_names", lambda *a: {})
    monkeypatch.setattr(judge, "build_units", lambda a: [])
    monkeypatch.setattr(judge, "_monolith_tables", lambda *a: [])
    monkeypatch.setattr(judge.verify, "TMP_ROOT", tmp_path)
    monkeypatch.setattr(judge.verify, "ddb_backend", lambda: {})
    def fail(argv, **kwargs):
        job = json.loads(Path(argv[-1]).read_text(encoding="utf-8"))
        (Path(job["out_dir"]) / "monolith_error.txt").write_text("Cannot find module 'dotenv'", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 1, "", "")
    monkeypatch.setattr(judge.verify, "_run", fail)
    monkeypatch.setattr(locks, "hold_count", lambda *a, **k: nullcontext())
    d = object.__new__(Dispatcher)
    d.ws = tmp_path
    d._judge_settled = lambda: False
    spec = TaskSpec(id="J2", runner="dispatcher", action="run_monolith")
    result = d._act_run_monolith(spec)
    assert not result.ok
    assert "dotenv" in result.relay and "monolith_error.txt" in result.relay
    assert "dotenv" in json.dumps(result.to_event())
    d.actions = {"run_monolith": lambda _: result}
    d.board = Mock()
    d.events = EventLog(tmp_path / "events.jsonl")
    cards = []
    d._open_case = lambda *a: cards.append(a)
    d._run_action(spec)
    assert "dotenv" in cards[0][-1]["检查结果"]
    assert "monolith_error.txt" in cards[0][-1]["检查结果"]
    assert "dotenv" in json.dumps(d.events.all())
