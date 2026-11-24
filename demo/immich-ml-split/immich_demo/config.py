from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

REGION = "us-east-1"
INFRA_STACK = "m2s-e2e-immich-infra"
LAMBDA_STACK = "m2s-e2e-immich-lambda"
SINGLE_STACK = "m2s-e2e-immich-single"
LAMBDA_FUNCTION_NAME = "m2s-immich-ml"
IMMICH_VERSION = "v3.4.2"

SERVER_INSTANCE_TYPE = "c5.xlarge"
ML_INSTANCE_TYPE = "c5.xlarge"
SINGLE_INSTANCE_TYPE = "c5.2xlarge"
EBS_GB = 50

LAMBDA_MEMORY_MB = 3008
LAMBDA_TIMEOUT_S = 300
LAMBDA_EPHEMERAL_MB = 4096
LAMBDA_RESERVED_CONCURRENCY = 25
LAMBDA_IMAGE_TAG = "v1"

# Immich job concurrency (system config, not env vars).
JOB_CONCURRENCY = {
    "smartSearch": 8,
    "faceDetection": 8,
    "facialRecognition": 1,
    "thumbnailGeneration": 4,
    "metadataExtraction": 8,
    "videoConversion": 1,
}
ML_QUEUES = ["smartSearch", "faceDetection"]
PAUSE_QUEUES = ["smartSearch", "faceDetection", "facialRecognition", "ocr", "duplicateDetection"]

DATASET_COUNT = 2000
COCO_COUNT = 2000
LFW_COUNT = 0
MAX_IMAGE_BYTES = 5 * 1024 * 1024
COCO_URL = "http://images.cocodataset.org/zips/val2017.zip"
LFW_URL = "http://vis-www.cs.umass.edu/lfw/lfw.tgz"

# us-east-1 on-demand prices (verify before reporting).
EC2_C5_XLARGE_HOURLY = 0.17
EC2_C5_2XLARGE_HOURLY = 0.34
EBS_GP3_GB_MONTH = 0.08
LAMBDA_GB_S = 0.0000166667
LAMBDA_REQUEST = 0.0000002
ECR_GB_MONTH = 0.10
S3_GB_MONTH = 0.023
CLOUDWATCH_LOG_GB = 0.50

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
TEMPLATES = ROOT / "templates"
# In the harness container ROOT is /app and has no repo parent; only the
# orchestrator needs REPO/RESULTS.
REPO = ROOT.parents[1] if len(ROOT.parents) > 1 else ROOT
WORK = Path(os.environ.get("M2S_IMMICH_WORK", r"D:\tmp\immich-ml-split"))
STATE = WORK / "state.json"
ORCH_LOG = WORK / "orchestrator.log"

_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
RESULTS = REPO / "Mono2Sls-artifacts" / "tests" / "results-e2e" / "immich-ml-split" / _date


def ensure_work() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    RESULTS.mkdir(parents=True, exist_ok=True)
