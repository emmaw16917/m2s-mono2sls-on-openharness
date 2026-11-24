FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1

COPY assets/harness/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY immich_demo /app/immich_demo

ENTRYPOINT ["python", "-m", "immich_demo.harness_agent"]
