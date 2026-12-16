"""AWS CDK wrapper & CloudFormation synthesized template static compliance gate (H1, Q1.1, Q1.6, Q1.7)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from rsi_mono2esls.config_loader import load_defaults
from rsi_mono2esls.schemas import BaselineSpec


def check_cfn_template_compliance(
    template_dict: dict[str, Any],
    baseline: BaselineSpec,
    allow_h5_db_replacement: bool = False,
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically check a synthesized CloudFormation/CDK template against H1, Q1.1, Q1.6, Q1.7."""
    cfg = defaults or load_defaults()
    forbidden_families = tuple(cfg["sizing"]["forbidden_families"])
    expected_target_util = float(cfg["autoscaling"]["target_utilization_pct"])

    resources = template_dict.get("Resources") or {}
    violations: list[str] = []

    nat_count = 0
    for logical_id, res in resources.items():
        if not isinstance(res, dict):
            continue
        rtype = str(res.get("Type") or "")
        props = res.get("Properties") or {}

        # Q1.1: Ban t-family burstable EC2 instances
        if rtype in ("AWS::EC2::Instance", "AWS::EC2::LaunchTemplate"):
            itype = props.get("InstanceType") or (props.get("LaunchTemplateData") or {}).get("InstanceType")
            if isinstance(itype, str) and itype.split(".")[0] in forbidden_families:
                violations.append(f"[Q1.1] {logical_id} 使用了禁用的突发实例族 {itype}")

            az = props.get("AvailabilityZone")
            if isinstance(az, str) and az != baseline.primary_az:
                violations.append(f"[H1] {logical_id} 放置在 {az}，未对齐主 AZ {baseline.primary_az}")

        # H1: At most 1 NAT Gateway (no redundant Multi-AZ NAT fixed cost)
        if rtype == "AWS::EC2::NatGateway":
            nat_count += 1

        # Q1.5 / Q1.6: Target Tracking target value == 70%
        if rtype == "AWS::AutoScaling::ScalingPolicy":
            tt = props.get("TargetTrackingConfiguration") or {}
            tv = tt.get("TargetValue")
            if isinstance(tv, (int, float)) and abs(float(tv) - expected_target_util) > 1e-3:
                violations.append(
                    f"[Q1.5/Q1.6] {logical_id} ASG TargetValue={tv}% != {expected_target_util}%"
                )

        if rtype == "AWS::ApplicationAutoScaling::ScalingPolicy":
            tt = props.get("TargetTrackingScalingPolicyConfiguration") or {}
            tv = tt.get("TargetValue")
            predef = ((tt.get("PredefinedMetricSpecification") or {}).get("PredefinedMetricType")) or ""
            if "CPUUtilization" in predef and isinstance(tv, (int, float)) and abs(float(tv) - expected_target_util) > 1e-3:
                violations.append(
                    f"[Q1.6] {logical_id} ECS TargetValue={tv}% != {expected_target_util}%"
                )

        # Q1.7: Same-tier managed DB instance class (unless H5 D-arch data-layer replacement is active)
        if rtype == "AWS::RDS::DBInstance" and not allow_h5_db_replacement:
            db_cls = props.get("DBInstanceClass")
            if isinstance(db_cls, str) and db_cls != baseline.db_instance_class:
                violations.append(
                    f"[Q1.7] {logical_id} DBInstanceClass={db_cls} 与单体基线 {baseline.db_instance_class} 不同档"
                )
            if props.get("MultiAZ") is True:
                violations.append(f"[H1/H7] {logical_id} 开启了 MultiAZ=True（本流水线按单主 AZ 口径禁用多 AZ 冗余）")

    if nat_count > 1:
        violations.append(f"[H1] 模板创建了 {nat_count} 个 NAT Gateway（主 AZ 集中口径下最多允许 1 个）")

    return {"passed": not violations, "violations": violations, "resource_count": len(resources)}


def check_cdk_out_directory(
    cdk_out_dir: Path,
    baseline: BaselineSpec,
    allow_h5_db_replacement: bool = False,
) -> dict[str, Any]:
    templates = sorted(cdk_out_dir.glob("*.template.json"))
    if not templates:
        return {"passed": False, "violations": [f"未在 {cdk_out_dir} 下找到 *.template.json 合成产物"]}
    all_violations: list[str] = []
    total_res = 0
    for tpl_path in templates:
        data = json.loads(tpl_path.read_text(encoding="utf-8"))
        verdict = check_cfn_template_compliance(data, baseline, allow_h5_db_replacement)
        total_res += int(verdict["resource_count"])
        all_violations.extend([f"{tpl_path.name}: {v}" for v in verdict["violations"]])
    return {"passed": not all_violations, "violations": all_violations, "templates": len(templates), "resources": total_res}


class CdkRunner:
    """Subprocess wrapper around `npx cdk synth / deploy / destroy`."""

    def __init__(self, infra_dir: Path, region: str = "us-east-1"):
        self.infra_dir = Path(infra_dir)
        self.region = region
        self.npx = shutil.which("npx") or "npx"

    def _run(self, *args: str, timeout_s: int = 1800) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.npx, "cdk", *args],
            cwd=self.infra_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )

    def synth(self, stack_name: str | None = None) -> dict[str, Any]:
        args = ["synth", "--quiet"]
        if stack_name:
            args.append(stack_name)
        proc = self._run(*args, timeout_s=300)
        return {"ok": proc.returncode == 0, "rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    def deploy(self, stack_name: str, run_tag: str) -> dict[str, Any]:
        proc = self._run(
            "deploy",
            stack_name,
            "--require-approval",
            "never",
            "--tags",
            f"rsi:run={run_tag}",
        )
        return {"ok": proc.returncode == 0, "rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    def destroy(self, stack_name: str) -> dict[str, Any]:
        proc = self._run("destroy", stack_name, "--force")
        return {"ok": proc.returncode == 0, "rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
