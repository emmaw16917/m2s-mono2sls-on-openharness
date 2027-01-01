"""Worker-side coordination tools served by rsi-server over MCP."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

HANDLER_ROLE = "handler"
HANDLER_ACTIONS = ("retry", "reroute", "escalate", "ok")


class NotDispatched(RuntimeError):
    pass


def _env() -> tuple[Path, str, int, str, str]:
    coord = os.environ.get("RSI_COORD_DIR")
    task = os.environ.get("RSI_TASK_ID")
    if not coord or not task:
        raise NotDispatched("Session was not started by the rsi-mono2esls dispatcher (RSI_COORD_DIR / RSI_TASK_ID unset)")
    attempt = int(os.environ.get("RSI_ATTEMPT") or 1)
    role = os.environ.get("RSI_ROLE") or ""
    variant = os.environ.get("RSI_VARIANT") or ""
    return Path(coord), task, attempt, role, variant


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def submission_path(coord_dir: Path, task_id: str, attempt: int) -> Path:
    return Path(coord_dir) / "submissions" / f"{task_id}-a{attempt}.json"


def run_dir(coord_dir: Path, task_id: str, attempt: int) -> Path:
    return Path(coord_dir) / "run" / f"{task_id}-a{attempt}"


def _submit(status: str, **fields: Any) -> dict[str, Any]:
    coord, task, attempt, role, variant = _env()
    record = {
        "task": task,
        "attempt": attempt,
        "role": role,
        "variant": variant,
        "status": status,
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        **fields,
    }
    write_json_atomic(submission_path(coord, task, attempt), record)
    return {
        "ok": True,
        "task": task,
        "attempt": attempt,
        "status": status,
        "next": "Submission recorded. End the session now; the dispatcher runs deterministic checks.",
    }


def _check_json_bom_in_scope(ws: Path, task_id: str) -> list[str]:
    """Quickly detect UTF-8 BOM in JSON files tied to this task's stage report / known artifacts."""
    bad: list[str] = []
    candidates: list[Path] = [ws / "storage" / "stage_reports" / f"{task_id}.json"]
    task_json_map = {
        "A1": ("storage/monolith_profile.json",),
        "A2": ("storage/workload_profile.json",),
        "A3": ("storage/baseline_spec.json",),
        "A4": ("storage/calibration_report.json",),
        "B1": ("storage/b1_units.json",),
        "B2": ("storage/b2_recommendations.json",),
        "B3": ("storage/b3_entry.json",),
        "B4": ("storage/migration_plan.json", "storage/design_space.json"),
    }
    for rel in task_json_map.get(task_id, ()):
        candidates.append(ws / rel)
    for fp in candidates:
        if fp.is_file():
            try:
                if fp.read_bytes().startswith(b"\xef\xbb\xbf"):
                    bad.append(str(fp.relative_to(ws)).replace("\\", "/"))
            except OSError:
                pass
    return bad


def _task_check_names(task_id: str) -> list[str]:
    """Map well-known task IDs to their deterministic done-check names for submit-time preflight."""
    mapping = {
        "A1": ["check_a1_profile"],
        "A2": ["check_a2_workload"],
        "A3": ["check_a3_baseline"],
        "A4": ["check_a4_calibration"],
        "B1": ["check_b1_units"],
        "B2": ["check_b2_recommendations"],
        "B3": ["check_b3_entry"],
        "B4": ["check_b4_migration_plan"],
    }
    if task_id in mapping:
        return mapping[task_id]
    if task_id.startswith("C1_"):
        return ["check_c1_monorepo"]
    if task_id.startswith("C2_"):
        return ["check_c2_cdk"]
    if task_id.startswith("C3_"):
        return ["check_c3_functional"]
    if task_id.startswith("E_INIT_"):
        return [f"check_{task_id.removeprefix('E_INIT_')}_init"]
    if task_id.startswith("D_LOCAL_"):
        return [f"check_{task_id.removeprefix('D_LOCAL_')}_tuned"]
    if task_id == "E_FULL":
        return ["check_e_full"]
    if task_id == "E5":
        return ["check_e5_report"]
    return []


def _check_write_scope_preflight(ws: Path, task_id: str) -> list[str]:
    """V10.1-OPT: Read-only preflight check for out-of-scope edits before exiting session."""
    base_snapshot = os.environ.get("RSI_BASE_SNAPSHOT", "").strip()
    scope_json = os.environ.get("RSI_TASK_SCOPE_JSON", "").strip()
    if not base_snapshot or not scope_json:
        return []
    try:
        from rsi_mono2esls.coord.board import TaskBoard
        from rsi_mono2esls.coord.snapshot import Shadow
        from rsi_mono2esls.coord.template import in_scope

        scope = tuple(json.loads(scope_json))
        always_json = os.environ.get("RSI_ALWAYS_ALLOWED_JSON", "").strip()
        always_allowed = (
            tuple(json.loads(always_json))
            if always_json
            else ("coord/**", "eval/tmp/**", "**/node_modules/**", "**/__pycache__/**", "**/cdk.out/**")
        )
        coord_env = os.environ.get("RSI_COORD_DIR", "").strip()
        peer_scopes: list[str] = []
        if coord_env and Path(coord_env).is_dir():
            coord_path = Path(coord_env)
            board = TaskBoard(coord_path)
            if board.exists():
                tasks_map = board.tasks()
                peer_ids: set[str] = {
                    tid
                    for tid, info in tasks_map.items()
                    if tid != task_id and info.get("status") in ("claimed", "in_progress", "checking")
                }
                # V11.1: Match dispatcher._concurrent_peer_scopes — also include peers that
                # overlapped in events.jsonl since our attempt's spawn (even if they already closed).
                events_path = coord_path / "events.jsonl"
                if events_path.is_file():
                    from rsi_mono2esls.coord.events import EventLog

                    all_events = EventLog(events_path).all()
                    spawn_seq = 0
                    for ev in reversed(all_events):
                        if ev.get("type") == "spawn" and ev.get("task") == task_id:
                            if not ev.get("snapshot") or ev.get("snapshot") == base_snapshot:
                                spawn_seq = int(ev.get("seq", 0))
                                break
                    if spawn_seq > 0:
                        for ev in all_events:
                            if int(ev.get("seq", 0)) < spawn_seq:
                                continue
                            peer = ev.get("task")
                            if (
                                peer
                                and peer != task_id
                                and ev.get("type") in ("spawn", "worker_exit", "checks", "status", "action_start")
                            ):
                                peer_ids.add(str(peer))
                for tid in sorted(peer_ids):
                    spec_obj = (tasks_map.get(tid) or {}).get("spec") or {}
                    for pat in spec_obj.get("scope") or ():
                        if pat not in peer_scopes:
                            peer_scopes.append(pat)
        changes = Shadow(ws).preview_changes(base_snapshot)
        outside = [
            rel
            for _, rel in changes
            if not in_scope(rel, scope)
            and not in_scope(rel, always_allowed)
            and not (bool(peer_scopes) and in_scope(rel, tuple(peer_scopes)))
        ]
        return outside
    except Exception:
        return []


def preflight_submission(ws: Path, task_id: str) -> list[dict[str, str]]:
    """V9-OPT-3 / V10.1-OPT: Run fast deterministic checks inside submit_task so workers fix issues in-session."""
    from rsi_mono2esls.coord.checks import CHECKS, resolve_check

    issues: list[dict[str, str]] = []
    outside = _check_write_scope_preflight(ws, task_id)
    if outside:
        scope_hint = os.environ.get("RSI_TASK_SCOPE_JSON", "[]")
        issues.append({
            "check": "write_scope",
            "summary": f"Out-of-scope files modified/created: {outside[:12]}",
            "fix": (
                f"Move or delete these out-of-scope files before calling submit_task again "
                f"(allowed scope: {scope_hint}). Check whether a helper script resolved a relative --json-out against its script dir instead of cwd."
            ),
        })
    bom_files = _check_json_bom_in_scope(ws, task_id)
    if bom_files:
        issues.append({
            "check": "utf8_no_bom",
            "summary": f"UTF-8 BOM detected in {bom_files}",
            "fix": "Rewrite those JSON files as UTF-8 without BOM before calling submit_task again.",
        })
    for name in _task_check_names(task_id):
        try:
            checker = resolve_check(name, CHECKS)
            res = checker(ws)
        except KeyError:
            continue
        except Exception as exc:
            issues.append({"check": name, "summary": f"check error: {exc}", "fix": "Verify artifact schema and JSON syntax."})
            continue
        if not res.ok:
            issues.append({"check": res.name, "summary": res.summary, "fix": res.relay or res.summary})
    return issues


def submit_task(summary: str, notes: str = "", *, preflight: bool = True) -> dict[str, Any]:
    coord, task, attempt, role, variant = _env()
    ws_env = os.environ.get("RSI_WORKSPACE")
    if preflight and ws_env and role != HANDLER_ROLE and os.environ.get("RSI_DISABLE_SUBMIT_PREFLIGHT") != "1":
        ws_path = Path(ws_env).resolve()
        if ws_path.is_dir():
            issues = preflight_submission(ws_path, task)
            if issues:
                return {
                    "ok": False,
                    "preflight_failed": True,
                    "task": task,
                    "attempt": attempt,
                    "issues": issues,
                    "next": "Fix the preflight issues above in this session and call submit_task again.",
                }
    return _submit("done", summary=summary, notes=notes)


def report_blocked(
    reason: str,
    evidence: str = "",
    suspected_module: str = "",
    architectural_blocker: bool = False,
    related_seed_ids: list[str] | None = None,
) -> dict[str, Any]:
    return _submit(
        "blocked",
        reason=reason,
        evidence=evidence,
        suspected_module=suspected_module,
        architectural_blocker=architectural_blocker,
        related_seed_ids=related_seed_ids or [],
    )


def get_task_context() -> dict[str, Any]:
    coord, task, attempt, role, variant = _env()
    prompt = run_dir(coord, task, attempt) / "prompt.md"
    return {
        "task": task,
        "attempt": attempt,
        "role": role,
        "variant": variant,
        "context": prompt.read_text(encoding="utf-8") if prompt.is_file() else "",
    }


def handler_decide(case: str, action: str, target: str = "", feedback: str = "", rationale: str = "") -> dict[str, Any]:
    coord, task, attempt, role, _ = _env()
    if role != HANDLER_ROLE:
        return {"ok": False, "error": "only the exception handler may call handler_decide"}
    if action not in HANDLER_ACTIONS:
        return {"ok": False, "error": f"action must be one of {HANDLER_ACTIONS}"}
    if action == "reroute" and not target:
        return {"ok": False, "error": "reroute needs a target task id"}
    record = {
        "case": case,
        "action": action,
        "target": target,
        "feedback": feedback,
        "rationale": rationale,
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    write_json_atomic(Path(coord) / "cases" / f"{case}.decision.json", record)
    return {"ok": True, **record, "next": "Decision recorded. End the session now."}


def safe(fn: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except NotDispatched as exc:
        return {"ok": False, "error": str(exc)}
