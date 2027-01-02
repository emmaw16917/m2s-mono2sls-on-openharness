"""A3 WSGI entry point, included only in the deployment bundle."""

import json
import os

import boto3


def _configure_jwt():
    parameter = os.environ.get("RSI_JWT_PARAMETER")
    if not parameter:
        raise RuntimeError("RSI_JWT_PARAMETER must be configured")

    try:
        ssm = boto3.client("ssm", region_name="us-east-1")
        record = ssm.get_parameter(Name=parameter, WithDecryption=True)["Parameter"]
        if record.get("Type") != "SecureString":
            raise ValueError("Unexpected parameter type")
        access = json.loads(record["Value"])["access"]
        if not isinstance(access, str) or not access.strip():
            raise ValueError("Invalid JWT signing key")
    except Exception:
        raise RuntimeError("Could not load the A3 JWT signing key from SSM") from None

    os.environ["JWT_SECRET_KEY"] = access


_configure_jwt()

from app import app


@app.get("/health")
def _rsi_health():
    return {"status": "ok"}
