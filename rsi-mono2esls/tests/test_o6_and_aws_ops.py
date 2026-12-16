from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from rsi_mono2esls.aws_ops.cdk_runner import check_cfn_template_compliance
from rsi_mono2esls.aws_ops.cleanup_guard import verify_zero_residual_resources
from rsi_mono2esls.config_loader import SEEDS_DIR
from rsi_mono2esls.engine.o6_ledger import O6Ledger
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import BaselineSpec, O6CaseNote


def test_o6_cross_app_promotion_and_human_approval_gate(tmp_path: Path) -> None:
    tmp_seeds = tmp_path / "seeds"
    shutil.copytree(SEEDS_DIR, tmp_seeds)
    reg = SeedRegistry.load(tmp_seeds)
    ledger = O6Ledger(tmp_path / "ledger", min_apps_for_promotion=2)

    # Single application note MUST NOT trigger a Seed update proposal (anti-overfitting Q4.9)
    ledger.record_case_note(
        O6CaseNote(
            note_id="CN-1",
            app_id="bookstore",
            source_stage="D_arch_comparison",
            baseline_variant="v0-tuned",
            compared_variant="v1-tuned",
            related_seed_ids=["SEED-TUNE-08"],
            direction="refines_threshold",
            slo_delta_summary="both pass",
            unit_cost_delta_pct=-22.5,
            q36_root_cause="RDS Proxy fixed cost F_n dominated below 15 rps",
            proposed_note="低负载 (<15 rps) 下关闭 RDS Proxy 降低 F_n 22.5%",
        )
    )
    assert ledger.detect_promotion_candidates() == []

    # Second distinct application with same-direction evidence drafts pending proposal
    ledger.record_case_note(
        O6CaseNote(
            note_id="CN-2",
            app_id="acmeair",
            source_stage="D_arch_comparison",
            baseline_variant="v0-tuned",
            compared_variant="v1-tuned",
            related_seed_ids=["SEED-TUNE-08"],
            direction="refines_threshold",
            slo_delta_summary="both pass",
            unit_cost_delta_pct=-19.0,
            q36_root_cause="RDS Proxy fixed cost F_n dominated at L1/L2",
            proposed_note="低并发下关闭 RDS Proxy 显著前移拐点 u*",
        )
    )
    proposals = ledger.detect_promotion_candidates()
    assert len(proposals) == 1
    prop = proposals[0]
    assert prop.status == "pending_human_approval"
    assert prop.supporting_apps == ["acmeair", "bookstore"]

    # Seed file untouched BEFORE human approval
    assert reg.get("SEED-TUNE-08").calibration_notes == ""

    # Human approves -> written into seeds/seed-d-tuning.md without touching citations
    res = ledger.review_proposal(prop.proposal_id, approve=True, registry=reg, comment="verified on both apps")
    assert res["ok"] and res["status"] == "approved"
    assert "bookstore" in reg.get("SEED-TUNE-08").calibration_notes


def test_cdk_cfn_static_compliance_and_cleanup_guard() -> None:
    baseline = BaselineSpec(
        primary_az="us-east-1a",
        instance_type="m7g.large",
        db_instance_class="db.r6g.large",
        asg_target_utilization_pct=70.0,
    )

    bad_template: dict[str, Any] = {
        "Resources": {
            "BadMonolith": {"Type": "AWS::EC2::Instance", "Properties": {"InstanceType": "t3.large", "AvailabilityZone": "us-east-1b"}},
            "BadScaling": {
                "Type": "AWS::AutoScaling::ScalingPolicy",
                "Properties": {"TargetTrackingConfiguration": {"TargetValue": 50.0}},
            },
            "BadDb": {"Type": "AWS::RDS::DBInstance", "Properties": {"DBInstanceClass": "db.r6g.xlarge", "MultiAZ": True}},
            "Nat1": {"Type": "AWS::EC2::NatGateway", "Properties": {}},
            "Nat2": {"Type": "AWS::EC2::NatGateway", "Properties": {}},
        }
    }
    bad_verdict = check_cfn_template_compliance(bad_template, baseline)
    assert not bad_verdict["passed"]
    joined = "\n".join(bad_verdict["violations"])
    assert "t3.large" in joined
    assert "us-east-1b" in joined
    assert "50.0%" in joined
    assert "db.r6g.xlarge" in joined
    assert "MultiAZ=True" in joined
    assert "2 个 NAT Gateway" in joined

    good_template: dict[str, Any] = {
        "Resources": {
            "RetainedLt": {"Type": "AWS::EC2::LaunchTemplate", "Properties": {"LaunchTemplateData": {"InstanceType": "m7g.large"}}},
            "Scaling": {
                "Type": "AWS::AutoScaling::ScalingPolicy",
                "Properties": {"TargetTrackingConfiguration": {"TargetValue": 70.0}},
            },
            "SameDb": {"Type": "AWS::RDS::DBInstance", "Properties": {"DBInstanceClass": "db.r6g.large", "MultiAZ": False}},
        }
    }
    assert check_cfn_template_compliance(good_template, baseline)["passed"]

    # Mock boto_session to test cleanup_guard live residual detection
    class _FakeTagging:
        def get_resources(self, **_kw: Any) -> dict[str, Any]:
            return {
                "ResourceTagMappingList": [
                    {"ResourceARN": "arn:aws:ec2:us-east-1:123:instance/i-terminated"},
                    {"ResourceARN": "arn:aws:rds:us-east-1:123:db:leaked-rds"},
                ]
            }

    class _FakeEc2:
        def describe_instances(self, InstanceIds: list[str]) -> dict[str, Any]:
            return {"Reservations": [{"Instances": [{"InstanceId": InstanceIds[0], "State": {"Name": "terminated"}}]}]}

    class _FakeSession:
        def client(self, name: str) -> Any:
            return _FakeTagging() if name == "resourcegroupstaggingapi" else _FakeEc2()

    audit = verify_zero_residual_resources("run-01", dry_run=False, boto_session=_FakeSession())
    assert audit["clean"] is False
    assert audit["residual_resources"] == ["arn:aws:rds:us-east-1:123:db:leaked-rds"]
