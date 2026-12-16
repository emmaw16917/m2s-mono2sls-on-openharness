"""E5 Mandatory AWS Resource Cleanup & Residual Billed Resource Auditor."""
from __future__ import annotations

from typing import Any


def verify_zero_residual_resources(
    run_tag: str,
    region: str = "us-east-1",
    dry_run: bool = False,
    boto_session: Any | None = None,
) -> dict[str, Any]:
    """Scan AWS Resource Groups Tagging API (plus NAT/RDS/ALB/EC2) for any remaining billed resources
    tagged `rsi:run=<run_tag>` after `cdk destroy` (§4.5 E5)."""
    if dry_run:
        return {
            "clean": True,
            "mode": "dry_run",
            "run_tag": run_tag,
            "region": region,
            "residual_resources": [],
        }

    import boto3

    sess = boto_session or boto3.Session(region_name=region)
    tagging = sess.client("resourcegroupstaggingapi")
    ec2 = sess.client("ec2")

    watched_types = [
        "ec2:instance",
        "ec2:natgateway",
        "elasticloadbalancing:loadbalancer",
        "ecs:service",
        "rds:db",
        "rds: cluster",
        "rds:proxy",
    ]
    resp = tagging.get_resources(
        TagFilters=[{"Key": "rsi:run", "Values": [run_tag]}],
        ResourceTypeFilters=[t.replace(" ", "") for t in watched_types],
    )

    residual: list[str] = []
    for item in resp.get("ResourceTagMappingList") or []:
        arn = str(item.get("ResourceARN") or "")
        # Filter out already-terminated EC2 instances or deleted NAT gateways that linger in describe for ~1 hr
        if ":instance/" in arn:
            iid = arn.rsplit("/", 1)[-1]
            insts = ec2.describe_instances(InstanceIds=[iid]).get("Reservations") or []
            states = [i["State"]["Name"] for r in insts for i in r.get("Instances", [])]
            if all(s in ("terminated", "shutting-down") for s in states):
                continue
        if ":natgateway/" in arn:
            nid = arn.rsplit("/", 1)[-1]
            nats = ec2.describe_nat_gateways(NatGatewayIds=[nid]).get("NatGateways") or []
            if all(n.get("State") in ("deleted", "deleting") for n in nats):
                continue
        residual.append(arn)

    return {
        "clean": len(residual) == 0,
        "mode": "aws_live",
        "run_tag": run_tag,
        "region": region,
        "residual_resources": residual,
    }
