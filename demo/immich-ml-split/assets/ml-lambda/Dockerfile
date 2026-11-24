ARG LWA_IMAGE=public.ecr.aws/awsguru/aws-lambda-adapter:0.8.6
FROM ${LWA_IMAGE} AS lwa

FROM ghcr.io/immich-app/immich-machine-learning:v3.4.2

USER root
COPY --from=lwa /lambda-adapter /opt/extensions/lambda-adapter
RUN chmod 755 /opt/extensions/lambda-adapter

ENV PORT=3003 \
    AWS_LWA_PORT=3003 \
    AWS_LWA_READINESS_CHECK_PATH=/ping \
    AWS_LWA_READINESS_CHECK_TIMEOUT=180 \
    AWS_LWA_ASYNC_INIT=true \
    MACHINE_LEARNING_WORKERS=1 \
    MACHINE_LEARNING_REQUEST_THREADS=1 \
    MACHINE_LEARNING_MODEL_TTL=86400 \
    MACHINE_LEARNING_CACHE_FOLDER=/tmp/cache \
    HOME=/tmp \
    HF_HOME=/tmp/cache/hf-cache \
    TRANSFORMERS_CACHE=/tmp/cache \
    XDG_CACHE_HOME=/tmp/cache

# Keep the base image's original ENTRYPOINT/CMD. The Lambda Web Adapter
# proxies Function URL requests to 127.0.0.1:3003.
