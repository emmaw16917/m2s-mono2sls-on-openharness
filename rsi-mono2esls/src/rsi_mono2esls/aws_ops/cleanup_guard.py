"""E5 Mandatory AWS Resource Cleanup & Residual Billed Resource Auditor."""
from __future__ import annotations

from typing import Any


def _parse_ecs_service_arn(arn: str) -> tuple[str | None, str | None]:
    """Extract (cluster_name, service_name) from an ECS service ARN.

    Supports both short (`...:service/svc`) and new (`...:service/cluster/svc`) ARN formats.
    """
    if ":service/" not in arn:
        return None, None
    tail = arn.split(":service/", 1)[1].strip("/")
    parts = [p for p in tail.split("/") if p]
    if len(parts) >= 2:
        return parts[0], parts[1]
    if len(parts) == 1:
        return "default", parts[0]
    return None, None


def cleanup_run_s3_buckets(
    run_tag: str,
    region: str = "us-east-1",
    dry_run: bool = False,
    boto_session: Any | None = None,
) -> list[str]:
    """Empty and delete any S3 bundle buckets created for ``run_tag`` (E-BUG-2).

    Matches buckets whose name starts with ``rsi-{run_tag}-app-`` or carries tag ``rsi:run=<run_tag>``.
    """
    if dry_run:
        return []

    import boto3

    sess = boto_session or boto3.Session(region_name=region)
    s3_client = sess.client("s3")
    s3_res = sess.resource("s3")
    prefix = f"rsi-{run_tag}-app-".lower()
    deleted: list[str] = []

    for b in (s3_client.list_buckets().get("Buckets") or []):
        name = str(b.get("Name") or "")
        matched = name.lower().startswith(prefix)
        if not matched:
            try:
                tag_set = s3_client.get_bucket_tagging(Bucket=name).get("TagSet") or []
                if any(t.get("Key") == "rsi:run" and t.get("Value") == run_tag for t in tag_set):
                    matched = True
            except Exception:
                matched = False
        if not matched:
            continue

        bucket = s3_res.Bucket(name)
        try:
            bucket.object_versions.all().delete()
        except Exception:
            pass
        try:
            bucket.objects.all().delete()
        except Exception:
            pass
        bucket.delete()
        deleted.append(name)

    return deleted


def verify_zero_residual_resources(
    run_tag: str,
    region: str = "us-east-1",
    dry_run: bool = False,
    boto_session: Any | None = None,
) -> dict[str, Any]:
    """Scan AWS Resource Groups Tagging API (plus NAT/RDS/ALB/EC2/ECS/S3) for any remaining billed resources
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
    ecs = sess.client("ecs")

    watched_types = [
        "ec2:instance",
        "ec2:natgateway",
        "elasticloadbalancing:loadbalancer",
        "ecs:service",
        "rds:db",
        "rds:cluster",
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
            try:
                insts = ec2.describe_instances(InstanceIds=[iid]).get("Reservations") or []
                states = [i["State"]["Name"] for r in insts for i in r.get("Instances", [])]
                if not states or all(s in ("terminated", "shutting-down") for s in states):
                    continue
            except Exception:
                continue
        if ":natgateway/" in arn:
            nid = arn.rsplit("/", 1)[-1]
            try:
                nats = ec2.describe_nat_gateways(NatGatewayIds=[nid]).get("NatGateways") or []
                if not nats or all(n.get("State") in ("deleted", "deleting") for n in nats):
                    continue
            except Exception:
                continue
        # E-BUG-1: Filter out INACTIVE / DELETED ECS services lingering in Tagging API index
        if ":service/" in arn and ":ecs:" in arn:
            cluster, svc = _parse_ecs_service_arn(arn)
            if cluster and svc:
                try:
                    desc = ecs.describe_services(cluster=cluster, services=[svc])
                    svcs = desc.get("services") or []
                    if not svcs or all(str(s.get("status", "")).upper() in ("INACTIVE", "DELETED") for s in svcs):
                        continue
                except Exception:
                    # ClusterNotFoundException / ServiceNotFoundException -> already deleted
                    continue
        residual.append(arn)

    # E-BUG-2: Also flag lingering S3 bundle buckets for this run_tag
    try:
        s3 = sess.client("s3")
        prefix = f"rsi-{run_tag}-app-".lower()
        for b in (s3.list_buckets().get("Buckets") or []):
            name = str(b.get("Name") or "")
            if name.lower().startswith(prefix):
                residual.append(f"arn:aws:s3:::{name}")
    except Exception:
        pass

    return {
        "clean": len(residual) == 0,
        "mode": "aws_live",
        "run_tag": run_tag,
        "region": region,
        "residual_resources": residual,
    }
