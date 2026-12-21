"""SSM Run Command k6 open-loop load driver (SSH-free, modeled after e2e_ec2.py)."""
from __future__ import annotations

import json
import time
from typing import Any


class SsmK6LoadDriver:
    """Drives k6 `constant-arrival-rate` workloads on the same-AZ load-generator EC2 via SSM + S3."""

    def __init__(self, region: str, instance_id: str, results_bucket: str, boto_session: Any | None = None):
        import boto3

        self.region = region
        self.instance_id = instance_id
        self.results_bucket = results_bucket
        sess = boto_session or boto3.Session(region_name=region)
        self.ssm = sess.client("ssm")
        self.s3 = sess.client("s3")
        self.asg = sess.client("autoscaling")

    def run_k6_point(
        self,
        script_s3_key: str,
        target_url: str,
        point_label: str,
        target_rps: float,
        duration_min: int = 12,
        poll_s: float = 5.0,
    ) -> dict[str, Any]:
        out_key = f"results/{point_label}-{int(time.time())}.json"
        commands = [
            "set -euo pipefail",
            f"aws s3 cp s3://{self.results_bucket}/{script_s3_key} /tmp/workload.js",
            (
                f"k6 run /tmp/workload.js "
                f"-e TARGET_URL='{target_url}' -e TARGET_RPS='{target_rps}' -e DURATION_MIN='{duration_min}' "
                f"--summary-export=/tmp/k6_summary.json"
            ),
            f"aws s3 cp /tmp/k6_summary.json s3://{self.results_bucket}/{out_key}",
        ]
        resp = self.ssm.send_command(
            InstanceIds=[self.instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": commands},
        )
        cmd_id = resp["Command"]["CommandId"]

        while True:
            inv = self.ssm.get_command_invocation(CommandId=cmd_id, InstanceId=self.instance_id)
            status = inv["Status"]
            if status in ("Success", "Failed", "Cancelled", "TimedOut"):
                if status != "Success":
                    raise RuntimeError(f"SSM k6 command failed ({status}): {inv.get('StandardErrorContent', '')}")
                break
            time.sleep(poll_s)

        obj = self.s3.get_object(Bucket=self.results_bucket, Key=out_key)
        return json.loads(obj["Body"].read().decode("utf-8"))

    def reset_asg_to_single_node(self, asg_name: str, lock_single: bool = False) -> None:
        """Enforce A4 L5/L6 & M-ref discipline: lock min=max=1 for calibration or reset desired=1 between high points."""
        kwargs: dict[str, Any] = {"AutoScalingGroupName": asg_name, "MinSize": 1, "DesiredCapacity": 1}
        if lock_single:
            kwargs["MaxSize"] = 1
        self.asg.update_auto_scaling_group(**kwargs)
