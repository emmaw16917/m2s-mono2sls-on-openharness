# Immich ML-only serverless demo — 3-way report

- Date: 2026-11-24
- Region: us-east-1; Immich v3.4.2
- Dataset: 2,020 assets (2,000 COCO val2017 + 20 synthetic smoke); `smart_search` 2,020; `asset_face` 1,081; 0 failed.

## Variants

| Variant | Topology | Median batch | Cost / 1k assets | Idle / month |
|---|---|---|---|---|
| **M-S** | 1 × c5.xlarge server/DB/Valkey + 1 × c5.xlarge ML | 155.2 s | $0.007335 | $248.2 |
| **M1-single** | 1 × c5.2xlarge: server/DB/Valkey/ML all-in-one | 95.2 s | $0.004453 | $248.2 |
| **S-opt** | c5.xlarge server/DB + Lambda ML | 50.1 s | $0.012619 | $124.1 (server) + $0 Lambda |

M-S and M1-single have the same total vCPU/RAM and hourly cost (2 × c5.xlarge vs 1 × c5.2xlarge, both ≈ $0.34/h); the comparison isolates the effect of co-locating ML with the server.

## Batch detail

### M-S

| run | wall_seconds |
|---|---|
| run-1 | 155.221 |
| run-2 | 155.191 |
| run-3 | 160.222 |

### M1-single

| run | wall_seconds | assets |
|---|---|---|
| run-1 | 95.225 | 2020 |
| run-2 | 95.236 | 2020 |
| run-3 | 95.254 | 2020 |

### S-opt

| run | wall_seconds |
|---|---|
| run-1 | 65.089 |
| run-2 | 50.091 |
| run-3 | 50.102 |

## Lambda metrics (S-opt)

- invocations: 12120; warm/cold: 12108/12
- warm p50/p90: 106.5/163.7 ms; init p50/max: 3661.6/4001.5 ms
- max concurrency: 17.0; errors/throttles: 0.0/0.0

## Interpretation

- **M1-single beats M-S** at this workload: 155.2 s → 95.2 s (1.63x faster), and cost/1k drops from $0.007335 to $0.004453 (39% cheaper per batch). M-S and M1-single have the same total vCPU/RAM and hourly cost; the dedicated 4-vCPU ML box is the bottleneck for 8-way inference, while the single 8-vCPU box can give ML more CPU when the server is mostly idle. **The split into a dedicated ML box is not justified at this workload.**
- **S-opt is fastest** (50.1 s) but costs $0.012619/1k assets, 2.83x the single box; its idle is lower by the cost of the ML box ($0.17/h ≈ $124/mo). S-opt is the right choice only for bursty/low-duty-cycle traffic where idle savings dominate.
- **Break-even (S-opt vs M1-single)**: $124.1/mo idle savings ÷ ($0.012619 - $0.004453) per 1k ≈ **15.2M assets/month**.
- Cost/1k includes the fixed server for M-S/S-opt and the whole c5.2xlarge for M1-single. Lambda idle compute is $0; the server still bills.

## Caveats

- M-S and S-opt numbers are reused from the previous same-config run (2,020 assets, same model/version); M1-single was run separately on the current dataset.
- Lambda account memory cap 3,008 MB; peak 2,998 MB with `buffalo_s`; no OOM.
- Function URL `AuthType: NONE`; demo-only.
- Single AZ; no HA/TLS; costs are measurement-window estimates.
