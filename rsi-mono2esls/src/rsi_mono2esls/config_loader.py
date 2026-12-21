"""Centralized paths and configuration loaders for rsi-mono2esls."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

PACKAGE_ROOT = Path(__file__).resolve().parents[2]
WORKSPACE_ROOT = PACKAGE_ROOT.parent
SEEDS_DIR = PACKAGE_ROOT / "seeds"
CONFIG_DIR = PACKAGE_ROOT / "config"
TEMPLATES_DIR = PACKAGE_ROOT / "templates"
AGENTS_DIR = PACKAGE_ROOT / "agents"
DEFAULTS_PATH = CONFIG_DIR / "defaults.yaml"
PRICES_PATH = CONFIG_DIR / "prices_us_east_1.json"


def load_defaults(path: Path | None = None) -> dict[str, Any]:
    target = path or DEFAULTS_PATH
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid defaults configuration in {target}")
    return data


def load_prices(path: Path | None = None) -> dict[str, Any]:
    target = path or PRICES_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid price table in {target}")
    return data
