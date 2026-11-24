from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import urlparse

from . import aws_infra, config


def build_image(server_id: str, ecr_uri: str, log: Path) -> str:
    """Build and push the Lambda image on the server EC2 (Linux, x86_64)."""
    image_tag = config.LAMBDA_IMAGE_TAG
    script = f"""set -euo pipefail
if ! command -v aws >/dev/null 2>&1; then
  dnf install -y -q awscli-2 >/dev/null 2>&1 || dnf install -y -q awscli >/dev/null 2>&1
fi
REGION={config.REGION}
ECR_URI={ecr_uri!r}
TAG={image_tag!r}
cd /opt/immich-demo/assets/ml-lambda
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$ECR_URI"
for i in $(seq 1 8); do
  if docker pull ghcr.io/immich-app/immich-machine-learning:{config.IMMICH_VERSION}; then break; fi
  echo "base image pull retry $i"; sleep 30
done
docker image inspect ghcr.io/immich-app/immich-machine-learning:{config.IMMICH_VERSION} >/dev/null
ADAPTER=""
for tag in 0.8.6 0.8.5 0.8.4; do
  for i in $(seq 1 4); do
    if docker pull "public.ecr.aws/awsguru/aws-lambda-adapter:$tag"; then
      ADAPTER="public.ecr.aws/awsguru/aws-lambda-adapter:$tag"
      break 2
    fi
    echo "adapter pull retry $tag/$i"; sleep 20
  done
done
if [ -z "$ADAPTER" ]; then echo "no lambda web adapter tag available" >&2; exit 1; fi
docker build --build-arg LWA_IMAGE="$ADAPTER" -t "$ECR_URI:$TAG" .
docker push "$ECR_URI:$TAG"
docker image inspect "$ECR_URI:$TAG" --format '{{{{.Size}}}}' | awk '{{print "IMAGE_SIZE=" $1}}'
aws ecr describe-images --repository-name m2s-immich-ml --image-ids imageTag="$TAG" --region "$REGION" \
  --query 'imageDetails[0].imageDigest' --output text | awk '{{print "IMAGE_DIGEST=" $1}}'
"""
    out = aws_infra.ssm_run(server_id, script, log, timeout_s=3600)
    image_uri = f"{ecr_uri}:{image_tag}"
    with log.open("a", encoding="utf-8") as f:
        f.write(f"image built: {image_uri}\n{out[-2000:]}\n")
    return image_uri


def lambda_up(image_uri: str, log: Path) -> dict[str, str]:
    # A previous failed create leaves ROLLBACK_COMPLETE; delete it first.
    if aws_infra.stack_exists(config.LAMBDA_STACK):
        aws_infra.delete_stack(config.LAMBDA_STACK, log)
    outputs = aws_infra.create_stack(
        config.LAMBDA_STACK,
        config.TEMPLATES / "lambda.yaml",
        [
            {"ParameterKey": "ImageUri", "ParameterValue": image_uri},
            {"ParameterKey": "MemorySize", "ParameterValue": str(config.LAMBDA_MEMORY_MB)},
            {"ParameterKey": "Timeout", "ParameterValue": str(config.LAMBDA_TIMEOUT_S)},
            {"ParameterKey": "EphemeralStorage", "ParameterValue": str(config.LAMBDA_EPHEMERAL_MB)},
            {"ParameterKey": "ReservedConcurrency", "ParameterValue": str(config.LAMBDA_RESERVED_CONCURRENCY)},
        ],
        log,
    )
    state = aws_infra.load_state()
    state["lambda"] = outputs
    state["image_uri"] = image_uri
    aws_infra.save_state(state)
    return outputs


def render_lambda_conf(template: Path, function_url: str) -> str:
    host = urlparse(function_url).netloc
    return template.read_text(encoding="utf-8").replace("__FUNCTION_URL_HOST__", host)


def update_lambda_gateway(server_id: str, bucket: str, function_url: str, log: Path) -> None:
    conf = render_lambda_conf(config.ASSETS / "server" / "nginx-lambda.conf.template", function_url)
    key = "bootstrap/nginx-lambda.conf"
    aws_infra.s3().put_object(Bucket=bucket, Key=key, Body=conf.encode("utf-8"))
    url = aws_infra.s3().generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=3600
    )
    script = f"""set -euo pipefail
curl -fsSL {url!r} -o /opt/immich-demo/assets/server/nginx-lambda.conf
cd /opt/immich-demo/assets/server
docker compose up -d --force-recreate ml-lambda-gateway
docker compose ps ml-lambda-gateway
"""
    aws_infra.ssm_run(server_id, script, log, timeout_s=300)


def lambda_down(log: Path) -> None:
    aws_infra.delete_stack(config.LAMBDA_STACK, log)
    # Lambda creates its log group; delete it even if the stack is gone.
    try:
        logs = aws_infra.session().client("logs", region_name=config.REGION)
        logs.delete_log_group(logGroupName=f"/aws/lambda/{config.LAMBDA_FUNCTION_NAME}")
    except Exception:  # noqa: BLE001
        pass
    state = aws_infra.load_state()
    state.pop("lambda", None)
    aws_infra.save_state(state)
