"""Seed data snapshot resetter before each formal load point (A2 / Q1.2 / E3)."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any


def reset_seed_state(
    strategy: str,
    reset_script: Path | None = None,
    s3_bucket_to_clear: str | None = None,
    s3_prefix: str = "uploads/",
    boto_session: Any | None = None,
) -> dict[str, Any]:
    """Reset application data to the frozen A2 seed snapshot prior to a formal load point."""
    actions_taken: list[str] = []

    if strategy == "annotated_delta":
        return {"ok": True, "strategy": strategy, "actions": ["annotated_delta_only"]}

    if reset_script and reset_script.is_file():
        proc = subprocess.run(
            [str(reset_script)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
        if proc.returncode != 0:
            return {"ok": False, "strategy": strategy, "error": proc.stderr.strip()}
        actions_taken.append(f"ran:{reset_script.name}")

    if s3_bucket_to_clear:
        import boto3

        sess = boto_session or boto3.Session()
        s3 = sess.client("s3")
        paginator = s3.get_paginator("list_objects_v2")
        deleted = 0
        for page in paginator.paginate(Bucket=s3_bucket_to_clear, Prefix=s3_prefix):
            objs = [{"Key": o["Key"]} for o in (page.get("Contents") or [])]
            if objs:
                s3.delete_objects(Bucket=s3_bucket_to_clear, Delete={"Objects": objs})
                deleted += len(objs)
        actions_taken.append(f"s3_deleted:{deleted}")

    return {"ok": True, "strategy": strategy, "actions": actions_taken}
