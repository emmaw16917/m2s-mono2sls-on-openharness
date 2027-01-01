#!/usr/bin/env python3
"""V3-OPT-4: Zip monolith source (excluding node_modules/.git/__pycache__) and upload to A3 ArtifactBucket."""
from __future__ import annotations

import argparse
import os
import tempfile
import zipfile
from pathlib import Path

import boto3

EXCLUDE_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "cdk.out", "dist", ".pytest_cache"}


def build_zip(src_dir: Path, zip_path: Path) -> int:
    count = 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(src_dir):
            dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
            for fn in filenames:
                full = Path(dirpath) / fn
                arc = full.relative_to(src_dir).as_posix()
                zf.write(full, arc)
                count += 1
    return count


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--monolith", default=str(Path(__file__).resolve().parents[1] / "bundle_src"), help="Prepared Bookstore runtime directory")
    ap.add_argument("--bucket", required=True, help="Target S3 ArtifactBucketName from stack outputs")
    ap.add_argument("--key", default="monolith-bundle.zip")
    ap.add_argument("--region", default='us-east-1')
    ap.add_argument("--asg-name", default="", help="Optional ASG name to trigger instance refresh after upload")
    args = ap.parse_args()

    src = Path(args.monolith).resolve()
    if not src.is_dir():
        raise SystemExit(f"Monolith directory not found: {src}")

    with tempfile.TemporaryDirectory() as tmp:
        zpath = Path(tmp) / "monolith-bundle.zip"
        n_files = build_zip(src, zpath)
        size_mb = zpath.stat().st_size / (1024 * 1024)
        boto3.client("s3", region_name=args.region).upload_file(str(zpath), args.bucket, args.key)
        print(f"Uploaded {n_files} files ({size_mb:.2f} MB) to s3://{args.bucket}/{args.key}")

    if args.asg_name:
        boto3.client("autoscaling", region_name=args.region).start_instance_refresh(
            AutoScalingGroupName=args.asg_name,
            Preferences={"MinHealthyPercentage": 0, "InstanceWarmup": 90},
        )
        print(f"Triggered instance refresh for ASG {args.asg_name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
