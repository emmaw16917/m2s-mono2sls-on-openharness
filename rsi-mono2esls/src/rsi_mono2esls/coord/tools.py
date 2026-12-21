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


def submit_task(summary: str, notes: str = "") -> dict[str, Any]:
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
