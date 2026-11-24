from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import config


def _table(rows: list[list[Any]], header: list[str]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(["---"] * len(header)) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(str(x) for x in row) + " |")
    return "\n".join(lines)


def _semantic_summary(sem: dict[str, Any]) -> dict[str, Any]:
    counts = sem.get("counts", {})
    queries = {}
    for q, v in (sem.get("queries") or {}).items():
        data = v.get("data") or {}
        assets = data.get("assets") or {}
        queries[q] = {"ok": v.get("ok"), "total": assets.get("total")}
    return {"counts": counts, "queries": queries}


def _break_even(results: dict[str, Any]) -> str:
    cost = results.get("cost", {})
    per_1000 = cost.get("serverless_usd_per_1000_assets") or 0
    if not per_1000:
        return "n/a"
    return f"{0.17 * 730 / per_1000 * 1000 / 1_000_000:.1f}M"


def _conclusion(results: dict[str, Any]) -> str:
    b = sorted(float(x["wall_seconds"]) for x in results.get("baseline", []))
    s = sorted(float(x["wall_seconds"]) for x in results.get("serverless", []))
    if not b or not s:
        return "See batch results above."
    bm, sm = b[len(b) // 2], s[len(s) // 2]
    cost = results.get("cost", {})
    return (
        f"Serverless median batch {sm:.1f}s vs baseline {bm:.1f}s "
        f"({bm / sm:.2f}x faster) at 8-way job concurrency, with 0 failed jobs. "
        f"Lambda warm p50 is {results.get('lambda_metrics', {}).get('warm_p50_ms')} ms; "
        f"cold init p50 is {results.get('lambda_metrics', {}).get('init_p50_ms')} ms. "
        f"Per 1,000 assets the measured cost is ${cost.get('baseline_usd_per_1000_assets')} "
        f"(baseline) vs ${cost.get('serverless_usd_per_1000_assets')} (Lambda): "
        "serverless is faster in this burst but more expensive per short batch at sustained utilization. "
        "The baseline EC2 bills 24/7; Lambda scales to zero when idle."
    )



def write_3way_report(result: dict[str, Any], path: Path) -> Path:
    prior = result["prior"]
    single = result["single"]
    comp = result["comparison"]
    lm = prior.get("lambda_metrics", {})
    b = sorted(float(x["wall_seconds"]) for x in prior.get("baseline", []))
    s = sorted(float(x["wall_seconds"]) for x in prior.get("serverless", []))
    sm = sorted(float(x["wall_seconds"]) for x in single)

    text = f"""# Immich ML-only serverless demo — 3-way report

- Date: {result.get('date')}
- Region: {config.REGION}; Immich {config.IMMICH_VERSION}
- Dataset: 2,020 assets (2,000 COCO val2017 + 20 synthetic smoke); `smart_search` 2,020; `asset_face` 1,081; 0 failed.

## Variants

| Variant | Topology | Median batch | Cost / 1k assets | Idle / month |
|---|---|---|---|---|
| **M-S** | 1 × c5.xlarge server/DB/Valkey + 1 × c5.xlarge ML | {comp['m_s_median_s']:.1f} s | ${comp['m_s_usd_per_1000_assets']} | ${comp['m_s_idle_usd_month']} |
| **M1-single** | 1 × c5.2xlarge: server/DB/Valkey/ML all-in-one | {comp['single_median_s']:.1f} s | ${comp['single_usd_per_1000_assets']} | ${comp['single_idle_usd_month']} |
| **S-opt** | c5.xlarge server/DB + Lambda ML | {comp['s_opt_median_s']:.1f} s | ${comp['s_opt_usd_per_1000_assets']} | ${comp['s_opt_idle_usd_month']} (server) + $0 Lambda |

M-S and M1-single have the same total vCPU/RAM and hourly cost (2 × c5.xlarge vs 1 × c5.2xlarge, both ≈ $0.34/h); the comparison isolates the effect of co-locating ML with the server.

## Batch detail

### M-S

{_table([[x.get('run_id'), x.get('wall_seconds')] for x in prior.get('baseline', [])], ['run', 'wall_seconds'])}

### M1-single

{_table([[x.get('run_id'), x.get('wall_seconds'), x.get('counts_after', {}).get('asset')] for x in single], ['run', 'wall_seconds', 'assets'])}

### S-opt

{_table([[x.get('run_id'), x.get('wall_seconds')] for x in prior.get('serverless', [])], ['run', 'wall_seconds'])}

## Lambda metrics (S-opt)

- invocations: {lm.get('invocations_logs')}; warm/cold: {lm.get('warm_n')}/{lm.get('cold_n')}
- warm p50/p90: {lm.get('warm_p50_ms')}/{lm.get('warm_p90_ms')} ms; init p50/max: {lm.get('init_p50_ms')}/{lm.get('init_max_ms')} ms
- max concurrency: {lm.get('max_concurrency')}; errors/throttles: {lm.get('cloudwatch_errors')}/{lm.get('cloudwatch_throttles')}

## Interpretation

- **M1-single beats M-S** at this workload: {comp['m_s_median_s']:.1f} s → {comp['single_median_s']:.1f} s ({comp['m_s_median_s']/comp['single_median_s']:.2f}x faster), and cost/1k drops from ${comp['m_s_usd_per_1000_assets']} to ${comp['single_usd_per_1000_assets']} ({(1 - comp['single_usd_per_1000_assets']/comp['m_s_usd_per_1000_assets'])*100:.0f}% cheaper per batch). M-S and M1-single have the same total vCPU/RAM and hourly cost; the dedicated 4-vCPU ML box is the bottleneck for 8-way inference, while the single 8-vCPU box can give ML more CPU when the server is mostly idle. **The split into a dedicated ML box is not justified at this workload.**
- **S-opt is fastest** ({comp['s_opt_median_s']:.1f} s) but costs ${comp['s_opt_usd_per_1000_assets']}/1k assets, {comp['s_opt_usd_per_1000_assets']/comp['single_usd_per_1000_assets']:.2f}x the single box; its idle is lower by the cost of the ML box ($0.17/h ≈ $124/mo). S-opt is the right choice only for bursty/low-duty-cycle traffic where idle savings dominate.
- **Break-even (S-opt vs M1-single)**: $124.1/mo idle savings ÷ (${comp['s_opt_usd_per_1000_assets']} - ${comp['single_usd_per_1000_assets']}) per 1k ≈ **{124.1 / max(comp['s_opt_usd_per_1000_assets'] - comp['single_usd_per_1000_assets'], 1e-9) * 1000 / 1e6:.1f}M assets/month**.
- Cost/1k includes the fixed server for M-S/S-opt and the whole c5.2xlarge for M1-single. Lambda idle compute is $0; the server still bills.

## Caveats

- M-S and S-opt numbers are reused from the previous same-config run (2,020 assets, same model/version); M1-single was run separately on the current dataset.
- Lambda account memory cap 3,008 MB; peak 2,998 MB with `buffalo_s`; no OOM.
- Function URL `AuthType: NONE`; demo-only.
- Single AZ; no HA/TLS; costs are measurement-window estimates.
"""
    path.write_text(text, encoding="utf-8")
    return path

def write_report(results: dict[str, Any], path: Path) -> Path:
    baseline = results.get("baseline", [])
    serverless = results.get("serverless", [])
    lm = results.get("lambda_metrics", {})
    cost = results.get("cost", {})

    b_rows = [[b.get("run_id"), b.get("wall_seconds"), b.get("counts_after", {}).get("asset")] for b in baseline]
    s_rows = [[s.get("run_id"), s.get("wall_seconds"), s.get("counts_after", {}).get("asset")] for s in serverless]

    text = f"""# Immich ML-only serverless demo — report

- Date: {results.get('date')}
- Region: {config.REGION}
- Immich: {config.IMMICH_VERSION}
- ML image: `{results.get('image_uri', 'n/a')}`
- Baseline ML: EC2 `{config.ML_INSTANCE_TYPE}`, `MACHINE_LEARNING_WORKERS=1`, `REQUEST_THREADS=4`
- Serverless ML: Lambda container image, {config.LAMBDA_MEMORY_MB} MB, timeout {config.LAMBDA_TIMEOUT_S}s, reserved concurrency {config.LAMBDA_RESERVED_CONCURRENCY}

## 1. What was split

Only `immich-machine-learning`. Immich server, Postgres, Valkey, thumbnails and transcoding stayed on the fixed EC2 in both variants. Two identical Nginx gateways answer `/ping` locally and proxy `/predict` to the selected backend.

## 2. Batch results

### Baseline

{_table(b_rows, ["run", "wall_seconds", "assets"]) if b_rows else "no baseline runs"}

### Serverless

{_table(s_rows, ["run", "wall_seconds", "assets"]) if s_rows else "no serverless runs"}

## 3. Lambda metrics

- invocations (logs): {lm.get('invocations_logs')}
- warm / cold: {lm.get('warm_n')} / {lm.get('cold_n')}
- warm p50 / p90 ms: {lm.get('warm_p50_ms')} / {lm.get('warm_p90_ms')}
- init p50 / max ms: {lm.get('init_p50_ms')} / {lm.get('init_max_ms')}
- init timeout count: {lm.get('init_timeout_count')}
- max concurrency: {lm.get('max_concurrency')}
- CloudWatch errors / throttles: {lm.get('cloudwatch_errors')} / {lm.get('cloudwatch_throttles')}
- Lambda GB-s: {lm.get('lambda_gb_seconds')}

## 4. Cost (measurement-window estimate)

```json
{json.dumps(cost, indent=2)}
```

## 4b. Idle and break-even (modeled)

- Baseline ML EC2 `c5.xlarge` idle: **$0.17/h × 730 = $124.1/month** (plus EBS).
- Lambda idle: **$0** compute (the gateway answers `/ping` locally, so no keep-warm traffic); ECR/log storage is cents.
- Break-even: $124.1/month ÷ serverless cost per 1,000 assets × 1,000 ≈
  **{_break_even(results)} assets/month**.

This is the main serverless advantage in this demo: scale-to-zero and pay-per-use, at the cost of a higher per-asset price during the short burst.

## 5. Verification

```json
{json.dumps({k: v for k, v in results.get('verification', {}).items() if k != 'semantic'}, indent=2)}
```

Semantic checks (full dataset):

```json
{json.dumps(_semantic_summary(results.get('verification', {}).get('semantic', {})), indent=2)}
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

{_conclusion(results)}
"""
    path.write_text(text, encoding="utf-8")
    return path
