"""Workspace snapshots in a shadow git repository (isolated from output/repo/.git)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

EXCLUDES = (
    "/coord/",
    "node_modules/",
    "__pycache__/",
    "cdk.out/",
    ".cdk.out/",
    ".aws-sam/",
    "output/repo/.git/",
)


class SnapshotError(RuntimeError):
    pass


class Shadow:
    def __init__(self, workspace: Path):
        self.ws = Path(workspace).resolve()
        self.git_dir = self.ws / "coord" / "shadow.git"

    def _git(self, *args: str, check: bool = True) -> str:
        proc = subprocess.run(
            ["git", f"--git-dir={self.git_dir}", f"--work-tree={self.ws}", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if check and proc.returncode != 0:
            raise SnapshotError(f"git {' '.join(args)}: {proc.stderr.strip()}")
        return proc.stdout

    def init(self) -> None:
        if (self.git_dir / "HEAD").is_file():
            return
        self.git_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", str(self.git_dir)], check=True, capture_output=True)
        for key, value in (
            ("core.bare", "false"),
            ("core.autocrlf", "false"),
            ("core.longpaths", "true"),
            ("core.quotepath", "false"),
            ("user.name", "rsi-dispatcher"),
            ("user.email", "dispatcher@rsi.local"),
        ):
            self._git("config", key, value)
        (self.git_dir / "info").mkdir(exist_ok=True)
        (self.git_dir / "info" / "exclude").write_text("\n".join(EXCLUDES) + "\n", encoding="utf-8")

    def snapshot(self, label: str) -> str:
        self.init()
        self._git("add", "-A", ".")
        self._git("commit", "-q", "--allow-empty", "--no-verify", "-m", label)
        return self._git("rev-parse", "HEAD").strip()

    def changes(self, since: str) -> list[tuple[str, str]]:
        current = self.snapshot(f"after {since[:12]}")
        out = self._git("diff", "--name-status", "--no-renames", "-z", since, current)
        parts = [p for p in out.split("\0") if p]
        return [(parts[i], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]

    def restore(self, since: str, changes: list[tuple[str, str]]) -> None:
        for status, rel in changes:
            target = self.ws / rel
            if status.startswith("A"):
                if target.is_file():
                    target.unlink()
            else:
                self._git("checkout", since, "--", rel)

    def restore_all(self, since: str, prefixes: tuple[str, ...] = ()) -> int:
        """Roll back workspace edits made since snapshot ``since`` (optionally restricted to path prefixes)."""
        diff = self.changes(since)
        if prefixes:
            diff = [(st, rel) for st, rel in diff if rel.replace("\\", "/").startswith(prefixes)]
        if diff:
            self.restore(since, diff)
        return len(diff)
