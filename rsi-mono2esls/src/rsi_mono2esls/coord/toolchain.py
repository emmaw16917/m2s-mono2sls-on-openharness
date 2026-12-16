"""Pinned third-party coordination tools: br (beads_rust) and mcp_agent_mail_rust."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ROOT = Path(r"D:\m2s-tools")


@dataclass(frozen=True)
class PinnedTool:
    name: str
    version: str
    url: str
    sha256: str
    executables: tuple[str, ...]


PINNED: dict[str, PinnedTool] = {
    "br": PinnedTool(
        name="br",
        version="0.7.6",
        url="https://github.com/Dicklesworthstone/beads_rust/releases/download/v0.7.6/br-0.7.6-windows_amd64.zip",
        sha256="ae1a33be770d535ee509cff5e8e735ab43fa315f70f391eb25c1ed0bd7fc2484",
        executables=("br.exe",),
    ),
    "agent_mail": PinnedTool(
        name="agent_mail",
        version="0.3.39",
        url=(
            "https://github.com/Dicklesworthstone/mcp_agent_mail_rust/releases/download/v0.3.39/"
            "mcp-agent-mail-x86_64-pc-windows-msvc.zip"
        ),
        sha256="8486db661b7e098eaddc61de812468bf819dd01b1825018e4c420f61e7a8b414",
        executables=("mcp-agent-mail.exe", "am.exe"),
    ),
}


class ToolchainError(RuntimeError):
    pass


def tools_root() -> Path:
    return Path(os.environ.get("RSI_TOOLS_ROOT") or os.environ.get("M2S_TOOLS_ROOT") or DEFAULT_ROOT)


def install_dir(tool: PinnedTool, root: Path | None = None) -> Path:
    return (root or tools_root()) / f"{tool.name}-{tool.version}"


def exe_path(name: str, executable: str | None = None, root: Path | None = None) -> Path:
    tool = PINNED[name]
    exe = executable or tool.executables[0]
    path = install_dir(tool, root) / exe
    if not path.is_file():
        raise ToolchainError(f"{name} {tool.version} is not installed at {path}")
    return path


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def installed_versions(root: Path | None = None) -> dict[str, dict[str, str | None]]:
    out: dict[str, dict[str, str | None]] = {}
    for name, tool in PINNED.items():
        target = install_dir(tool, root)
        exists = all((target / exe).is_file() for exe in tool.executables)
        out[name] = {
            "version": tool.version,
            "sha256": tool.sha256,
            "path": str(target) if exists else None,
        }
    return out
