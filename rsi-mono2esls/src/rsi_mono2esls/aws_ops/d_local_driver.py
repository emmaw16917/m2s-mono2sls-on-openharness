"""D-OPT-1: Deterministic D-local Single-Round Deploy + Env Readback + C3 + 1-Window Diagnostic Driver.

Separates `rsi-tuner` (focused 1-hypothesis code/config edit) from deterministic execution of:
  1. bundle & cdk synth -> static compliance check
  2. cdk deploy -> live Lambda Environment.Variables readback guard (D-OPT-2)
  3. C3 functional equivalence gate
  4. single diagnostic load-point measurement -> eval/variants/<variant>-round-<r>.json
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from rsi_mono2esls.aws_ops.cdk_runner import check_cdk_out_directory
from rsi_mono2esls.aws_ops.deploy_guard import (
    extract_expected_env_from_cdk_out,
    extract_expected_env_from_manifest,
    verify_live_lambda_env_readback,
)
from rsi_mono2esls.schemas import BaselineSpec, DiagnosticEvalReport


@dataclass
class DLocalRoundExecutionResult:
    ok: bool
    stage_failed: str | None = None
    summary: str = ""
    report_path: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "stage_failed": self.stage_failed,
            "summary": self.summary,
            "report_path": self.report_path,
            "details": self.details,
        }


def run_deterministic_d_local_round(
    ws: Path,
    variant: str,
    round_num: int,
    *,
    region: str = "us-east-1",
    stack_name: str | None = None,
    allow_h5_db_replacement: bool = False,
    deploy_cmd: list[str] | None = None,
    c3_runner: Callable[[Path, str], dict[str, Any]] | None = None,
    diag_runner: Callable[[Path, str, int], dict[str, Any]] | None = None,
    live_env_override: dict[str, dict[str, str]] | None = None,
    dry_run: bool = False,
) -> DLocalRoundExecutionResult:
    """Execute one bounded, deterministic D-local verification cycle (D-OPT-1 + D-OPT-2).

    Enforces strictly ONE deploy + ONE Env readback + ONE C3 gate + ONE diagnostic load window per round.
    """
    repo = ws / "output" / "repo"
    infra_dir = repo / "infra"
    cdk_out = infra_dir / "cdk.out"
    manifest_path = infra_dir / "deployment_manifest.json"

    # Step 1: Bundle & Synth (skipped in dry_run when cdk_out already exists)
    if not dry_run:
        bundle_script = repo / "tools" / "bundle.py"
        if bundle_script.is_file():
            r = subprocess.run(["python", str(bundle_script), "--zip"], cwd=repo, capture_output=True, text=True)
            if r.returncode != 0:
                return DLocalRoundExecutionResult(
                    ok=False, stage_failed="bundle", summary=f"bundle.py failed: {(r.stderr or r.stdout)[-400:]}"
                )
        if infra_dir.is_dir():
            r = subprocess.run(["npx", "cdk", "synth", "--quiet"], cwd=infra_dir, capture_output=True, text=True)
            if r.returncode != 0:
                return DLocalRoundExecutionResult(
                    ok=False, stage_failed="cdk_synth", summary=f"cdk synth failed: {(r.stderr or r.stdout)[-400:]}"
                )

    # Step 2: CDK static compliance (namespaced per variant & round — A-OPT-4 / DQ4)
    base_spec_path = ws / "storage" / "baseline_spec.json"
    if cdk_out.is_dir() and base_spec_path.is_file():
        baseline = BaselineSpec.model_validate_json(base_spec_path.read_text(encoding="utf-8"))
        comp = check_cdk_out_directory(cdk_out, baseline, allow_h5_db_replacement=allow_h5_db_replacement)
        comp_path = ws / "storage" / "variants" / variant / f"cdk_compliance_r{round_num}.json"
        comp_path.parent.mkdir(parents=True, exist_ok=True)
        comp_path.write_text(json.dumps(comp, ensure_ascii=False, indent=2), encoding="utf-8")
        if not comp.get("passed", False):
            return DLocalRoundExecutionResult(
                ok=False,
                stage_failed="cdk_compliance",
                summary=f"CDK static compliance failed: {comp.get('violations')}",
                details=comp,
            )

    # Step 3: Deploy
    if not dry_run and infra_dir.is_dir():
        cmd = deploy_cmd or [
            "npx",
            "cdk",
            "deploy",
            stack_name or f"rsi-{ws.name}-{variant}",
            "--require-approval",
            "never",
            "--tags",
            f"rsi:run={ws.name}",
        ]
        r = subprocess.run(cmd, cwd=infra_dir, capture_output=True, text=True)
        if r.returncode != 0:
            return DLocalRoundExecutionResult(
                ok=False, stage_failed="cdk_deploy", summary=f"cdk deploy failed: {(r.stderr or r.stdout)[-400:]}"
            )

    # Step 4: D-OPT-2 Live Environment.Variables Readback Guard
    expected_env = extract_expected_env_from_cdk_out(cdk_out)
    manifest_env = extract_expected_env_from_manifest(manifest_path)
    for fn, keys in manifest_env.items():
        expected_env.setdefault(fn, set()).update(keys)

    if expected_env and (not dry_run or live_env_override is not None):
        env_verdict = verify_live_lambda_env_readback(
            expected_env, region=region, live_configs=live_env_override
        )
        if not env_verdict.passed:
            return DLocalRoundExecutionResult(
                ok=False,
                stage_failed="env_readback_guard",
                summary=(
                    f"[D-OPT-2] Live Lambda Environment.Variables regression detected: "
                    f"missing={env_verdict.missing_keys}, empty={env_verdict.empty_values}, errors={env_verdict.errors}"
                ),
                details=env_verdict.to_dict(),
            )

    # Step 5: C3 Functional Gate
    c3_passed = True
    c3_res: dict[str, Any] = {"passed": True}
    if c3_runner is not None:
        c3_res = c3_runner(ws, variant)
        c3_passed = bool(c3_res.get("passed", False))
        c3_ns = ws / "storage" / "variants" / variant / f"c3_functional_gate_r{round_num}.json"
        c3_ns.parent.mkdir(parents=True, exist_ok=True)
        c3_ns.write_text(json.dumps(c3_res, ensure_ascii=False, indent=2), encoding="utf-8")

    # Step 6: Single Diagnostic Load Point Measurement -> eval/variants/<variant>-round-<r>.json
    report_path = ws / "eval" / "variants" / f"{variant}-round-{round_num}.json"
    if diag_runner is not None:
        diag_payload = diag_runner(ws, variant, round_num)
        diag_payload["c3_passed"] = c3_passed
        diag_payload.setdefault("variant_id", variant)
        diag_payload.setdefault("stage_tag", f"round-{round_num}")
        validated = DiagnosticEvalReport.model_validate(diag_payload)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(validated.model_dump_json(indent=2), encoding="utf-8")
        return DLocalRoundExecutionResult(
            ok=True,
            summary=f"{variant} round {round_num} deterministic verification complete (c3={c3_passed})",
            report_path=str(report_path),
            details={"c3": c3_res},
        )

    if not report_path.is_file():
        return DLocalRoundExecutionResult(
            ok=False,
            stage_failed="diagnostic_eval",
            summary=f"missing {report_path} and no diag_runner supplied",
        )

    return DLocalRoundExecutionResult(
        ok=True,
        summary=f"{variant} round {round_num} verified",
        report_path=str(report_path),
        details={"c3": c3_res},
    )
