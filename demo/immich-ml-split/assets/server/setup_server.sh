#!/usr/bin/env bash
set -euo pipefail

dnf install -y -q docker tar gzip >/dev/null
systemctl enable --now docker

mkdir -p /opt/immich-demo/{upload,postgres,logs/nginx,results,dataset,ml-lambda,single-cache}

if ! docker compose version >/dev/null 2>&1; then
  mkdir -p /usr/local/lib/docker/cli-plugins
  curl -fsSL https://github.com/docker/compose/releases/download/v2.29.7/docker-compose-linux-x86_64 \
    -o /usr/local/lib/docker/cli-plugins/docker-compose
  chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
fi

if [ ! -f /opt/immich-demo/assets/server/docker-compose.yml ]; then
  : "${BOOTSTRAP_URL:?BOOTSTRAP_URL is required when assets are missing}"
  rm -rf /opt/immich-demo/assets /opt/immich-demo/immich_demo
  curl -fsSL "$BOOTSTRAP_URL" -o /tmp/immich-demo.tgz
  tar xzf /tmp/immich-demo.tgz -C /opt/immich-demo
fi

cd /opt/immich-demo/assets/server
SERVICES="immich-server database redis ml-baseline-gateway ml-lambda-gateway"
if [ "${WITH_ML:-0}" = "1" ]; then
  SERVICES="$SERVICES immich-machine-learning"
fi
for i in $(seq 1 8); do
  if docker compose pull $SERVICES; then break; fi
  echo "compose pull retry $i"; sleep 30
done
if [ "${WITH_ML:-0}" = "1" ]; then
  docker compose up -d immich-machine-learning
fi
docker compose up -d immich-server database redis ml-baseline-gateway
for i in $(seq 1 120); do
  if curl -sf http://127.0.0.1:2283/api/server/ping >/dev/null; then
    echo "READY"
    exit 0
  fi
  sleep 5
done
docker compose logs --tail=200
exit 1
