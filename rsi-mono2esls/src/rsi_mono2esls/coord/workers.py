"""Starting and watching OpenHarness (`oh -p`) or fake-test worker processes."""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from rsi_mono2esls.config_loader import AGENTS_DIR, PACKAGE_ROOT
from rsi_mono2esls.coord.tools import run_dir as task_run_dir

OH_EXE = Path(sys.executable).parent / "Scripts" / "oh.exe"
USER_AGENTS_DIR = Path.home() / ".openharness" / "agents"
SETTINGS_FILE = Path.home() / ".openharness" / "settings.json"
INLINE_PROMPT_LIMIT = 20000
MCP_SERVER_NAME = "rsi-server"


@dataclass
class WorkerJob:
    task_id: str
    attempt: int
    role: str
    ws: Path
    coord_dir: Path
    system_prompt: str
    prompt: str
    scope: tuple[str, ...]
    max_turns: int
    timeout_s: float
    variant: str = ""
    eval_profile: str = "adaptive"
    read_coord: bool = False
    deny_read: tuple[str, ...] = ()
    deny_commands: tuple[str, ...] = ()
    resume_session_id: str | None = None
    resume_domain: str | None = None
    base_snapshot: str = ""
    always_allowed: tuple[str, ...] = ()

    @property
    def run_dir(self) -> Path:
        return task_run_dir(self.coord_dir, self.task_id, self.attempt)

    @property
    def worker_name(self) -> str:
        short = self.role.removeprefix("rsi-")
        return f"{short}-{self.task_id}-a{self.attempt}"

    def env(self) -> dict[str, str]:
        import json as _json

        extra: dict[str, str] = {}
        if self.base_snapshot:
            extra["RSI_BASE_SNAPSHOT"] = self.base_snapshot
        if self.scope:
            extra["RSI_TASK_SCOPE_JSON"] = _json.dumps(list(self.scope), ensure_ascii=False)
        if self.always_allowed:
            extra["RSI_ALWAYS_ALLOWED_JSON"] = _json.dumps(list(self.always_allowed), ensure_ascii=False)
        return {
            "RSI_WORKSPACE": str(self.ws),
            "RSI_COORD_DIR": str(self.coord_dir),
            "RSI_TASK_ID": self.task_id,
            "RSI_ATTEMPT": str(self.attempt),
            "RSI_ROLE": self.role,
            "RSI_VARIANT": self.variant,
            "RSI_EVAL_PROFILE": self.eval_profile,
            "PYTHONUTF8": "1",
            **extra,
        }


@dataclass
class WorkerHandle:
    task_id: str
    attempt: int
    worker: str
    pid: int
    started: float
    timeout_s: float
    run_dir: Path
    proc: subprocess.Popen | None = None
    kind: str = "task"  # task | handler
    meta: dict[str, Any] = field(default_factory=dict)

    def poll(self) -> int | None:
        if self.proc is not None:
            return self.proc.poll()
        return None if pid_alive(self.pid) else -1

    def timed_out(self, now: float | None = None) -> bool:
        return (now or time.time()) - self.started > self.timeout_s

    def last_activity_ts(self) -> float:
        """Return newest activity timestamp across start time, stream.jsonl, and stderr.log (V4-OPT-1)."""
        latest = float(self.started)
        for fname in ("stream.jsonl", "stderr.log"):
            p = self.run_dir / fname
            try:
                if p.is_file():
                    mt = p.stat().st_mtime
                    if mt > latest:
                        latest = mt
            except OSError:
                pass
        return latest

    def idle_timed_out(self, idle_timeout_s: float, now: float | None = None) -> bool:
        if idle_timeout_s <= 0:
            return False
        return (now or time.time()) - self.last_activity_ts() > idle_timeout_s

    def kill(self) -> None:
        kill_tree(self.pid)
        if self.proc is not None:
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                pass


class Launcher(Protocol):
    def start(self, job: WorkerJob) -> WorkerHandle: ...


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def kill_tree(pid: int) -> None:
    if not pid_alive(pid):
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:
        import signal

        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            pass


def detect_windows_git_bash() -> Path | None:
    """V11: Locate Git for Windows POSIX `bash.exe` so OpenHarness runs real bash instead of PowerShell 5.1
    (eliminating the 15.6% shell failure / `&&` syntax error rate observed across Stage A runs)."""
    if sys.platform != "win32":
        return None
    if (os.environ.get("RSI_SHELL") or "").strip().lower() == "powershell":
        return None
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "usr" / "bin" / "bash.exe",
        Path(r"C:\Program Files\Git\bin\bash.exe"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _popen(argv: list[str], job: WorkerJob, extra_env: dict[str, str], cwd: Path) -> WorkerHandle:
    job.run_dir.mkdir(parents=True, exist_ok=True)
    out = (job.run_dir / "stream.jsonl").open("w", encoding="utf-8")
    err = (job.run_dir / "stderr.log").open("w", encoding="utf-8")
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    env_root = Path(sys.executable).parent
    prepend_paths = [
        str(env_root),
        str(env_root / "Scripts"),
        str(env_root / "Library" / "bin"),
    ]
    merged_env = {**os.environ, **extra_env}
    git_bash = detect_windows_git_bash()
    if git_bash is not None:
        git_root = git_bash.parent.parent
        for gp in (git_root / "bin", git_root / "usr" / "bin"):
            if gp.is_dir():
                prepend_paths.append(str(gp))
        # Preserve job.ws cwd (`CHERE_INVOKING=1`), inherit conda PATH (`MSYS2_PATH_TYPE=inherit`),
        # and prevent `/api/...` CLI args from being mangled into `C:/Program Files/Git/api/...`.
        merged_env.setdefault("CHERE_INVOKING", "1")
        merged_env.setdefault("MSYS2_PATH_TYPE", "inherit")
        merged_env.setdefault("MSYS_NO_PATHCONV", "1")
    merged_env["PATH"] = os.pathsep.join(prepend_paths + [merged_env.get("PATH", "")])
    try:
        proc = subprocess.Popen(
            argv,
            stdout=out,
            stderr=err,
            stdin=subprocess.DEVNULL,
            cwd=cwd,
            env=merged_env,
            **kwargs,
        )
    finally:
        out.close()
        err.close()
    return WorkerHandle(
        job.task_id,
        job.attempt,
        job.worker_name,
        proc.pid,
        time.time(),
        job.timeout_s,
        job.run_dir,
        proc=proc,
        kind="handler" if job.role == "handler" else "task",
    )


def role_prompt(role: str, agents_dir: Path = AGENTS_DIR) -> str:
    """Read agent Markdown body from rsi-mono2esls/agents/<role>.md (fallback to ~/.openharness/agents)."""
    candidate = agents_dir / f"{role}.md"
    if not candidate.is_file():
        candidate = USER_AGENTS_DIR / f"{role}.md"
    text = candidate.read_text(encoding="utf-8")
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            text = text[end + 4 :]
    return text.strip()


def build_rsi_mcp_server_entry(job: WorkerJob) -> dict[str, Any]:
    src_dir = str(PACKAGE_ROOT / "src")
    py_path = os.environ.get("PYTHONPATH", "")
    merged_py_path = f"{src_dir}{os.pathsep}{py_path}" if py_path else src_dir
    return {
        "command": sys.executable,
        "args": ["-m", "rsi_mono2esls.mcp_server.server"],
        "cwd": str(PACKAGE_ROOT),
        "env": {
            "PYTHONPATH": merged_py_path,
            **job.env(),
        },
    }


def extract_stream_telemetry(run_dir: Path) -> dict[str, Any]:
    """Extract session_id (when emitted by CLI), last input token usage, and last summary text from stream.jsonl."""
    path = Path(run_dir) / "stream.jsonl"
    session_id: str | None = None
    last_input_tokens = 0
    last_summary = ""
    if not path.is_file():
        return {"session_id": None, "last_input_tokens": 0, "last_summary": ""}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                sid = ev.get("session_id")
                if isinstance(sid, str) and sid.strip():
                    session_id = sid.strip()
                if ev.get("type") == "assistant_complete":
                    usage = ev.get("usage") or {}
                    inp = int(usage.get("input_tokens") or 0)
                    if inp > 0:
                        last_input_tokens = inp
                    txt = str(ev.get("text") or "").strip()
                    if txt:
                        last_summary = txt
    except OSError:
        pass
    return {
        "session_id": session_id,
        "last_input_tokens": last_input_tokens,
        "last_summary": last_summary[:800],
    }


def _scope_writable_patterns(ws: str, scope: tuple[str, ...]) -> list[str]:
    """Emit both native and forward-slash writable_paths variants for reliable Windows matching."""
    ws_fwd = ws.replace("\\", "/")
    patterns: list[str] = []
    seen: set[str] = set()
    for raw_pat in scope:
        norm = raw_pat.replace("**", "*").replace("\\", "/")
        for base in (ws, ws_fwd):
            sep = "/" if base == ws_fwd else os.sep
            root = base.rstrip("/\\")
            joined = f"{root}{sep}{norm.replace('/', sep)}"
            if joined not in seen:
                seen.add(joined)
                patterns.append(joined)
    return patterns


def worker_settings(job: WorkerJob, other_servers: list[str]) -> dict[str, Any]:
    ws = str(job.ws)
    home = str(Path.home())
    tmp = tempfile.gettempdir()
    path_rules = [
        {"pattern": f"{PACKAGE_ROOT}/src/*", "allow": False, "access": "write"},
        {"pattern": f"{PACKAGE_ROOT}/config/*", "allow": False, "access": "write"},
        {"pattern": f"{PACKAGE_ROOT}/seeds/*", "allow": False, "access": "write"},
        {"pattern": f"{PACKAGE_ROOT}/templates/*", "allow": False, "access": "write"},
        {"pattern": f"{PACKAGE_ROOT}/agents/*", "allow": False, "access": "write"},
        {"pattern": f"{PACKAGE_ROOT}/tests/*", "allow": False, "access": "write"},
        {"pattern": f"{home}/.openharness/*", "allow": False, "access": "write"},
    ]
    seen_deny: set[str] = set()
    for d in job.deny_read:
        for pat in (f"{d}/*", d, f"{d.replace(os.sep, '/')}/*", d.replace(os.sep, "/")):
            if pat not in seen_deny:
                seen_deny.add(pat)
                path_rules.append({"pattern": pat, "allow": False})
    denied_commands: list[str] = [
        "*Get-ChildItem*-Recurse*rsi-mono2esls*",
        "*Get-ChildItem*-Recurse*runs*",
        "*dir /s*rsi-mono2esls*",
        "*dir /s*runs*",
        # Never allow workers to bulk-kill python/oh processes (kills the parent coordinator!).
        "*Get-Process*python*|*Stop-Process*",
        "*Get-Process*python*|*kill*",
        "*Get-Process*python*|*spps*",
        "*Get-Process*oh*|*Stop-Process*",
        "*Stop-Process*-Name*python*",
        "*Stop-Process*-Name*oh*",
        "*Stop-Process*python.exe*",
        "*spps*-Name*python*",
        "*taskkill*/im*python*",
        "*taskkill*/im*oh*",
        "*wmic*python*delete*",
        "*wmic*python*terminate*",
        "*pkill*python*",
        "*killall*python*",
    ]
    if not job.read_coord:
        path_rules.insert(0, {"pattern": f"{ws}/coord/*", "allow": False})
        denied_commands.extend(["*/coord/*", "*\\coord\\*"])
    for cmd_pat in job.deny_commands:
        if cmd_pat not in denied_commands:
            denied_commands.append(cmd_pat)
    writable = _scope_writable_patterns(ws, (*job.scope, *job.always_allowed)) + [
        f"{tmp}/*",
        f"{home}/AppData/Local/*",
        f"{home}/AppData/Roaming/*",
        f"{home}/.cdk/*",
        f"{home}/.npm/*",
    ]
    return {
        "system_prompt": job.system_prompt,
        "mcp_servers": {name: None for name in other_servers},
        "permission": {
            "mode": "full_auto",
            "path_rules": path_rules,
            "denied_commands": denied_commands,
            "writable_paths": writable,
        },
    }


class OhLauncher:
    """Start real `oh -p` workers connected to `rsi-server`."""

    def __init__(self, oh_exe: Path = OH_EXE, cwd: Path = PACKAGE_ROOT, settings_file: Path = SETTINGS_FILE):
        self.oh_exe = oh_exe
        self.cwd = cwd
        self.settings_file = settings_file

    def start(self, job: WorkerJob) -> WorkerHandle:
        job.run_dir.mkdir(parents=True, exist_ok=True)
        others: list[str] = []
        if self.settings_file.is_file():
            try:
                settings = json.loads(self.settings_file.read_text(encoding="utf-8"))
                others = [name for name in (settings.get("mcp_servers") or {}) if name != MCP_SERVER_NAME]
            except (OSError, json.JSONDecodeError):
                others = []

        server = build_rsi_mcp_server_entry(job)
        (job.run_dir / "prompt.md").write_text(job.prompt, encoding="utf-8")
        (job.run_dir / "settings.json").write_text(
            json.dumps(worker_settings(job, others), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (job.run_dir / "mcp.json").write_text(
            json.dumps({"mcpServers": {MCP_SERVER_NAME: server}}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        prompt = job.prompt
        if len(prompt) > INLINE_PROMPT_LIMIT:
            prompt = (
                f"完整任务说明较长，请先调用 mcp__{MCP_SERVER_NAME}__get_task_context 取回完整说明并按要求完成。"
                f"任务编号 {job.task_id}，第 {job.attempt} 次尝试。"
            )
        # V5-OPT-3: Start workers with cwd=job.ws (not outer PACKAGE_ROOT) so relative grep/glob/scans never traverse runs/
        worker_cwd = job.ws if self.cwd == PACKAGE_ROOT else self.cwd
        argv = [
            str(self.oh_exe),
            "-p",
            prompt,
            "--settings",
            str(job.run_dir / "settings.json"),
            "--mcp-config",
            str(job.run_dir / "mcp.json"),
            "--permission-mode",
            "full_auto",
            "--max-turns",
            str(job.max_turns),
            "--output-format",
            "stream-json",
            "--cwd",
            str(worker_cwd),
        ]
        if job.resume_session_id:
            argv.extend(["--resume", job.resume_session_id])
        return _popen(argv, job, {"PYTHONUTF8": "1"}, worker_cwd)


class CommandLauncher:
    """Start an arbitrary command per job (used by offline unit/integration fake_worker tests)."""

    def __init__(self, argv: list[str], cwd: Path | None = None):
        self.argv = argv
        self.cwd = cwd

    def start(self, job: WorkerJob) -> WorkerHandle:
        job.run_dir.mkdir(parents=True, exist_ok=True)
        (job.run_dir / "prompt.md").write_text(job.prompt, encoding="utf-8")
        env = job.env()
        if job.resume_session_id:
            env["RSI_RESUME_SESSION_ID"] = job.resume_session_id
        if job.resume_domain:
            env["RSI_RESUME_DOMAIN"] = job.resume_domain
        return _popen([*self.argv, str(job.run_dir)], job, env, self.cwd or job.ws)
