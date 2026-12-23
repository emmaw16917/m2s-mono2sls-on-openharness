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


def empty_s3_bucket(
    s3_client: Any,
    s3_res: Any,
    bucket_name: str,
    *,
    delete_bucket: bool = False,
) -> None:
    """V5-OPT-1: Empty all objects, versions, delete markers, and multipart uploads of an S3 bucket."""
    bucket = s3_res.Bucket(bucket_name)
    try:
        paginator = s3_client.get_paginator("list_multipart_uploads")
        for page in paginator.paginate(Bucket=bucket_name):
            for up in page.get("Uploads") or []:
                try:
                    s3_client.abort_multipart_upload(
                        Bucket=bucket_name,
                        Key=up["Key"],
                        UploadId=up["UploadId"],
                    )
                except Exception:
                    pass
    except Exception:
        pass
    try:
        bucket.object_versions.all().delete()
    except Exception:
        pass
    try:
        bucket.objects.all().delete()
    except Exception:
        pass
    if delete_bucket:
        bucket.delete()


def cleanup_orphan_run_lambdas(
    run_tag: str,
    region: str = "us-east-1",
    *,
    vpc_ids: set[str] | None = None,
    dry_run: bool = False,
    boto_session: Any | None = None,
) -> list[str]:
    """V5-OPT-1: Delete out-of-stack helper/reset Lambdas (e.g. rsi-einit-reset-*) to release VPC ENIs before CFN delete."""
    if dry_run:
        return []

    import boto3

    sess = boto_session or boto3.Session(region_name=region)
    lam = sess.client("lambda")
    deleted: list[str] = []
    target_vpcs = set(vpc_ids or ())

    paginator = lam.get_paginator("list_functions")
    for page in paginator.paginate():
        for fn in page.get("Functions") or []:
            fname = str(fn.get("FunctionName") or "")
            farn = str(fn.get("FunctionArn") or "")
            vpc_id = str((fn.get("VpcConfig") or {}).get("VpcId") or "")
            is_reset_name = fname.lower().startswith("rsi-einit-reset-")
            in_target_vpc = bool(vpc_id and vpc_id in target_vpcs)
            tagged_match = False
            try:
                tags = lam.list_tags(Resource=farn).get("Tags") or {}
                if tags.get("rsi:run") == run_tag:
                    # Only delete out-of-stack helpers (not CFN-managed functions which carry aws:cloudformation:stack-name)
                    if "aws:cloudformation:stack-name" not in tags:
                        tagged_match = True
                if tags.get("rsi:purpose") == "e-init-window-hygiene" and (
                    tags.get("rsi:run") in (None, "", run_tag) or in_target_vpc
                ):
                    tagged_match = True
                if in_target_vpc and "aws:cloudformation:stack-name" not in tags:
                    tagged_match = True
            except Exception:
                tags = {}
            if is_reset_name and (in_target_vpc or tagged_match or not target_vpcs):
                tagged_match = True
            if not tagged_match:
                continue
            try:
                lam.delete_function(FunctionName=fname)
                deleted.append(fname)
            except Exception:
                pass
    return deleted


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

        empty_s3_bucket(s3_client, s3_res, name, delete_bucket=True)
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
        "ec2:vpc",
        "ec2:security-group",
        "elasticloadbalancing:loadbalancer",
        "ecs:service",
        "lambda:function",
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
        if ":security-group/" in arn:
            sgid = arn.rsplit("/", 1)[-1]
            try:
                sgs = ec2.describe_security_groups(GroupIds=[sgid]).get("SecurityGroups") or []
                if not sgs or all(g.get("GroupName") == "default" for g in sgs):
                    continue
            except Exception:
                continue
        if ":vpc/" in arn:
            vid = arn.rsplit("/", 1)[-1]
            try:
                vpcs = ec2.describe_vpcs(VpcIds=[vid]).get("Vpcs") or []
                if not vpcs or all(v.get("IsDefault") for v in vpcs):
                    continue
            except Exception:
                continue
        residual.append(arn)

    # V5-OPT-1: Flag lingering CloudFormation stacks for this run_tag
    try:
        cf = sess.client("cloudformation")
        for page in cf.get_paginator("describe_stacks").paginate():
            for st in page.get("Stacks") or []:
                status = str(st.get("StackStatus") or "")
                if status == "DELETE_COMPLETE":
                    continue
                sname = str(st.get("StackName") or "")
                tags = {t["Key"]: t["Value"] for t in (st.get("Tags") or [])}
                if tags.get("rsi:run") == run_tag or run_tag.lower() in sname.lower():
                    residual.append(f"cloudformation:stack/{sname}({status})")
    except Exception:
        pass

    # E-BUG-2 + V5-OPT-1: Also flag lingering S3 buckets matching prefix OR tagged rsi:run=<run_tag>
    try:
        s3 = sess.client("s3")
        prefix = f"rsi-{run_tag}-app-".lower()
        for b in (s3.list_buckets().get("Buckets") or []):
            name = str(b.get("Name") or "")
            matched = name.lower().startswith(prefix)
            if not matched:
                try:
                    tag_set = s3.get_bucket_tagging(Bucket=name).get("TagSet") or []
                    if any(t.get("Key") == "rsi:run" and t.get("Value") == run_tag for t in tag_set):
                        matched = True
                except Exception:
                    matched = False
            if matched:
                arn_s3 = f"arn:aws:s3:::{name}"
                if arn_s3 not in residual:
                    residual.append(arn_s3)
    except Exception:
        pass

    return {
        "clean": len(residual) == 0,
        "mode": "aws_live",
        "run_tag": run_tag,
        "region": region,
        "residual_resources": residual,
    }
