"""Gunicorn entry point for the deployed baseline; keep the monolith source unchanged."""
import json
import os

import boto3


def _load_signing_key() -> str:
    parameter_name = os.environ["RSI_JWT_PARAMETER"]
    try:
        response = boto3.client("ssm", region_name="us-east-1").get_parameter(
            Name=parameter_name, WithDecryption=True
        )
        parameter = response["Parameter"]
        if parameter["Type"] != "SecureString":
            raise ValueError("Expected SecureString")
        payload = json.loads(parameter["Value"])
        access = payload["access"]
        if not isinstance(access, str) or not access.strip():
            raise ValueError("Expected a nonempty access string")
    except Exception:
        # Do not include the parameter value, parsed JSON, or any key in startup logs.
        raise RuntimeError("Unable to load the baseline signing key from SSM") from None
    return access


os.environ["SECRET_KEY"] = _load_signing_key()

from app import app  # noqa: E402 (source reads SECRET_KEY during import)


@app.get("/health")
def rsi_health():
    return {"status": "ok"}, 200
