FROM immich-base
# No pip/apt/network step. Base runtime, source and raw weights are pinned.
COPY immich_ml /usr/src/immich_ml
COPY models /opt/clip-model
COPY LICENSE /opt/clip/IMMICH-LICENSE
COPY pins.json clip_runtime.py clip_app.py hybrid_app.py migration_scope.json scope_rules.py /opt/clip/
ENV PYTHONPATH=/opt/clip:/usr/src \
    MACHINE_LEARNING_CACHE_FOLDER=/tmp/immich-clip \
    MACHINE_LEARNING_MODEL_REVISION=main \
    MACHINE_LEARNING_REQUEST_THREADS=1 \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    HF_HOME=/tmp/hf \
    TRANSFORMERS_CACHE=/tmp/hf \
    CUDA_CACHE_PATH=/tmp/jit/cuda \
    AMD_COMGR_CACHE_DIR=/tmp/jit/comgr \
    NEO_CACHE_DIR=/tmp/jit/neo
USER 10001:10001
WORKDIR /opt/clip
EXPOSE 3003
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s CMD python -c "import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:3003/ping', timeout=2).read() == b'pong'"
CMD ["python", "-m", "uvicorn", "clip_app:app", "--host", "0.0.0.0", "--port", "3003", "--workers", "1"]

