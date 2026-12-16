"""Harness version stamp for rsi-mono2esls (includes Seed Library & Defaults sha256)."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from rsi_mono2esls.config_loader import AGENTS_DIR, DEFAULTS_PATH, PACKAGE_ROOT, PRICES_PATH, SEEDS_DIR, WORKSPACE_ROOT
from rsi_mono2esls.coord.toolchain import installed_versions

OPENHARNESS_REPO = WORKSPACE_ROOT / "OpenHarness"


def _git(repo: Path, *args: str, strip: bool = True) -> str | None:
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() if strip else proc.stdout


def _repo_state(repo: Path, paths: tuple[str, ...] = ()) -> dict[str, Any]:
    status = _git(repo, "status", "--porcelain", "--", *paths, strip=False)
    dirty: list[str] = []
    for line in (status or "").splitlines():
        path = line[3:].strip().strip('"').replace("\\", "/")
        if path and "__pycache__" not in path:
            dirty.append(path)
    return {
        "commit": _git(repo, "rev-parse", "HEAD"),
        "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": sorted(dirty),
    }


def _sha256(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _tree_sha256(root: Path) -> str | None:
    if not root.is_dir():
        return None
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _frontmatter(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    try:
        data = yaml.safe_load(text[3:end])
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def _config_dir() -> Path:
    return Path(os.environ.get("OPENHARNESS_CONFIG_DIR") or Path.home() / ".openharness")


def _model_settings(config_dir: Path) -> dict[str, Any]:
    path = config_dir / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"model": None, "active_profile": None}
    profile_name = settings.get("active_profile")
    profile = (settings.get("profiles") or {}).get(profile_name) or {}
    return {
        "model": settings.get("model"),
        "active_profile": profile_name,
        "provider": profile.get("provider") or settings.get("provider"),
        "base_url": profile.get("base_url") or settings.get("base_url"),
    }


def _agents(agents_dir: Path, default_model: str | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not agents_dir.is_dir():
        return out
    for path in sorted(agents_dir.glob("*.md")):
        meta = _frontmatter(path)
        declared = meta.get("model")
        out[str(meta.get("name") or path.stem)] = {
            "file": path.name,
            "sha256": _sha256(path),
            "model": declared,
            "effective_model": default_model if declared in (None, "", "inherit") else declared,
        }
    return out


def stamp() -> dict[str, Any]:
    config_dir = _config_dir()
    models = _model_settings(config_dir)
    return {
        "type": "harness",
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "rsi_mono2esls": _repo_state(WORKSPACE_ROOT, ("rsi-mono2esls",)),
        "openharness": _repo_state(OPENHARNESS_REPO),
        "tools": {
            name: {"version": info["version"], "installed": info["path"] is not None}
            for name, info in installed_versions().items()
        },
        "models": models,
        "agents": _agents(AGENTS_DIR, models.get("model")),
        "knowledge": {
            "seeds_sha256": _tree_sha256(SEEDS_DIR),
            "defaults_sha256": _sha256(DEFAULTS_PATH),
            "prices_sha256": _sha256(PRICES_PATH),
            "package_root": str(PACKAGE_ROOT),
        },
        "python": {"coord": sys.executable, "version": sys.version.split()[0]},
    }
