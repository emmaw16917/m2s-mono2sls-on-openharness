# Immich ML-only serverless demo — report

- Date: 2026-11-24
- Region: us-east-1
- Immich: v3.4.2
- ML image: `882112174488.dkr.ecr.us-east-1.amazonaws.com/m2s-immich-ml:v1`
- Baseline ML: EC2 `c5.xlarge`, `MACHINE_LEARNING_WORKERS=1`, `REQUEST_THREADS=4`
- Serverless ML: Lambda container image, 3008 MB, timeout 300s, reserved concurrency 25

## 1. What was split

Only `immich-machine-learning`. Immich server, Postgres, Valkey, thumbnails and transcoding stayed on the fixed EC2 in both variants. Two identical Nginx gateways answer `/ping` locally and proxy `/predict` to the selected backend.

## 2. Batch results

### Baseline

| run | wall_seconds | assets |
|---|---|---|
| run-1 | 155.221 | 2020 |
| run-2 | 155.191 | 2020 |
| run-3 | 160.222 | 2020 |

### Serverless

| run | wall_seconds | assets |
|---|---|---|
| run-1 | 65.089 | 2020 |
| run-2 | 50.091 | 2020 |
| run-3 | 50.102 | 2020 |

## 3. Lambda metrics

- invocations (logs): 12120
- warm / cold: 12108 / 12
- warm p50 / p90 ms: 106.5 / 163.7
- init p50 / max ms: 3661.6 / 4001.5
- init timeout count: 0
- max concurrency: 17.0
- CloudWatch errors / throttles: 0.0 / 0.0
- Lambda GB-s: 3974.367

## 4. Cost (measurement-window estimate)

```json
{
  "baseline_ml_usd": 0.022224,
  "server_ec2_usd": 0.054022,
  "lambda_usd": 0.068664,
  "ebs_usd": 0.003482,
  "ecr_usd": 0.000218,
  "total_usd": 0.14861,
  "lambda_gb_seconds": 3974.367,
  "lambda_invocations": 12120.0,
  "baseline_units": 6060,
  "serverless_units": 6060,
  "serverless_predict_requests": 12120,
  "baseline_usd_per_1000_assets": 0.003667,
  "serverless_usd_per_1000_assets": 0.011331,
  "prices": {
    "ec2_c5_xlarge_hourly": 0.17,
    "lambda_gb_s": 1.66667e-05,
    "lambda_request": 2e-07
  }
}
```

## 4b. Idle and break-even (modeled)

- Baseline ML EC2 `c5.xlarge` idle: **$0.17/h × 730 = $124.1/month** (plus EBS).
- Lambda idle: **$0** compute (the gateway answers `/ping` locally, so no keep-warm traffic); ECR/log storage is cents.
- Break-even: $124.1/month ÷ serverless cost per 1,000 assets × 1,000 ≈
  **11.0M assets/month**.

This is the main serverless advantage in this demo: scale-to-zero and pay-per-use, at the cost of a higher per-asset price during the short burst.

## 5. Verification

```json
{
  "assets": 2020,
  "smart_search": 2020,
  "asset_faces": 1081,
  "lambda_max_concurrency": 17.0,
  "lambda_errors": 0.0,
  "lambda_throttles": 0.0,
  "init_timeout_count": 0,
  "failed_jobs": 0
}
```

Semantic checks (full dataset):

```json
{
  "counts": {
    "asset": 2020,
    "smart_search": 2020,
    "asset_face": 1081
  },
  "queries": {
    "person": {
      "ok": true,
      "total": 10
    },
    "dog": {
      "ok": true,
      "total": 10
    },
    "car": {
      "ok": true,
      "total": 10
    }
  }
}
```

## 6. Limitations

- Full dataset is **2,000 COCO val2017 images**; the LFW host was unreachable from the EC2, so there is no LFW subset. Face detection still exercised the real path and produced 1,081 `asset_face` rows.
- The DB contains **2,020 assets**: 2,000 COCO images + 20 synthetic smoke assets. Per-1,000 cost uses 2,020.
- This AWS account's Lambda memory cap is **3,008 MB** (normal max is 10,240). The function peaks at 2,998 MB with `buffalo_s`; no OOM, but headroom is small.
- Single AZ, no HA, no TLS on Immich.
- Function URL `AuthType: NONE`; demo-only, short-lived.
- Costs are measurement-window estimates, not the full AWS bill.
- Cold and warm batches are reported separately; see `serverless/*/batch.json` and `aws/lambda-metrics.json`.

## 7. Raw data

- `results.json` (includes the `verification` section), `results-3way.json`
- `admin.json`, `system-config.json`, `upload.json`, `semantic.json`
- `aws/lambda-metrics.json`, `aws/ec2-metrics.json`, `aws/cost.json`, `aws/lambda.log`
- `manifest.json` (dataset manifest and SHA-256 list)
- `baseline/*/batch.json`, `baseline/*/queues.jsonl`
- `serverless/*/batch.json`, `serverless/*/queues.jsonl`
- `single/*/batch.json`, `single/*/queues.jsonl`, `teardown.json`

## 8. Conclusion

Serverless median batch 50.1s vs baseline 155.2s (3.10x faster) at 8-way job concurrency, with 0 failed jobs. Lambda warm p50 is 106.5 ms; cold init p50 is 3661.6 ms. Per 1,000 assets the measured cost is $0.003667 (baseline) vs $0.011331 (Lambda): serverless is faster in this burst but more expensive per short batch at sustained utilization. The baseline EC2 bills 24/7; Lambda scales to zero when idle.
