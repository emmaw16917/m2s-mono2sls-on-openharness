"""Decoupled, deterministic, restartable task-board Dispatcher for rsi-mono2esls."""
from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Callable

from rsi_mono2esls.config_loader import load_defaults
from rsi_mono2esls.coord import harness
from rsi_mono2esls.coord.board import TaskBoard
from rsi_mono2esls.coord.checks import CHECKS, CheckResult, ToolGuard, _clip, _read_json, resolve_check
from rsi_mono2esls.coord.events import EventLog
from rsi_mono2esls.coord.flow import FlowPolicy, HybridMigrationFlow
from rsi_mono2esls.coord.handler import Case, Casebook
from rsi_mono2esls.coord.policy import DISPATCHER_ACTOR
from rsi_mono2esls.coord.prompts import HANDLER_SYSTEM_PROMPT, handler_prompt, worker_prompt
from rsi_mono2esls.coord.snapshot import Shadow
from rsi_mono2esls.coord.template import TaskSpec, Template, in_scope, load_template
from rsi_mono2esls.coord.tools import submission_path
from rsi_mono2esls.coord.workers import (
    Launcher,
    OhLauncher,
    WorkerHandle,
    WorkerJob,
    extract_stream_telemetry,
    role_prompt,
)
from rsi_mono2esls.eval_suite import STAGE_A_TASKS, import_eval_suite

ALWAYS_ALLOWED = ("coord/**", "eval/tmp/**", "**/node_modules/**", "**/__pycache__/**", "**/cdk.out/**")
# V11: Transient test/diagnostic scratch files auto-cleaned without burning a 2-hour worker attempt
HARMLESS_TRANSIENT_OUTSIDE = (
    "tests/functional/report.json",
    "tests/functional/endpoint_coverage.json",
    "tests/functional/results/**",
    "storage/_tmp_*",
    "storage/*_precheck.json",
    "**/*.pyc",
    "**/.pytest_cache/**",
)
MAX_CRASHES = 3
INFRA_BACKOFF_S = (300, 600, 1200, 1800)
MAX_INFRA_FAILURES = 8
MAX_SPAWNS_PER_TASK = 24  # accommodates up to 5 D-local rounds + retries per round
HANDLER_TIMEOUT_S = 20 * 60
HANDLER_MAX_TURNS = 60

EXIT_DONE, EXIT_HUMAN, EXIT_STALLED, EXIT_ERROR, EXIT_STOPPED = 0, 3, 4, 1, 5
HUMAN_KINDS = {"human_accept": "接受", "human_reopen": "重做", "human_rework": "退回"}

_TRANSIENT_API = re.compile(r"\b(429|5\d\d|overloaded|rate.?limit(ed)?|time[sd]? ?out)\b", re.I)
_BILLING_ERROR = re.compile(
    r"(Arrearage|overdue[-_ ]?payment|insufficient[_ ]?quota|account is in good standing|credit balance|billing)",
    re.I,
)


def stream_end_error(run_dir: Path) -> str | None:
    try:
        with (run_dir / "stream.jsonl").open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 8192))
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            return None
        return str(event.get("message") or "") if isinstance(event, dict) and event.get("type") == "error" else None
    return None


def is_billing_error(message: str | None) -> bool:
    """V5-OPT-2: Detect hard account billing/quota errors (e.g. DashScope Arrearage) for immediate clean pause."""
    return bool(message and _BILLING_ERROR.search(message))


def is_infra_error(message: str | None) -> bool:
    if not message:
        return False
    return message.startswith("Network error:") or (
        message.startswith("API error:") and bool(_TRANSIENT_API.search(message))
    )


def other_run_dirs(ws: Path, monolith: Path | None) -> tuple[str, ...]:
    found: list[Path] = []
    parent = ws.parent
    if parent.is_dir():
        found += [d for d in parent.iterdir() if d.is_dir() and d != ws]
    if monolith is not None:
        found = [d for d in found if d != monolith and d not in monolith.parents]
    return tuple(str(d) for d in sorted(found))


def warm_resume_domain(spec: TaskSpec) -> str | None:
    """V9-OPT-2: Compute the strict isolation domain for scoped warm session reuse.

    Returns ``None`` for tasks that MUST stay cold-isolated (e.g. E5 independent audit,
    exception handler). Cross-variant (v0 vs v1 vs v2) and test-author vs developer (A2 vs C1)
    never share a domain.
    """
    stage = (spec.stage or "").upper()
    if spec.role == "handler" or stage in ("E5", "E_FULL", "SELECT_WINNER", "E5_CLEANUP"):
        return None
    if spec.variant:
        if stage in ("C1", "C2", "C3"):
            return f"variant:{spec.variant}:impl"
        if stage == "D_LOCAL":
            return f"variant:{spec.variant}:dlocal"
        return f"task:{spec.id}"
    return f"task:{spec.id}"


class Dispatcher:
    def __init__(
        self,
        ws: Path | str,
        monolith: Path | str | None = None,
        template: Template | str = "hybrid_ae",
        flow: FlowPolicy | None = None,
        launcher: Launcher | None = None,
        checks: dict[str, Callable[[Path], CheckResult]] | None = None,
        actions: dict[str, Callable[[TaskSpec], CheckResult]] | None = None,
        max_workers: int = 1,
        poll_s: float = 2.0,
        handler: bool = True,
        role_prompts: Callable[[str], str] = role_prompt,
        guard: ToolGuard | None = None,
        stamp: Callable[[], dict[str, Any]] = harness.stamp,
        log: Callable[[str], None] = print,
        stop_after: str | None = None,
        no_official_tests: bool = False,
        idle_timeout_min: float | None = None,
        eval_suite_dir: Path | str | None = None,
        warm_resume: bool | None = None,
        resume_max_hops: int | None = None,
        resume_max_input_tokens: int | None = None,
        stage_idle_timeout_min: dict[str, float] | None = None,
        async_eval_mode: str | None = None,
    ):
        self.ws = Path(ws).resolve()
        self.coord = self.ws / "coord"
        self.monolith = Path(monolith).resolve() if monolith else None
        self.template = load_template(template) if isinstance(template, str) else template
        self.flow: FlowPolicy = flow or HybridMigrationFlow()
        self.stop_after = stop_after
        try:
            self.stop_set = set(self.template.upstream(stop_after)) if stop_after else None
        except KeyError:
            raise ValueError(f"--stop-after: {stop_after} is not a task of template {self.template.name}") from None

        self.coord.mkdir(parents=True, exist_ok=True)
        self.events = EventLog(self.coord / "events.jsonl")
        self.board = TaskBoard(self.coord)
        self.shadow = Shadow(self.ws)
        self.launcher = launcher or OhLauncher()
        self.checks = checks if checks is not None else CHECKS
        self.actions: dict[str, Callable[[TaskSpec], CheckResult]] = {
            "human": self._act_human,
            **self.flow.register_actions(self),
            **(actions or {}),
        }
        self.max_workers = max_workers
        self.poll_s = poll_s
        self.handler_enabled = handler
        self.role_prompts = role_prompts
        self.guard = guard or ToolGuard()
        self.stamp = stamp
        self.log = log
        self.cases = Casebook(self.coord, self.events)
        self.running: dict[str, WorkerHandle] = {}
        self._readonly_locked_files: dict[str, list[Path]] = {}
        self.waiting = False
        self.billing_paused_reason: str | None = None
        self.no_official_tests = bool(no_official_tests)
        defaults_cfg = load_defaults()
        coord_cfg = (defaults_cfg.get("coord_optimization") or {})
        eval_contract_cfg = (defaults_cfg.get("eval_contract") or {})
        eff_async_mode = str(async_eval_mode or eval_contract_cfg.get("async_eval_mode", "full_async")).strip().lower()
        if eff_async_mode not in ("full_async", "sync_only"):
            raise ValueError(f"Invalid async_eval_mode: {eff_async_mode!r} (expected 'full_async' or 'sync_only')")
        self.async_eval_mode = eff_async_mode
        eff_idle_min = (
            float(idle_timeout_min)
            if idle_timeout_min is not None
            else float(coord_cfg.get("default_idle_timeout_min", 35.0))
        )
        self.idle_timeout_s = max(0.0, eff_idle_min * 60.0)
        cfg_stage_idle = {str(k).upper(): float(v) for k, v in (coord_cfg.get("stage_idle_timeout_min") or {}).items()}
        if stage_idle_timeout_min:
            cfg_stage_idle.update({str(k).upper(): float(v) for k, v in stage_idle_timeout_min.items()})
        self.stage_idle_timeout_min = cfg_stage_idle
        self.eval_suite_dir = Path(eval_suite_dir).resolve() if eval_suite_dir else None
        self.warm_resume = bool(coord_cfg.get("warm_resume", True)) if warm_resume is None else bool(warm_resume)
        self.resume_max_hops = int(coord_cfg.get("resume_max_hops", 3)) if resume_max_hops is None else int(resume_max_hops)
        self.resume_max_input_tokens = (
            int(coord_cfg.get("resume_max_input_tokens", 260_000))
            if resume_max_input_tokens is None
            else int(resume_max_input_tokens)
        )
        self.foreign_runs = other_run_dirs(self.ws, self.monolith)

    def _official_tests_deny_rules(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Physically block reading external Mono2Sls-artifacts/tests when --no-official-tests is enabled."""
        if not self.no_official_tests or self.monolith is None:
            return (), ()
        deny_paths: list[str] = []
        if len(self.monolith.parents) >= 2:
            tests_dir = self.monolith.parents[1] / "tests"
            deny_paths.append(str(tests_dir))
        deny_cmds = (
            "*Mono2Sls-artifacts/tests*",
            "*Mono2Sls-artifacts\\tests*",
            "*e2e-test-suite-*",
        )
        return tuple(deny_paths), deny_cmds

    # ------------------------------------------------------------------ setup / resume

    def setup(self) -> None:
        if not self.board.exists():
            if self.monolith is None:
                raise ValueError("a new run needs --monolith")
            self.board.init()
            for spec in self.template.tasks:
                self.board.add_task(spec.to_json(), spec.deps)
            self.events.append("harness", stamp=self.stamp())
            run_config_path = self.coord / "run_config.json"
            if self.eval_suite_dir is not None:
                imported = import_eval_suite(self.eval_suite_dir, self.ws)
                if imported.get("async_eval_mode") in ("full_async", "sync_only"):
                    self.async_eval_mode = str(imported["async_eval_mode"])
            else:
                imported = None
            run_config_path.write_text(
                json.dumps(
                    {
                        "async_eval_mode": self.async_eval_mode,
                        "eval_profile": str(getattr(self.flow, "eval_profile", "adaptive")),
                        "no_official_tests": self.no_official_tests,
                        "eval_suite_id": imported["suite_id"] if imported else None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            self.events.append(
                "run_start",
                ws=str(self.ws),
                monolith=str(self.monolith),
                template=self.template.name,
                max_workers=self.max_workers,
                stop_after=self.stop_after,
                no_official_tests=self.no_official_tests,
                async_eval_mode=self.async_eval_mode,
                max_arch_variants=getattr(self.flow, "max_arch_variants", None),
                eval_profile=getattr(self.flow, "eval_profile", "adaptive"),
            )
            self.events.append("tool_baseline", baseline=self.guard.capture())
            if imported is not None:
                self.events.append("eval_suite_imported", **imported)
                for stage_a_id in STAGE_A_TASKS:
                    if stage_a_id in self.board.tasks():
                        self.board.claim(stage_a_id, DISPATCHER_ACTOR)
                        self.board.set_status(stage_a_id, "checking")
                        self.board.report_gate(stage_a_id, True)
                        self.board.close(stage_a_id, comment=f"imported from frozen eval suite {imported['suite_id']}")
                        self.events.append("status", task=stage_a_id, to="closed", reason="eval_suite_imported")
                self.log(f"imported frozen eval suite '{imported['suite_id']}' ({imported['files_copied']} files); Stage A skipped")
            self.shadow.init()
            self.log(f"new run: {len(self.template.tasks)} tasks on the board")
            return

        start = next((e for e in self.events.all() if e["type"] == "run_start"), None)
        if self.monolith is None and start:
            self.monolith = Path(start["monolith"])
        if start and start.get("no_official_tests") and not self.no_official_tests:
            self.no_official_tests = True
        if start and start.get("async_eval_mode") in ("full_async", "sync_only"):
            self.async_eval_mode = str(start["async_eval_mode"])
        if (
            start
            and start.get("max_arch_variants") is not None
            and getattr(self.flow, "max_arch_variants", None) is None
            and hasattr(self.flow, "max_arch_variants")
        ):
            self.flow.max_arch_variants = int(start["max_arch_variants"])
        self.events.append(
            "run_resume",
            stop_after=self.stop_after,
            eval_profile=getattr(self.flow, "eval_profile", "adaptive"),
        )
        self.events.append("harness", stamp=self.stamp(), on="resume")
        self.events.append("tool_baseline", baseline=self.guard.capture(), on="resume")
        self._reconcile()

    def _reconcile(self) -> None:
        for task_id, info in self.board.tasks().items():
            status = info["status"]
            spawn = self.events.last(task_id, "spawn")
            exited = self.events.last(task_id, "worker_exit")
            live_spawn = spawn and (not exited or exited["seq"] < spawn["seq"])
            if status == "in_progress" and live_spawn:
                handle = WorkerHandle(
                    task_id,
                    spawn["attempt"],
                    spawn["worker"],
                    spawn["pid"],
                    spawn["started"],
                    spawn["timeout_s"],
                    Path(spawn["run_dir"]),
                )
                if handle.poll() is None:
                    self.running[task_id] = handle
                    self.events.append("adopt", task=task_id, pid=spawn["pid"])
                else:
                    self._on_exit(handle, timed_out=False, rc=None)
            elif status == "in_progress":
                self.board.set_status(task_id, "open")
                self.events.append("status", task=task_id, to="open", reason="reconcile: no live worker")
            elif status == "checking" and spawn and not self._open_case_for(task_id):
                sub = _read_json(submission_path(self.coord, task_id, spawn["attempt"]))
                self._evaluate(
                    self._spec(task_id),
                    spawn["attempt"],
                    sub,
                    spawn["snapshot"],
                    timed_out=False,
                    spawn_seq=int(spawn.get("seq", 0)),
                )
            elif status == "checking" and not spawn and not self._open_case_for(task_id):
                self.board.report_gate(task_id, False)
                self.board.set_status(task_id, "rework")

        decided = {e.get("case") for e in self.events.all() if e["type"] == "case_decision"}
        for event in self.events.all():
            if event["type"] == "handler_spawn" and event["case"] not in decided:
                case = Case(event["case"], event["kind"], event["task"], Path(event["case_file"]))
                handle = WorkerHandle(
                    event["case"],
                    1,
                    "handler",
                    event["pid"],
                    event["started"],
                    HANDLER_TIMEOUT_S,
                    Path(event["run_dir"]),
                    kind="handler",
                    meta={"case": case},
                )
                if handle.poll() is None:
                    self.running[f"handler:{case.case_id}"] = handle
                else:
                    self._on_handler_exit(handle, timed_out=False)

    def _open_case_for(self, task_id: str) -> bool:
        decided = {e.get("case") for e in self.events.all() if e["type"] == "case_decision"}
        return any(
            e["type"] == "handler_spawn" and e["task"] == task_id and e["case"] not in decided
            for e in self.events.all()
        )

    # ------------------------------------------------------------------ main loop

    def run(self, max_cycles: int | None = None) -> int:
        self.setup()
        cycles = 0
        while True:
            self._collect()
            if self.billing_paused_reason is not None:
                if not self.running:
                    self.log(f"[V5-OPT-2] 调度器因账号欠费/配额耗尽立即暂停（待跑任务保留 open，未打入 needs_human）：{self.billing_paused_reason}")
                    self.events.append("run_end", outcome="billing_paused", reason=self.billing_paused_reason)
                    return EXIT_HUMAN
                time.sleep(self.poll_s)
                continue
            started = self._start_ready()
            if not self.running and not started and not self.waiting:
                outcome = self._outcome()
                if outcome is not None:
                    return self._finish(outcome)
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                return -1
            if (self.running or self.waiting) and not started:
                time.sleep(self.poll_s)

    def _spec(self, task_id: str) -> TaskSpec:
        try:
            return self.template.get(task_id)
        except KeyError:
            return TaskSpec.from_json(self.board.tasks()[task_id]["spec"])

    def _paused(self) -> bool:
        return any(h.kind == "handler" and h.meta["case"].kind == "review" for h in self.running.values())

    def _in_stop_set(self, task_id: str) -> bool:
        if self.stop_set is None or task_id in self.stop_set:
            return True
        return task_id not in {t.id for t in self.template.tasks}

    def _busy_workers(self) -> int:
        return sum(1 for h in self.running.values() if h.kind == "task")

    def _backing_off(self, task_id: str) -> bool:
        last = self.events.last(task_id, "worker_exit")
        return bool(last and last.get("retry_after") and last["retry_after"] > time.time())

    def _start_ready(self) -> int:
        self.waiting = False
        if self._paused() or self.billing_paused_reason is not None or self._busy_workers() >= self.max_workers:
            return 0
        started = 0
        ready = sorted(
            (t for t in self.board.ready() if t not in self.running and self._in_stop_set(t)),
            key=self.template.order,
        )
        held = [t for t in ready if self._backing_off(t)]
        self.waiting = bool(held)
        ready = [t for t in ready if t not in held]
        for task_id in ready:
            if self._busy_workers() >= self.max_workers:
                break
            self._start(task_id)
            started += 1
            if self._paused():
                break
        return started

    def _start(self, task_id: str) -> None:
        spec = self._spec(task_id)
        infra = sum(1 for e in self.events.of_task(task_id, "worker_exit") if e.get("infra"))
        if self.events.count("spawn", task_id) - infra >= MAX_SPAWNS_PER_TASK:
            self.escalate(task_id, f"{task_id} 累计启动超过 {MAX_SPAWNS_PER_TASK} 次，停止自动重试")
            return
        if self.events.reopen_mode(task_id) == "recheck" and spec.runner == "agent" and not self.flow.has_hook(spec.action):
            self._recheck(spec)
        elif spec.runner == "dispatcher" or self.flow.has_hook(spec.action):
            self._run_action(spec)
        else:
            self._spawn(spec)

    def _idle_timeout_s_for(self, task_id: str) -> float:
        """V9-OPT-3: Resolve stage-specific silent idle watchdog threshold."""
        if self.idle_timeout_s <= 0:
            return 0.0
        try:
            stage = (self._spec(task_id).stage or "").upper()
        except KeyError:
            stage = ""
        if stage and stage in self.stage_idle_timeout_min:
            return max(0.0, float(self.stage_idle_timeout_min[stage]) * 60.0)
        return self.idle_timeout_s

    def _collect(self) -> None:
        for key, handle in list(self.running.items()):
            rc = handle.poll()
            timed_out = rc is None and handle.timed_out()
            eff_idle_s = self._idle_timeout_s_for(handle.task_id) if handle.kind == "task" else 0.0
            idle_hang = (
                rc is None
                and not timed_out
                and handle.kind == "task"
                and eff_idle_s > 0
                and handle.idle_timed_out(eff_idle_s)
            )
            if rc is None and not timed_out and not idle_hang:
                continue
            if timed_out or idle_hang:
                handle.kill()
            del self.running[key]
            if handle.kind == "handler":
                self._on_handler_exit(handle, timed_out)
            else:
                self._on_exit(handle, timed_out, rc, idle_hang=idle_hang)

    # ------------------------------------------------------------------ starting tasks

    def _build_disk_checkpoint_summary(self, spec: TaskSpec) -> str:
        """V10.6: Deterministic compact checkpoint summary built from on-disk artifacts.

        Used when a previous attempt timed out, crashed, or exceeded token limits (so ``last_summary``
        may be empty). Returns ``""`` when no meaningful artifacts exist yet.
        """
        lines: list[str] = []
        stage = (spec.stage or "").upper()
        storage = self.ws / "storage"

        if stage in ("A1", "A2", "A3", "A4"):
            existing_stg = [
                name
                for name in ("monolith_profile.json", "workload_profile.json", "baseline_spec.json", "calibration_report.json")
                if (storage / name).is_file()
            ]
            if existing_stg:
                lines.append(f"- 已有 storage 产物：{', '.join(existing_stg)}")
            cal_p = storage / "calibration_report.json"
            if stage == "A4" and cal_p.is_file():
                try:
                    cal_d = json.loads(cal_p.read_text(encoding="utf-8"))
                    lines.append(
                        f"- 现有 calibration_report：r_max_rps={cal_d.get('r_max_rps')}, "
                        f"bottleneck={cal_d.get('bottleneck_resource')}, r2={cal_d.get('r_squared')}"
                    )
                except Exception:
                    pass
            if stage == "A4":
                masg = self.ws / "eval" / "masg_baseline"
                std_pts = ("L0", "L1", "L2", "L3", "L4", "L5", "L6_15x", "BURST")
                done_pts: list[str] = []
                miss_pts: list[str] = []
                for lbl in std_pts:
                    pt_p = masg / lbl / "point.json"
                    if pt_p.is_file():
                        try:
                            pd = json.loads(pt_p.read_text(encoding="utf-8"))
                            can_n = len(((pd.get("async_canary") or {}).get("by_canary") or {}))
                            done_pts.append(f"{lbl}(rps={pd.get('target_rps')},can={can_n})")
                        except Exception:
                            done_pts.append(lbl)
                    else:
                        miss_pts.append(lbl)
                if done_pts:
                    lines.append(f"- 已归档 M-asg 点：{', '.join(done_pts)}")
                    if miss_pts:
                        lines.append(f"- 缺失 M-asg 点：{', '.join(miss_pts)}")
                    else:
                        lines.append("- 全部 8/8 M-asg 标准点已存在（请核对 canary 完整性与 A4.json）")
                for fg_cand in (
                    self.ws / "eval" / "tmp" / "a4_report.json",
                    self.ws / "baseline_infra" / "a4_report.json",
                ):
                    if fg_cand.is_file():
                        try:
                            fd = json.loads(fg_cand.read_text(encoding="utf-8"))
                            if isinstance(fd, dict) and ("passed" in fd or "summary" in fd):
                                lines.append(f"- 功能验收报告 {fg_cand.relative_to(self.ws)}：passed={fd.get('passed')}, total={fd.get('total')}")
                                break
                        except Exception:
                            pass
        elif spec.variant:
            v = spec.variant
            c3_p = storage / "c3_functional_gate.json"
            if c3_p.is_file() and stage in ("C1", "C2", "C3"):
                try:
                    c3 = json.loads(c3_p.read_text(encoding="utf-8"))
                    lines.append(f"- C3 门禁：passed={c3.get('passed')}, failures={len(c3.get('failures') or [])}")
                except Exception:
                    pass
            for tag, p in (
                ("init", self.ws / "eval" / "variants" / f"{v}-init.json"),
                ("tuned", self.ws / "eval" / "variants" / f"{v}-tuned.json"),
            ):
                if p.is_file():
                    lines.append(f"- 已有变体报告：{p.relative_to(self.ws)} ({tag})")
        elif stage == "E_FULL":
            ef = self.ws / "eval" / "e_full_metrics_and_cost.json"
            if ef.is_file():
                lines.append("- 已有 eval/e_full_metrics_and_cost.json")

        if not lines:
            return ""
        return (
            f"## 磁盘 Checkpoint 摘要（{spec.id}）\n"
            + "\n".join(lines)
            + "\n- 提示：优先基于已有合法 Checkpoint 增量续跑（A4 请用 `bench-sweep --resume`），不要从头重跑已完成项。\n"
        )

    def _resolve_warm_resume(self, spec: TaskSpec) -> tuple[str | None, str | None, str]:
        """V9-OPT-2 / V10.6: Return ``(domain, resume_session_id, compact_handoff_block)`` for ``spec``."""
        domain = warm_resume_domain(spec)
        if not self.warm_resume or domain is None:
            return None, None, ""
        all_events = self.events.all()
        dead_sids: set[str] = set()
        for e in all_events:
            if e.get("type") != "worker_exit" or e.get("resume_domain") != domain:
                continue
            sid = e.get("session_id")
            if sid and (e.get("crashed") or e.get("timed_out") or e.get("idle_hang")):
                dead_sids.add(str(sid))
            # V10.6: If resuming a session crashed fast (<=60s), blacklist the source session to avoid 3x crash loops
            rsid = e.get("resumed_from_session")
            if rsid and e.get("crashed") and float(e.get("duration_s") or 0.0) <= 60.0:
                dead_sids.add(str(rsid))
            if sid and e.get("task") and e.get("attempt"):
                err_p = self.coord / "run" / f"{e['task']}-a{e['attempt']}" / "stderr.log"
                try:
                    if err_p.is_file() and "Session not found:" in err_p.read_text(encoding="utf-8", errors="replace"):
                        dead_sids.add(str(sid))
                except OSError:
                    pass
        # Find the most recent clean exited attempt in the exact same isolation domain
        candidates = [
            e
            for e in all_events
            if e.get("type") == "worker_exit"
            and e.get("resume_domain") == domain
            and not e.get("crashed")
            and not e.get("timed_out")
            and not e.get("idle_hang")
        ]
        disk_ckpt = self._build_disk_checkpoint_summary(spec)
        if not candidates:
            return domain, None, disk_ckpt
        prev = candidates[-1]
        prev_hops = int(prev.get("resume_hops") or 0)
        prev_tokens = int(prev.get("last_input_tokens") or 0)
        prev_sid = prev.get("session_id") or None
        can_native = (
            bool(prev_sid)
            and str(prev_sid) not in dead_sids
            and prev_hops < self.resume_max_hops
            and (prev_tokens == 0 or prev_tokens < self.resume_max_input_tokens)
        )
        summary = str(prev.get("last_summary") or "").strip()
        handoff = ""
        if summary:
            mode_note = (
                f"已复用同作用域会话 `{prev_sid}` (hop {prev_hops + 1}/{self.resume_max_hops})"
                if can_native
                else "上轮已达到上下文/跳数上限或 CLI 未生成原生快照，已切回干净会话并附带紧凑交接摘要"
            )
            handoff = (
                f"## Warm Resume 交接摘要（域 `{domain}`，来自 `{prev.get('task')} a{prev.get('attempt')}`）\n"
                f"- 模式：{mode_note}\n"
                f"- 上轮输入 tokens：{prev_tokens}\n"
                f"- 上轮收尾摘要：{summary}\n"
                f"- 提示：优先基于工作区现有合法 Checkpoint 继续增量修改，不要从头重复扫描全部文件。\n"
            )
        if disk_ckpt:
            handoff = f"{handoff}\n{disk_ckpt}" if handoff else disk_ckpt
        return domain, (str(prev_sid) if can_native else None), handoff

    def _spawn(self, spec: TaskSpec) -> None:
        attempt = self.events.count("spawn", spec.id) + 1
        feedback = [
            {"source": f.get("source"), "text": f.get("text", "")}
            for f in self.events.pending_feedback(spec.id)
        ]
        resume_domain, resume_sid, handoff_block = self._resolve_warm_resume(spec)
        if handoff_block:
            feedback.insert(0, {"source": "warm_resume", "text": handoff_block})
        assert self.monolith is not None
        extra_deny_read, extra_deny_cmds = self._official_tests_deny_rules()
        short_role = (spec.role or "rsi-developer").removeprefix("rsi-")
        worker_name = f"{short_role}-{spec.id}-a{attempt}"
        self.board.claim(spec.id, worker_name)
        snapshot = self.shadow.snapshot(f"before {spec.id} a{attempt}")
        job = WorkerJob(
            task_id=spec.id,
            attempt=attempt,
            role=spec.role or "rsi-developer",
            ws=self.ws,
            coord_dir=self.coord,
            system_prompt=self.role_prompts(spec.role or "rsi-developer"),
            prompt=worker_prompt(
                spec,
                self.ws,
                self.monolith,
                attempt,
                feedback,
                fast_eval=bool(getattr(self.flow, "fast_eval", False)),
                eval_profile=str(getattr(self.flow, "eval_profile", "adaptive")),
                no_official_tests=self.no_official_tests,
            ),
            scope=spec.scope,
            max_turns=spec.max_turns,
            timeout_s=spec.timeout_min * 60,
            variant=spec.variant or "",
            eval_profile=str(getattr(self.flow, "eval_profile", "adaptive")),
            deny_read=self.foreign_runs + extra_deny_read,
            deny_commands=extra_deny_cmds,
            resume_session_id=resume_sid,
            resume_domain=resume_domain,
            base_snapshot=snapshot,
            always_allowed=ALWAYS_ALLOWED,
        )
        self._lock_readonly_upstream(spec)
        handle = self.launcher.start(job)
        self.running[spec.id] = handle
        self.events.append(
            "spawn",
            task=spec.id,
            attempt=attempt,
            worker=job.worker_name,
            pid=handle.pid,
            started=handle.started,
            timeout_s=job.timeout_s,
            run_dir=str(handle.run_dir),
            snapshot=snapshot,
            feedback_items=len(feedback),
            resume_domain=resume_domain,
            resumed_from_session=resume_sid,
        )
        self.log(f"{spec.id}: started {job.worker_name} (pid {handle.pid})")

    def _recheck(self, spec: TaskSpec) -> None:
        self.board.claim(spec.id, DISPATCHER_ACTOR)
        self.board.set_status(spec.id, "checking")
        self.events.append("recheck", task=spec.id)
        results = self._done_checks(spec)
        self.events.append("checks", task=spec.id, mode="recheck", results=[r.to_event() for r in results])
        if all(r.ok for r in results):
            self.log(f"{spec.id}: recheck passed")
            self.pass_task(spec.id)
        else:
            self.board.report_gate(spec.id, False)
            self.add_feedback(spec.id, "recheck", self._relay(spec, results))
            self.board.set_status(spec.id, "rework")

    def _run_action(self, spec: TaskSpec) -> None:
        self.board.claim(spec.id, DISPATCHER_ACTOR)
        self.events.append("action_start", task=spec.id, action=spec.action)
        try:
            assert spec.action is not None
            result = self.actions[spec.action](spec)
        except Exception as exc:
            result = CheckResult(spec.action or spec.id, False, f"{type(exc).__name__}: {exc}")
        self.board.set_status(spec.id, "checking")
        results = [result]
        if result.ok:
            results += self._done_checks(spec)
        self.events.append("checks", task=spec.id, mode="action", results=[r.to_event() for r in results])
        if all(r.ok for r in results):
            self.log(f"{spec.id}: {result.summary}")
            self.pass_task(spec.id)
        elif result.detail.get("escalate"):
            self.escalate(spec.id, result.summary)
        elif self.flow.on_task_failed(spec, results, self):
            return
        else:
            self.board.report_gate(spec.id, False)
            self._open_case(
                "exhausted",
                spec.id,
                f"调度器动作 {spec.action} 未通过",
                {"检查结果": self._results_text(results)},
            )

    # ------------------------------------------------------------------ evaluating attempts

    def _lock_readonly_upstream(self, spec: TaskSpec) -> None:
        """V11: Physically chmod frozen upstream files read-only (0o444) during live OhLauncher A3/A4/C3 runs
        so accidental subprocess writes fail immediately in-session with PermissionError instead of 2h rollbacks."""
        if self.launcher.__class__.__name__ != "OhLauncher":
            return
        if spec.id not in ("A3", "A4") and spec.stage != "C3":
            return
        candidates: list[Path] = []
        for rel in ("storage/monolith_profile.json", "storage/workload_profile.json"):
            p = self.ws / rel
            if p.is_file() and not in_scope(rel, spec.scope):
                candidates.append(p)
        if spec.id == "A4" or spec.stage == "C3":
            bs_p = self.ws / "storage" / "baseline_spec.json"
            if bs_p.is_file() and not in_scope("storage/baseline_spec.json", spec.scope):
                candidates.append(bs_p)
        for sub_dir in ("tests/functional", "seed_data"):
            d = self.ws / sub_dir
            if not d.is_dir():
                continue
            for fp in d.rglob("*"):
                if fp.is_file() and "__pycache__" not in fp.parts:
                    rel_p = fp.relative_to(self.ws).as_posix()
                    if not in_scope(rel_p, spec.scope):
                        candidates.append(fp)
        locked: list[Path] = []
        for fp in candidates:
            try:
                fp.chmod(stat.S_IREAD)
                locked.append(fp)
            except OSError:
                pass
        if locked:
            self._readonly_locked_files[spec.id] = locked

    def _unlock_readonly_upstream(self, task_id: str) -> None:
        for fp in self._readonly_locked_files.pop(task_id, ()):
            try:
                if fp.exists():
                    fp.chmod(stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass

    def _on_exit(self, handle: WorkerHandle, timed_out: bool, rc: int | None, *, idle_hang: bool = False) -> None:
        task_id, attempt = handle.task_id, handle.attempt
        self._unlock_readonly_upstream(task_id)
        sub = _read_json(submission_path(self.coord, task_id, attempt))
        aborted = timed_out or idle_hang
        api_error = stream_end_error(handle.run_dir) if sub is None and not aborted else None
        billing = is_billing_error(api_error)
        infra = (not billing) and is_infra_error(api_error)
        crashed = sub is None and not aborted and (infra or billing or rc != 0)
        extra: dict[str, Any] = {}
        if idle_hang:
            extra["idle_hang"] = True
        wait = 0
        if billing:
            extra = {**extra, "billing_error": True, "api_error": (api_error or "")[:300]}
        elif infra:
            n = self.events.crashes(task_id, infra=True) + 1
            wait = INFRA_BACKOFF_S[min(n, len(INFRA_BACKOFF_S)) - 1]
            extra = {**extra, "infra": True, "api_error": (api_error or "")[:300], "retry_after": time.time() + wait}
        spawn = self.events.last(task_id, "spawn")
        telemetry = extract_stream_telemetry(handle.run_dir)
        resume_domain = (spawn or {}).get("resume_domain")
        resumed_sid = (spawn or {}).get("resumed_from_session")
        prev_hops = 0
        if resumed_sid and resume_domain:
            prev_exits = [
                e
                for e in self.events.all()
                if e.get("type") == "worker_exit"
                and e.get("resume_domain") == resume_domain
                and e.get("session_id") == resumed_sid
            ]
            if prev_exits:
                prev_hops = int(prev_exits[-1].get("resume_hops") or 0) + 1
        self.events.append(
            "worker_exit",
            task=task_id,
            attempt=attempt,
            rc=rc,
            timed_out=timed_out,
            submitted=sub is not None,
            crashed=crashed,
            duration_s=round(time.time() - handle.started),
            resume_domain=resume_domain,
            resume_hops=prev_hops,
            session_id=telemetry["session_id"] or resumed_sid,
            last_input_tokens=telemetry["last_input_tokens"],
            last_summary=telemetry["last_summary"],
            **extra,
        )
        if billing:
            self.board.set_status(task_id, "open", comment="paused on billing/quota error")
            self.billing_paused_reason = (api_error or "billing/quota error")[:300]
            self.events.append("billing_pause", task=task_id, reason=self.billing_paused_reason)
            self.log(f"{task_id}: billing/quota error detected; pausing dispatcher cleanly without needs_human")
            return
        if infra:
            n = self.events.crashes(task_id, infra=True)
            if n >= MAX_INFRA_FAILURES:
                self.board.set_status(task_id, "checking")
                self.escalate(task_id, f"连续 {n} 次因模型 API 不可用中断：{(api_error or '')[:200]}")
            else:
                self.board.set_status(task_id, "open")
            return
        if crashed:
            if self.events.crashes(task_id, infra=False) >= MAX_CRASHES:
                self.board.set_status(task_id, "checking")
                self.escalate(task_id, f"worker 连续崩溃 {MAX_CRASHES} 次（rc={rc}）")
            else:
                self.board.set_status(task_id, "open")
            return
        assert spawn is not None
        self.board.set_status(task_id, "checking")
        self._evaluate(
            self._spec(task_id),
            attempt,
            sub,
            spawn["snapshot"],
            timed_out,
            spawn_seq=int(spawn.get("seq", 0)),
            idle_hang=idle_hang,
        )

    def _concurrent_peer_scopes(self, task_id: str, spawn_seq: int) -> tuple[str, ...]:
        """Collect write-scope patterns of sibling tasks that overlapped in time with this attempt.

        Prevents parallel workers (--max-workers > 1) sharing a single Shadow git worktree from
        misclassifying each other's in-scope files as out-of-scope violations and mutually reverting them.
        """
        peer_ids: set[str] = {
            h.task_id
            for h in self.running.values()
            if h.kind == "task" and h.task_id != task_id
        }
        if spawn_seq > 0:
            for ev in self.events.all():
                seq = int(ev.get("seq", 0))
                if seq < spawn_seq:
                    continue
                et = ev.get("type")
                peer = ev.get("task")
                if not peer or peer == task_id:
                    continue
                if et in ("spawn", "worker_exit", "checks", "status", "action_start"):
                    peer_ids.add(str(peer))

        scopes: list[str] = []
        for pid in sorted(peer_ids):
            try:
                peer_spec = self._spec(pid)
            except KeyError:
                continue
            for pat in peer_spec.scope:
                if pat not in scopes:
                    scopes.append(pat)
        return tuple(scopes)

    def _evaluate(
        self,
        spec: TaskSpec,
        attempt: int,
        sub: dict[str, Any] | None,
        snapshot: str,
        timed_out: bool,
        spawn_seq: int = 0,
        idle_hang: bool = False,
    ) -> None:
        results: list[CheckResult] = []
        changes = self.shadow.changes(snapshot)
        peer_scopes = self._concurrent_peer_scopes(spec.id, spawn_seq)
        peer_ignored = [
            (s, p)
            for s, p in changes
            if not in_scope(p, spec.scope)
            and not in_scope(p, ALWAYS_ALLOWED)
            and bool(peer_scopes)
            and in_scope(p, peer_scopes)
        ]
        outside = [
            (s, p)
            for s, p in changes
            if not in_scope(p, spec.scope)
            and not in_scope(p, ALWAYS_ALLOWED)
            and not (bool(peer_scopes) and in_scope(p, peer_scopes))
        ]
        if outside:
            self.shadow.restore(snapshot, outside)
            harmless = [(s, p) for s, p in outside if in_scope(p, HARMLESS_TRANSIENT_OUTSIDE)]
            real_outside = [(s, p) for s, p in outside if not in_scope(p, HARMLESS_TRANSIENT_OUTSIDE)]
            if not real_outside:
                own_cnt = max(0, len(changes) - len(outside) - len(peer_ignored))
                results.append(
                    CheckResult(
                        "write_scope",
                        True,
                        f"{own_cnt} changes, all in scope ({len(harmless)} transient byproducts auto-cleaned)",
                    )
                )
            else:
                shown = [p for _, p in real_outside]
                kept_cnt = max(0, len(changes) - len(outside) - len(peer_ignored))
                results.append(
                    CheckResult(
                        "write_scope",
                        False,
                        f"{len(real_outside)} out-of-scope changes reverted ({kept_cnt} in-scope checkpoint files kept)",
                        detail={"paths": shown, "kept_checkpoint_count": kept_cnt},
                        relay=(
                            f"上一次尝试修改了任务写范围之外的文件，已被自动撤销：{shown}。"
                            f"合法写范围内的 {kept_cnt} 个 Checkpoint 文件已保留（无需重写）。仅允许写：{list(spec.scope)}。"
                        ),
                    )
                )
        else:
            own_cnt = len(changes) - len(peer_ignored)
            note = f" ({len(peer_ignored)} concurrent-peer paths ignored)" if peer_ignored else ""
            results.append(CheckResult("write_scope", True, f"{own_cnt} changes, all in scope{note}"))

        tools = self.guard.violations()
        if tools["repo_new"]:
            self.guard.revert(tools["repo_new"])
        tools_bad = tools["repo_new"] + tools["repo_changed"]
        results.append(
            CheckResult(
                "tools_unchanged",
                not tools_bad,
                "pipeline tools untouched" if not tools_bad else f"tools changed: {tools_bad}",
                relay="" if not tools_bad else f"禁止修改流水线代码/工具（{tools_bad}）。",
            )
        )

        if idle_hang:
            idle_min = round(self._idle_timeout_s_for(spec.id) / 60.0, 1)
            results.append(
                CheckResult(
                    "finished_in_time",
                    False,
                    f"killed after {idle_min} min silent idle hang",
                    relay=(
                        f"上次执行检测到子进程静默卡死超过 {idle_min} 分钟无任何输出（常见原因：Node.js 验证脚本未显式调用 "
                        "`process.exit(code)` 导致 HTTP keep-alive 挂起，或本地测试 HTTP Server 未 `server.close()`），"
                        "调度器已提前清理进程树。请修复退出逻辑后继续。"
                    ),
                )
            )
        elif timed_out:
            results.append(
                CheckResult(
                    "finished_in_time",
                    False,
                    f"killed after {spec.timeout_min} min",
                    relay=f"上次执行超过 {spec.timeout_min} 分钟上限被终止，请收敛范围并调用 submit_task。",
                )
            )
        elif sub is None:
            results.append(
                CheckResult(
                    "submitted",
                    False,
                    "ended without submit_task",
                    relay="上次会话未调用 submit_task 即退出；完成后必须调用 mcp__rsi-server__submit_task。",
                )
            )
        blocked = sub is not None and sub.get("status") == "blocked"
        if blocked:
            results.append(
                CheckResult(
                    "not_blocked",
                    False,
                    f"worker reported blocked: {str(sub.get('reason', ''))[:200]}",
                    relay=f"上次报告受阻：{sub.get('reason', '')}\n证据：{sub.get('evidence', '')}",
                )
            )

        if results[0].ok and not tools_bad and not timed_out and not blocked and sub is not None:
            results += self._done_checks(spec)

        self.events.append("checks", task=spec.id, attempt=attempt, results=[r.to_event() for r in results])

        if tools["repo_changed"]:
            self.escalate(spec.id, f"worker 修改了流水线受保护文件：{tools['repo_changed']}")
            return
        if all(r.ok for r in results):
            self.log(f"{spec.id}: attempt {attempt} passed")
            self.pass_task(spec.id)
            return

        self.log(f"{spec.id}: attempt {attempt} failed: {[r.summary for r in results if not r.ok]}")
        if blocked and sub is not None and self.flow.on_task_blocked(spec, sub, self):
            return
        if self.flow.on_task_failed(spec, results, self):
            return
        self._fail(spec, results)

    def _done_checks(self, spec: TaskSpec) -> list[CheckResult]:
        results: list[CheckResult] = []
        for name in spec.check:
            try:
                results.append(resolve_check(name, self.checks)(self.ws))
            except Exception as exc:
                results.append(
                    CheckResult(
                        name,
                        False,
                        f"check crashed: {type(exc).__name__}: {exc}",
                        relay=f"检查 {name} 运行异常：{exc}",
                    )
                )
        results += self.flow.extra_checks(spec, self)
        return results

    def _relay(self, spec: TaskSpec, results: list[CheckResult]) -> str:
        parts = [r.relay for r in results if not r.ok and r.relay]
        report = self.ws / "storage" / "stage_reports" / f"{spec.id}.json"
        if report.is_file() and spec.runner == "agent":
            parts.append("上一次阶段报告：\n" + _clip(report.read_text(encoding="utf-8", errors="replace")))
        return "\n\n".join(parts) or "上一次尝试未通过确定性门禁。"

    # ------------------------------------------------------------------ public helpers for FlowPolicy

    def pass_task(self, task_id: str) -> None:
        spec = self._spec(task_id)
        self.board.report_gate(task_id, True)
        self.board.close(task_id)
        self.events.append("status", task=task_id, to="closed")
        self.flow.on_task_closed(spec, self)

    def _fail(self, spec: TaskSpec, results: list[CheckResult]) -> None:
        self.board.report_gate(spec.id, False)
        self.add_feedback(spec.id, "checks", self._relay(spec, results))
        if self.events.attempts(spec.id) >= self.template.max_attempts:
            self._open_case(
                "exhausted",
                spec.id,
                f"{spec.id} 用完了 {self.template.max_attempts} 次尝试",
                {"最后一次检查结果": self._results_text(results)},
            )
        else:
            self.board.set_status(spec.id, "rework")

    def add_feedback(self, task_id: str, source: str, text: str) -> None:
        self.events.append("feedback", task=task_id, source=source, text=text)

    def rework_budget_ok(self, target: str) -> bool:
        used = sum(
            1
            for e in self.events.of_task(target, "round_start")
            if e.get("cause") == "rework" and e.get("reason") != "human"
        )
        return used < self.template.max_rework_rounds

    def request_rework(
        self,
        target: str,
        feedback: str,
        reason: str,
        by: str,
        mode: str = "rerun",
        downstream_mode_override: dict[str, str] | None = None,
    ) -> None:
        self.events.append("round_start", task=target, cause="rework", reason=reason, mode=mode, by=by)
        self.add_feedback(target, by, feedback)
        self.board.reopen(target)
        overrides = downstream_mode_override or {}
        for downstream in self.board.downstream_of(target):
            if self.board.status(downstream) == "closed":
                self.board.set_status(downstream, "stale")
                self.board.set_status(downstream, "open")
                ds_mode = overrides.get(downstream) or self._spec(downstream).on_stale
                self.events.append(
                    "round_start",
                    task=downstream,
                    cause="stale",
                    mode=ds_mode,
                    by=target,
                )
        self.log(f"{target}: reworked ({reason}, requested by {by})")

    def wait_for_upstream(self, task_id: str, reason: str) -> None:
        self.board.report_gate(task_id, False)
        self.events.append("round_start", task=task_id, cause="upstream_rework", reason=reason, mode="rerun")
        self.board.set_status(task_id, "rework")

    def escalate(self, task_id: str, reason: str) -> None:
        status = self.board.status(task_id)
        if status == "stale":
            self.board.set_status(task_id, "open")
            status = "open"
        if status in ("open", "rework"):
            self.board.claim(task_id, DISPATCHER_ACTOR)
            status = "in_progress"
        if status == "in_progress":
            self.board.set_status(task_id, "checking")
        self.board.set_status(task_id, "needs_human")
        self.board.comment(task_id, f"交给人：{reason}")
        self.events.append("escalate", task=task_id, reason=reason)
        self.log(f"{task_id}: needs_human: {reason}")

    def human_gate(self, gate_id: str, question: str, blocks: list[str]) -> None:
        if gate_id in self.board.tasks():
            if self.board.status(gate_id) == "closed":
                self.board.reopen(gate_id)
                self.events.append("round_start", task=gate_id, cause="asked_again", mode="rerun")
                self.escalate(gate_id, question)
            return
        spec = TaskSpec(id=gate_id, runner="dispatcher", action="human")
        self.board.add_task(spec.to_json())
        for task in blocks:
            if task in self.board.tasks():
                self.board.add_dep(task, gate_id)
        self.escalate(gate_id, question)

    def _act_human(self, spec: TaskSpec) -> CheckResult:
        return CheckResult("human", False, "waiting for human resolution", detail={"escalate": True})

    # ------------------------------------------------------------------ Exception Handler Cases

    def _case_in_round(self, task_id: str) -> bool:
        events = self.events.of_task(task_id, "case_open", "round_start")
        last_round = max(
            (i for i, e in enumerate(events) if e["type"] == "round_start" and e.get("cause") != "handler_retry"),
            default=-1,
        )
        return any(e["type"] == "case_open" and e.get("kind") != "review" for e in events[last_round + 1 :])

    def _open_case(self, kind: str, task_id: str, title: str, sections: dict[str, str]) -> None:
        if not self.handler_enabled or (kind != "review" and self._case_in_round(task_id)):
            if kind != "review":
                self.escalate(task_id, title)
            return
        sections = {
            **sections,
            "任务定义": json.dumps(self._spec(task_id).to_json(), ensure_ascii=False, indent=2),
        }
        case = self.cases.open(kind, task_id, title, sections)
        job = WorkerJob(
            task_id=case.case_id,
            attempt=1,
            role="handler",
            ws=self.ws,
            coord_dir=self.coord,
            system_prompt=HANDLER_SYSTEM_PROMPT,
            prompt=handler_prompt(case.case_id, case.path, self.cases.journal, self.ws, kind),
            scope=(),
            max_turns=HANDLER_MAX_TURNS,
            timeout_s=HANDLER_TIMEOUT_S,
            read_coord=True,
            deny_read=self.foreign_runs,
        )
        self._lock_readonly_upstream(spec)
        handle = self.launcher.start(job)
        handle.kind = "handler"
        handle.meta = {"case": case}
        self.running[f"handler:{case.case_id}"] = handle
        self.events.append(
            "handler_spawn",
            task=task_id,
            case=case.case_id,
            kind=kind,
            case_file=str(case.path),
            pid=handle.pid,
            started=handle.started,
            run_dir=str(handle.run_dir),
        )

    def _on_handler_exit(self, handle: WorkerHandle, timed_out: bool) -> None:
        case: Case = handle.meta["case"]
        decision = case.decision()
        task_id = case.task_id
        action = (decision or {}).get("action")
        if decision is None or timed_out:
            self.escalate(task_id, f"异常处理者未给出决定（{case.case_id}）")
            applied = "交给人"
        elif action == "retry":
            self.events.append("round_start", task=task_id, cause="handler_retry", reason=case.case_id, mode="rerun")
            self.add_feedback(task_id, f"exception handler {case.case_id}", decision.get("feedback", ""))
            self.board.set_status(task_id, "rework")
            applied = "当前任务再试一轮"
        elif (
            action == "reroute"
            and decision.get("target") in self.board.tasks()
            and task_id in self.board.downstream_of(decision["target"])
            and self.rework_budget_ok(decision["target"])
        ):
            self.request_rework(decision["target"], decision.get("feedback", ""), reason="handler", by=case.case_id)
            self.wait_for_upstream(task_id, case.case_id)
            applied = f"退回 {decision['target']}"
        else:
            self.escalate(task_id, decision.get("rationale") or f"异常处理者决定 {action}")
            applied = "交给人"
        self.cases.record(case, decision, applied)

    # ------------------------------------------------------------------ outcome & run report

    def _outcome(self) -> str | None:
        statuses = {t: info["status"] for t, info in self.board.tasks().items()}
        if all(s == "closed" for s in statuses.values()):
            return "done"
        if any(s == "needs_human" for s in statuses.values()):
            return "needs_human"
        if self.stop_after and statuses.get(self.stop_after) == "closed":
            return "stopped"
        return "stalled"

    def _finish(self, outcome: str) -> int:
        self.events.append("run_end", outcome=outcome, stop_after=self.stop_after)
        report = self.coord / "report.md"
        report.write_text(self.report(outcome), encoding="utf-8")
        self.log(f"run {outcome}; report: {report}")
        return {"done": EXIT_DONE, "needs_human": EXIT_HUMAN, "stopped": EXIT_STOPPED}.get(outcome, EXIT_STALLED)

    @staticmethod
    def _results_text(results: list[CheckResult]) -> str:
        return "\n".join(f"- {r.name}: {'通过' if r.ok else '未通过'} — {r.summary}\n{r.relay}" for r in results)

    def report(self, outcome: str) -> str:
        tasks = self.board.tasks()
        lines = [
            f"# rsi-mono2esls 运行报告：{self.ws.name}",
            "",
            f"- 结果：**{outcome}**",
            f"- 单体：{self.monolith}",
            f"- 模板：{self.template.name}",
            "",
            "| 任务 | 变体 | 状态 | 启动次数 | 最后检查 |",
            "|---|---|---|---|---|",
        ]
        for task_id, info in sorted(tasks.items(), key=lambda kv: self.template.order(kv[0])):
            variant = (info.get("spec") or {}).get("variant") or "-"
            last = self.events.last(task_id, "checks")
            last_text = "；".join(f"{r['name']}{'✓' if r['ok'] else '✗'}" for r in (last or {}).get("results", []))
            lines.append(
                f"| {task_id} | {variant} | {info['status']} | {self.events.count('spawn', task_id)} | {last_text} |"
            )
        return "\n".join(lines) + "\n"
