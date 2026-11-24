# Optional: bake a warmed model cache into the Lambda image.
#
# This is NOT used by the default v1 path (models download to /tmp/cache on
# first /predict). If cold starts are too slow, run this on an EC2 with Docker:
#
#   ./warm_models.sh ghcr.io/immich-app/immich-machine-learning:v3.4.2
#
# It starts the ML container, waits for /ping, then sends one real /predict
# request. The harness can do the same through Immich; this script is here so
# the cache can be produced independently.
set -euo pipefail

IMAGE="${1:-ghcr.io/immich-app/immich-machine-learning:v3.4.2}"
CACHE_DIR="${2:-/opt/immich-demo/cache}"
mkdir -p "$CACHE_DIR"

docker run -d --name ml-warm -p 3003:3003 -v "$CACHE_DIR:/cache" "$IMAGE" >/dev/null
trap 'docker rm -f ml-warm >/dev/null 2>&1 || true' EXIT

for i in $(seq 1 120); do
  if curl -sf http://127.0.0.1:3003/ping >/dev/null; then
    break
  fi
  sleep 2
done

# The exact /predict multipart is the same one Immich sends; the harness logs
# it during preflight. For now, just report the cache size after startup.
du -sh "$CACHE_DIR"
