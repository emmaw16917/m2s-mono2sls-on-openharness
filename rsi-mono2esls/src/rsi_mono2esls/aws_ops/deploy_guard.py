"""D-OPT-2: Post-deploy Live Lambda Environment.Variables Readback Guard.

Prevents silent cross-unit edge breakage (e.g., missing QUEUE_URL_* / EVENT_BUS_NAME / TABLE_* keys)
that returns HTTP 200 and artificial p99 wins while dropping downstream async commands.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CRITICAL_ENV_PREFIXES: tuple[str, ...] = (
    "QUEUE_URL_",
    "EVENT_BUS",
    "TABLE_",
    "FUNCTION_",
    "SERVICE_URL_",
    "JWT_",
    "DB_",
)


@dataclass
class EnvReadbackVerdict:
    passed: bool
    checked_functions: int = 0
    missing_keys: dict[str, list[str]] = field(default_factory=dict)
    empty_values: dict[str, list[str]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checked_functions": self.checked_functions,
            "missing_keys": self.missing_keys,
            "empty_values": self.empty_values,
            "errors": self.errors,
        }


def extract_expected_env_from_cdk_out(cdk_out_dir: Path) -> dict[str, set[str]]:
    """Extract map of FunctionName (or logical id) -> expected critical env keys from synthesized templates."""
    expected: dict[str, set[str]] = {}
    if not cdk_out_dir.is_dir():
        return expected

    for tpl_path in sorted(cdk_out_dir.glob("*.template.json")):
        try:
            tpl = json.loads(tpl_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for lid, res in (tpl.get("Resources") or {}).items():
            if not isinstance(res, dict) or res.get("Type") != "AWS::Lambda::Function":
                continue
            props = res.get("Properties") or {}
            fname = str(props.get("FunctionName") or lid)
            env_vars = (props.get("Environment") or {}).get("Variables") or {}
            crit = {
                k for k in env_vars.keys() if any(str(k).startswith(pfx) for pfx in CRITICAL_ENV_PREFIXES)
            }
            if crit:
                expected[fname] = crit
    return expected


def extract_expected_env_from_manifest(manifest_path: Path) -> dict[str, set[str]]:
    """Extract map of function name -> declared env keys from C1 infra/deployment_manifest.json."""
    expected: dict[str, set[str]] = {}
    if not manifest_path.is_file():
        return expected
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return expected

    for fn in (data.get("functions") or []):
        if not isinstance(fn, dict):
            continue
        fname = str(fn.get("functionName") or fn.get("name") or "")
        if not fname:
            continue
        env_block = fn.get("env") or {}
        keys: set[str] = set()
        if isinstance(env_block, dict):
            for k, v in env_block.items():
                if isinstance(v, list):
                    for item in v:
                        if any(str(item).startswith(pfx) for pfx in CRITICAL_ENV_PREFIXES):
                            keys.add(str(item))
                elif any(str(k).startswith(pfx) for pfx in CRITICAL_ENV_PREFIXES):
                    keys.add(str(k))
        elif isinstance(env_block, list):
            for item in env_block:
                if any(str(item).startswith(pfx) for pfx in CRITICAL_ENV_PREFIXES):
                    keys.add(str(item))
        if keys:
            expected[fname] = keys
    return expected


def verify_live_lambda_env_readback(
    expected_by_fn: dict[str, set[str]],
    *,
    region: str = "us-east-1",
    live_configs: dict[str, dict[str, str]] | None = None,
    boto_session: Any | None = None,
) -> EnvReadbackVerdict:
    """Compare live AWS Lambda Environment.Variables against expected critical keys.

    If ``live_configs`` is provided (offline/unit-test mode), skips boto3 calls and validates directly.
    """
    missing: dict[str, list[str]] = {}
    empty: dict[str, list[str]] = {}
    errors: list[str] = []

    lam = None
    if live_configs is None:
        import boto3

        sess = boto_session or boto3.Session(region_name=region)
        lam = sess.client("lambda")

    checked = 0
    for fname, req_keys in sorted(expected_by_fn.items()):
        if not req_keys:
            continue
        checked += 1
        if live_configs is not None:
            actual_env = live_configs.get(fname)
            if actual_env is None:
                errors.append(f"Function {fname} not found in live_configs")
                continue
        else:
            try:
                cfg = lam.get_function_configuration(FunctionName=fname)
                actual_env = (cfg.get("Environment") or {}).get("Variables") or {}
            except Exception as exc:
                errors.append(f"get_function_configuration({fname}) failed: {exc}")
                continue

        miss = sorted(k for k in req_keys if k not in actual_env)
        emp = sorted(k for k in req_keys if k in actual_env and not str(actual_env.get(k) or "").strip())
        if miss:
            missing[fname] = miss
        if emp:
            empty[fname] = emp

    passed = (not missing) and (not empty) and (not errors)
    return EnvReadbackVerdict(
        passed=passed,
        checked_functions=checked,
        missing_keys=missing,
        empty_values=empty,
        errors=errors,
    )
