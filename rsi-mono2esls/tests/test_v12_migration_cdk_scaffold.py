"""Unit tests for V12 C2 anti-detour rules and generate-migration-cdk scaffold."""
from __future__ import annotations

import json
from pathlib import Path

from rsi_mono2esls.aws_ops.migration_cdk_template import (
    generate_migration_cdk_project,
    summarize_migration_topology,
)
from rsi_mono2esls.coord.prompts import STAGE_SUMMARIES
from rsi_mono2esls.schemas import (
    BaselineSpec,
    CostStructurePreview,
    EntryTopologyPlan,
    MigrationPlan,
    UnitOptionCandidate,
)


def _sample_plan() -> MigrationPlan:
    return MigrationPlan(
        app_id="linkding",
        selected_scenario="bursty",
        entry=EntryTopologyPlan(
            entry_kind="alb_front",
            vpc_private_subnets=True,
            s3_dynamodb_gateway_endpoints=True,
            nat_gateway_enabled=True,
            auth_carrier="externalized_session_store",
            seed_ids=["SEED-ENTRY-02"],
            rationale="test entry",
        ),
        selected_units={
            "U-bookmark-core": UnitOptionCandidate(
                option_id="O1",
                compute="ecs_fargate",
                routing="alb_target",
                storage="s3",
                service_group="core-api",
                interactions_out=["sqs"],
            ),
            "U-identity-account": UnitOptionCandidate(
                option_id="O2",
                compute="ecs_fargate",
                routing="alb_target",
                storage="none",
                service_group="core-api",
            ),
            "U-admin-console": UnitOptionCandidate(
                option_id="O3",
                compute="ecs_fargate",
                routing="alb_target",
                storage="none",
                service_group="core-api",
            ),
            "U-html-snapshot-pipeline": UnitOptionCandidate(
                option_id="O4",
                compute="ecs_fargate",
                routing="no_external_route",
                storage="s3",
                service_group="snapshot-worker",
            ),
            "U-metadata-enrichment": UnitOptionCandidate(
                option_id="O5",
                compute="lambda_event",
                routing="no_external_route",
                storage="lambda_tmp",
            ),
        },
        cost_preview=CostStructurePreview(
            f_m_hourly_usd=0.2787,
            f_n_hourly_usd=0.3355,
            v_n_per_req_est_usd=0.00001,
            predicted_advantage_regime="high_steady_only",
        ),
    )


def test_c2_anti_detour_rules_in_agent_and_prompt() -> None:
    agent_md = (Path(__file__).resolve().parents[1] / "agents" / "rsi-cdk-engineer.md").read_text(encoding="utf-8")
    goal = STAGE_SUMMARIES["C2"]
    for text in (agent_md, goal):
        assert "generate-migration-cdk" in text
        assert "execute_changeset.py" in text
        assert "--no-rollback" in text
        assert "storage/variants/" in text


def test_generate_migration_cdk_coalesces_service_groups_and_guards_overwrite(tmp_path: Path) -> None:
    plan = _sample_plan()
    baseline = BaselineSpec(db_engine="rds-postgresql", db_instance_class="db.m6g.large")
    topo = summarize_migration_topology(plan, baseline, variant="v0")
    assert [g["groupName"] for g in topo["fargateGroups"]] == ["core-api", "snapshot-worker"]
    assert topo["fargateGroups"][0]["publicRoute"] is True
    assert topo["fargateGroups"][1]["publicRoute"] is False
    assert [u["unitId"] for u in topo["lambdaUnits"]] == ["U-metadata-enrichment"]
    assert topo["needsS3"] is True
    assert topo["needsBus"] is True
    assert topo["dbMode"] == "rds_postgresql"

    out = tmp_path / "infra"
    res = generate_migration_cdk_project(out, plan, baseline, run_tag="linkding-v12-01", variant="v0")
    assert res["skipped"] is False
    assert res["stack_name"] == "rsi-linkding-v0"
    assert res["fargate_groups"] == ["core-api", "snapshot-worker"]
    assert res["lambda_units"] == ["U-metadata-enrichment"]

    stack_ts = (out / "lib" / "migration-stack.ts").read_text(encoding="utf-8")
    assert "autoDeleteObjects: true" in stack_ts
    assert "RemovalPolicy.DESTROY" in stack_ts
    assert "SqsEventSource" in stack_ts
    assert "deadLetterQueue" in stack_ts
    assert "scaleOnCpuUtilization" in stack_ts
    assert "rds.DatabaseInstance" in stack_ts

    app_ts = (out / "bin" / "app.ts").read_text(encoding="utf-8")
    assert "rsi:run" in app_ts
    assert "rsi:variant" in app_ts

    cdk_json = json.loads((out / "cdk.json").read_text(encoding="utf-8"))
    assert len(cdk_json["context"]["fargateGroups"]) == 2
    assert cdk_json["context"]["natEnabled"] is True

    # Must refuse overwrite when force=False
    res_skip = generate_migration_cdk_project(out, plan, baseline, run_tag="linkding-v12-01", variant="v0")
    assert res_skip["skipped"] is True

    # Variant override to Aurora Serverless v2 with force=True
    res_asv2 = generate_migration_cdk_project(
        out,
        plan,
        baseline,
        run_tag="linkding-v12-01",
        variant="DA-H5-ASV2",
        db_replacement="aurora_serverless_v2",
        force=True,
    )
    assert res_asv2["skipped"] is False
    assert res_asv2["db_mode"] == "aurora_serverless_v2"
    cdk_json2 = json.loads((out / "cdk.json").read_text(encoding="utf-8"))
    assert cdk_json2["context"]["dbMode"] == "aurora_serverless_v2"
    assert cdk_json2["context"]["stackName"] == "rsi-linkding-da-h5-asv2"
