from __future__ import annotations

import io
import json
import tarfile
import time
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError, EndpointConnectionError

from . import config


def retry(fn, attempts: int = 8, delay: float = 2.0):
    last = None
    for _ in range(attempts):
        try:
            return fn()
        except (ClientError, EndpointConnectionError) as exc:
            last = exc
            time.sleep(delay)
    raise last  # type: ignore[misc]


def session() -> boto3.Session:
    return boto3.Session()


def cf():
    return session().client("cloudformation", region_name=config.REGION)


def ec2():
    return session().client("ec2", region_name=config.REGION)


def ssm():
    return session().client("ssm", region_name=config.REGION)


def s3():
    return session().client("s3", region_name=config.REGION)


def load_state() -> dict[str, Any]:
    if config.STATE.exists():
        return json.loads(config.STATE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict[str, Any]) -> None:
    config.ensure_work()
    config.STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def stack_status(name: str) -> str | None:
    def get():
        try:
            return cf().describe_stacks(StackName=name)["Stacks"][0]["StackStatus"]
        except ClientError as exc:
            if "does not exist" in str(exc):
                return None
            raise

    return retry(get)


def stack_exists(name: str) -> bool:
    return stack_status(name) not in (None, "DELETE_COMPLETE")


def stack_outputs(name: str) -> dict[str, str]:
    stacks = retry(lambda: cf().describe_stacks(StackName=name))["Stacks"]
    return {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", [])}


def stack_resources(name: str) -> dict[str, dict[str, str]]:
    out = {}
    pages = retry(lambda: list(cf().get_paginator("list_stack_resources").paginate(StackName=name)))
    for page in pages:
        for r in page["StackResourceSummaries"]:
            out[r["LogicalResourceId"]] = {"type": r["ResourceType"], "physical": r.get("PhysicalResourceId", "")}
    return out


def wait_stack(name: str, action: str) -> None:
    waiter = cf().get_waiter(f"stack_{action}_complete")
    waiter.wait(StackName=name, WaiterConfig={"Delay": 15, "MaxAttempts": 120})


def create_stack(name: str, template: Path, params: list[dict[str, str]], log: Path) -> dict[str, str]:
    log.parent.mkdir(parents=True, exist_ok=True)
    body = template.read_text(encoding="utf-8")
    cf().create_stack(
        StackName=name,
        TemplateBody=body,
        Capabilities=["CAPABILITY_IAM", "CAPABILITY_NAMED_IAM"],
        Parameters=params,
        Tags=[{"Key": "Project", "Value": "m2s-immich-demo"}],
    )
    wait_stack(name, "create")
    outputs = stack_outputs(name)
    with log.open("a", encoding="utf-8") as f:
        f.write(f"stack {name} created: {json.dumps(outputs)}\n")
    return outputs


def delete_stack(name: str, log: Path) -> None:
    if not stack_exists(name):
        return
    cf().delete_stack(StackName=name)
    wait_stack(name, "delete")
    with log.open("a", encoding="utf-8") as f:
        f.write(f"stack {name} deleted\n")


def default_network() -> tuple[str, str]:
    client = ec2()
    vpcs = client.describe_vpcs(Filters=[{"Name": "is-default", "Values": ["true"]}])["Vpcs"]
    if not vpcs:
        raise RuntimeError("no default VPC in us-east-1")
    vpc = vpcs[0]["VpcId"]
    subs = client.describe_subnets(Filters=[{"Name": "default-for-az", "Values": ["true"]}])["Subnets"]
    if not subs:
        raise RuntimeError("no default subnets in us-east-1")
    # us-east-1a is not present in this account; pick any available default AZ.
    sub = sorted(subs, key=lambda s: s["AvailabilityZone"])[0]
    return vpc, sub["SubnetId"]


def preflight() -> dict[str, Any]:
    sess = session()
    creds = sess.get_credentials()
    if creds is None:
        raise RuntimeError("no AWS credentials in the default boto3 chain")
    identity = sess.client("sts", region_name=config.REGION).get_caller_identity()
    vpc, subnet = default_network()
    result: dict[str, Any] = {
        "account": identity["Account"],
        "arn": identity["Arn"],
        "region": config.REGION,
        "vpc": vpc,
        "subnet": subnet,
        "stacks": {name: stack_status(name) for name in (config.INFRA_STACK, config.LAMBDA_STACK)},
    }
    try:
        q = session().client("service-quotas", region_name=config.REGION)
        result["ec2_od_vcpu_quota"] = q.get_service_quota(ServiceCode="ec2", QuotaCode="L-1216C47A")["Quota"]["Value"]
        result["lambda_concurrency_quota"] = q.get_service_quota(ServiceCode="lambda", QuotaCode="L-B99A9384")["Quota"]["Value"]
    except Exception as exc:  # noqa: BLE001 - optional quota check
        result["quota_error"] = f"{type(exc).__name__}: {exc}"
    return result


def wait_for_ssm(instance_ids: list[str], log: Path, timeout_s: int = 900) -> None:
    client = ssm()
    deadline = time.time() + timeout_s
    want = set(instance_ids)
    while time.time() < deadline:
        try:
            got = {i["InstanceId"] for i in client.describe_instance_information()["InstanceInformationList"]}
        except Exception:  # noqa: BLE001
            got = set()
        if want <= got:
            with log.open("a", encoding="utf-8") as f:
                f.write(f"SSM registered: {sorted(want)}\n")
            return
        time.sleep(10)
    raise RuntimeError(f"SSM registration timed out for {sorted(want)}")


def ssm_run(instance_id: str, script: str, log: Path, timeout_s: int = 3600) -> str:
    client = ssm()
    command = retry(
        lambda: client.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [script], "executionTimeout": [str(timeout_s)]},
            TimeoutSeconds=600,
        )["Command"]["CommandId"]
    )
    deadline = time.time() + timeout_s + 180
    while time.time() < deadline:
        time.sleep(5)
        try:
            inv = client.get_command_invocation(CommandId=command, InstanceId=instance_id)
        except client.exceptions.InvocationDoesNotExist:
            continue
        except Exception:  # noqa: BLE001 - flaky control plane
            continue
        if inv["Status"] in ("Success", "Failed", "Cancelled", "TimedOut"):
            text = inv.get("StandardOutputContent", "") + inv.get("StandardErrorContent", "")
            with log.open("a", encoding="utf-8") as f:
                f.write(f"--- {instance_id} {inv['Status']}\n{text}\n")
            if inv["Status"] != "Success":
                raise RuntimeError(f"SSM command on {instance_id} {inv['Status']}: {text[-2000:]}")
            return inv.get("StandardOutputContent", "")
    raise RuntimeError(f"SSM command {command} on {instance_id} did not finish")


def infra_up(log: Path) -> dict[str, str]:
    state = load_state()
    vpc, subnet = default_network()
    if stack_exists(config.INFRA_STACK):
        outputs = stack_outputs(config.INFRA_STACK)
        with log.open("a", encoding="utf-8") as f:
            f.write(f"reusing existing stack {config.INFRA_STACK}: {json.dumps(outputs)}\n")
    else:
        outputs = create_stack(
            config.INFRA_STACK,
            config.TEMPLATES / "infra.yaml",
            [
                {"ParameterKey": "VpcId", "ParameterValue": vpc},
                {"ParameterKey": "SubnetId", "ParameterValue": subnet},
                {"ParameterKey": "ServerInstanceType", "ParameterValue": config.SERVER_INSTANCE_TYPE},
                {"ParameterKey": "MlInstanceType", "ParameterValue": config.ML_INSTANCE_TYPE},
            ],
            log,
        )
    wait_for_ssm([outputs["ServerId"], outputs["MlId"]], log)
    state["infra"] = outputs
    state["vpc"] = vpc
    state["subnet"] = subnet
    save_state(state)
    return outputs


def empty_bucket(bucket: str) -> None:
    resource = session().resource("s3", region_name=config.REGION).Bucket(bucket)
    try:
        resource.object_versions.delete()
    except Exception:  # noqa: BLE001 - versioning may be disabled
        pass
    try:
        resource.objects.all().delete()
    except Exception:  # noqa: BLE001
        pass


def infra_down(log: Path) -> None:
    state = load_state()
    outputs = state.get("infra") or (stack_outputs(config.INFRA_STACK) if stack_exists(config.INFRA_STACK) else {})
    bucket = outputs.get("Bucket")
    if bucket:
        empty_bucket(bucket)
    delete_stack(config.INFRA_STACK, log)
    state.pop("infra", None)
    save_state(state)


def single_up(log: Path) -> dict[str, str]:
    state = load_state()
    vpc, subnet = default_network()
    if stack_exists(config.SINGLE_STACK):
        outputs = stack_outputs(config.SINGLE_STACK)
    else:
        outputs = create_stack(
            config.SINGLE_STACK,
            config.TEMPLATES / "single.yaml",
            [
                {"ParameterKey": "VpcId", "ParameterValue": vpc},
                {"ParameterKey": "SubnetId", "ParameterValue": subnet},
                {"ParameterKey": "InstanceType", "ParameterValue": config.SINGLE_INSTANCE_TYPE},
            ],
            log,
        )
    wait_for_ssm([outputs["SingleId"]], log)
    state["single"] = outputs
    save_state(state)
    return outputs


def single_down(log: Path) -> None:
    state = load_state()
    outputs = state.get("single") or (stack_outputs(config.SINGLE_STACK) if stack_exists(config.SINGLE_STACK) else {})
    if outputs.get("Bucket"):
        empty_bucket(outputs["Bucket"])
    delete_stack(config.SINGLE_STACK, log)
    state.pop("single", None)
    save_state(state)


def make_tarball(root: Path, log: Path) -> bytes:
    """Tar the demo assets needed on the server: assets/ and immich_demo/."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in ("assets", "immich_demo"):
            base = root / name
            for path in sorted(base.rglob("*")):
                if "__pycache__" in path.parts or path.name.endswith(".pyc"):
                    continue
                if path.is_file():
                    tar.add(path, arcname=str(path.relative_to(root)))
    data = buf.getvalue()
    with log.open("a", encoding="utf-8") as f:
        f.write(f"bootstrap tarball: {len(data)} bytes\n")
    return data


def upload_bootstrap(bucket: str, data: bytes, key: str) -> str:
    client = s3()
    client.put_object(Bucket=bucket, Key=key, Body=data)
    return client.generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=3600
    )


def download_bytes(bucket: str, key: str) -> bytes:
    return s3().get_object(Bucket=bucket, Key=key)["Body"].read()


def put_json(bucket: str, key: str, obj: Any) -> None:
    s3().put_object(Bucket=bucket, Key=key, Body=json.dumps(obj, indent=2).encode("utf-8"), ContentType="application/json")


def get_json(bucket: str, key: str) -> Any:
    return json.loads(download_bytes(bucket, key))
