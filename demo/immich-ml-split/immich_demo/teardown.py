from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import aws_infra, config, lambda_stack


def _describe_safe(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def teardown_all(log: Path) -> dict[str, Any]:
    config.ensure_work()
    state = aws_infra.load_state()
    bucket = (state.get("infra") or {}).get("Bucket")

    lambda_stack.lambda_down(log)
    aws_infra.infra_down(log)

    logs = aws_infra.session().client("logs", region_name=config.REGION)
    deleted_groups = []
    try:
        for page in logs.get_paginator("describe_log_groups").paginate(logGroupNamePrefix="/aws/lambda/m2s-immich-ml"):
            for g in page["logGroups"]:
                logs.delete_log_group(logGroupName=g["logGroupName"])
                deleted_groups.append(g["logGroupName"])
    except Exception:  # noqa: BLE001
        pass

    ec2 = aws_infra.session().client("ec2", region_name=config.REGION)
    ecr = aws_infra.session().client("ecr", region_name=config.REGION)
    lam = aws_infra.session().client("lambda", region_name=config.REGION)
    s3 = aws_infra.session().client("s3", region_name=config.REGION)

    running = _describe_safe(
        lambda: [
            {"id": i["InstanceId"], "state": i["State"]["Name"], "tags": {t["Key"]: t["Value"] for t in i.get("Tags", [])}}
            for i in ec2.describe_instances(
                Filters=[{"Name": "tag:Name", "Values": ["m2s-e2e-immich-server", "m2s-e2e-immich-ml"]}]
            )["Reservations"]
            for i in i["Instances"]
            if i["State"]["Name"] in ("pending", "running", "stopping", "stopped")
        ]
    )
    repos = _describe_safe(lambda: [r["repositoryName"] for r in ecr.describe_repositories(repositoryNames=["m2s-immich-ml"])["repositories"]])
    functions = _describe_safe(lambda: [f["FunctionName"] for f in lam.list_functions()["Functions"] if "immich" in f["FunctionName"]])
    bucket_state = _describe_safe(lambda: s3.head_bucket(Bucket=bucket) if bucket else "no-bucket")

    result = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "deleted_log_groups": deleted_groups,
        "remaining_ec2": running,
        "remaining_ecr_repos": repos,
        "remaining_lambda_functions": functions,
        "bucket": bucket_state,
    }
    (config.RESULTS / "teardown.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result
