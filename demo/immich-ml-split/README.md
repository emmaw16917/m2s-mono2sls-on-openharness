# Immich ML-only serverless demo

Splits **only** Immich's `immich-machine-learning` component out of a fixed deployment and compares three variants:

- **M-S** (baseline): server/Postgres/Valkey on a `c5.xlarge` + `immich-machine-learning` on a second `c5.xlarge` (`WORKERS=1`, `REQUEST_THREADS=4`);
- **M1-single**: one `c5.2xlarge` running server/Postgres/Valkey/ML all-in-one;
- **S-opt** (serverless): server/Postgres/Valkey on a `c5.xlarge`, ML as a Lambda container image behind a Function URL, autoscaling.

M-S and M1-single have the same total 8 vCPU / 16 GB and hourly cost (2 × c5.xlarge vs 1 × c5.2xlarge), so that pair isolates the effect of co-locating ML with the server. Everything else (Immich server, Postgres, Valkey, thumbnails, transcoding) stays at the fixed topology in all variants.

The two tiny Nginx gateways answer `/ping` locally (Immich pings ML every 30 s with a 2 s timeout) and proxy only `/predict`; they are identical in both variants and also provide uniform request/latency logs.

## What this demo is not

- It is **not** a full Immich migration. Only ML inference is split.
- It is **not** a production security setup. The Lambda Function URL is `AuthType: NONE`; use synthetic/public demo images, a short lifetime and reserved concurrency.
- It is **not** a claim that serverless is always cheaper. The report includes the sustained-utilization trade-off.

## Quick start

```powershell
# from the repo root
python demo/immich-ml-split/run_demo.py preflight
python demo/immich-ml-split/run_demo.py infra-up
python demo/immich-ml-split/run_demo.py setup
python demo/immich-ml-split/run_demo.py build-lambda
python demo/immich-ml-split/run_demo.py lambda-up
python demo/immich-ml-split/run_demo.py smoke
python demo/immich-ml-split/run_demo.py dataset
python demo/immich-ml-split/run_demo.py run-baseline --repeats 3
python demo/immich-ml-split/run_demo.py run-serverless --repeats 3
python demo/immich-ml-split/run_demo.py collect
python demo/immich-ml-split/run_demo.py report
# optional third variant (one c5.2xlarge, ML co-located with the server)
python demo/immich-ml-split/run_demo.py single-up
python demo/immich-ml-split/run_demo.py setup-single
python demo/immich-ml-split/run_demo.py dataset-single
python demo/immich-ml-split/run_demo.py run-single --repeats 3
python demo/immich-ml-split/run_demo.py compare3
python demo/immich-ml-split/run_demo.py teardown-single
python demo/immich-ml-split/run_demo.py teardown
```

`all` runs the M-S/S-opt sequence and always attempts teardown; the M1-single steps are separate.

## Requirements

- AWS credentials via the default boto3 chain, region `us-east-1`.
- Local Python 3.11 + `boto3`; no AWS CLI required.
- The Lambda image is built on the server EC2 (Linux), not on Windows.
- Budget: expected $2–5; hard stop $20.

### Account note: Lambda memory cap

This AWS account currently rejects `MemorySize > 3008` with:

```
'MemorySize' value failed to satisfy constraint: Member must have value less than or equal to 3008
```

Normal Lambda supports up to 10,240 MB; 3008 is an **account-level reduced quota** for newer/lower-tier accounts. It is usually not adjustable from the Service Quotas console — open an **Account and billing** support case (or contact your TAM) to raise the Lambda memory quota. The demo uses `LAMBDA_MEMORY_MB = 3008`; if the model set OOMs, the fallbacks are: disable non-essential ML models, or move the ML service to ECS Fargate (no per-function memory cap, but no request-driven scale-to-zero).

## Results

The 2026-11-24 run is committed under
`Mono2Sls-artifacts/tests/results-e2e/immich-ml-split/2026-11-24/`:

- `2026-11-24-immich-3way-report.md` — three-way comparison (main deliverable)
- `2026-11-24-immich-ml-split-report.md` / `report.md` — two-way M-S vs S-opt report
- `results.json` (includes `verification`), `results-3way.json`
- `baseline/run-*`, `serverless/run-*`, `single/run-*` — `batch.json` + `queues.jsonl`
- `aws/` — `lambda-metrics.json`, `ec2-metrics.json`, `cost.json`, raw `lambda.log`
- `manifest.json` (dataset SHA-256 list), `semantic.json`, `admin.json`, `system-config.json`, `upload.json`, `teardown.json`

Headline (2,020 assets, 8-way job concurrency, 0 failed jobs):

| Variant | Median batch | Cost / 1k assets | Idle / month |
|---|---|---|---|
| M-S | 155.2 s | $0.007335 | $248.2 |
| M1-single | 95.2 s | $0.004453 | $248.2 |
| S-opt (Lambda) | 50.1 s | $0.012619 | $124.1 |

Lambda is 3.10× faster than M-S in this burst, but 2.83× the single box's cost per batch; the modeled S-opt vs M1-single break-even is ≈15.2M assets/month. The dedicated ML box is the wrong split at this workload: co-locating ML on the single 8-vCPU box beats it.

Runtime state (credentials, admin password, stack outputs) lives in `D:\tmp\immich-ml-split\` and is not committed.
