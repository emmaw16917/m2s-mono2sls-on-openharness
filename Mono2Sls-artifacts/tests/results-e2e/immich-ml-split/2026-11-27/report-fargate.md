# Immich M1-single on Fargate — report

- Date: 2026-11-27
- Region: us-east-1; Immich v3.4.2
- Workload: same 2,020 assets and 8-way smartSearch/faceDetection batch as the 2026-11-24 three-way report; one warmup + 3 measured runs; ML local in the task.
- Fargate task: 8 vCPU / 16 GB / 50 GiB ephemeral, six containers (server, Postgres, Valkey, ML, harness, plus task metadata); no EC2.

## 1. Results vs the 2026-11-24 variants

| Variant | Topology | Median batch | Cost / 1k assets | Idle / month |
|---|---|---|---|---|
| M-S | server + dedicated ML EC2 | 155.221 s | $0.007335 | $248.2 |
| M1-single (EC2) | one c5.2xlarge | 95.236 s | $0.004453 | $248.2 |
| S-opt | server + ML Lambda | 50.102 s | $0.012619 | $124.1 |
| **M1-single (Fargate)** | one 8 vCPU / 16 GB Fargate task | **75.160 s** | **$0.004119** | **$290.75** |

M1-Fargate batch cost uses the Fargate 8 vCPU/16 GB + 50 GiB ephemeral on-demand rate ($0.39829/h) times the measured batch wall time, matching the per-batch convention of the 3-way report. The actual task cost including image pull, dataset/upload and warmup is `$0.066526` over 601 s; that setup overhead is **not** in the per-1k row.

## 2. Fargate task detail

- task: `arn:aws:ecs:us-east-1:882112174488:task/m2s-e2e-immich-m1-fargate-Cluster-95HzPdLwoD8Q/c4807a1379994fdd977082fe3cd94cba`
- containers: [{"name": "server", "exitCode": 143, "reason": null}, {"name": "ml", "exitCode": 143, "reason": null}, {"name": "harness", "exitCode": 0, "reason": null}, {"name": "database", "exitCode": 0, "reason": null}, {"name": "redis", "exitCode": 0, "reason": null}]
- stopped reason: Essential container in task exited
- measured batch walls: [75.16, 75.16, 75.304]
- units (sum of assets over 3 runs): 6060
- verification: {"assets": 2020, "smart_search": 2020, "asset_faces": 1081, "failed": 0}

## 3. Interpretation

- Fargate median **75.160 s** vs M1-single EC2 **95.236 s** (-21.1%) and S-opt **50.102 s** (+50.0% vs S-opt). S-opt is still the fastest; Fargate sits between S-opt and M1.
- Per-1k batch cost **$0.004119** vs M1-EC2 **$0.004453** (-7.5%) and S-opt **$0.012619**. Fargate is cheaper per batch than both, but its 8 vCPU task is a higher fixed hourly rate.
- **Idle/break-even:** if the Fargate task is kept running 24/7 it costs **$290.75/month**, versus M1-EC2 $248.2 and S-opt $124.1. The extra Fargate idle is offset by its lower per-batch cost at:
  - vs M1-single EC2: **127.4M assets/month**;
  - vs S-opt: **19.6M assets/month**;
  - vs M-S: **13.2M assets/month**.
- If the task is stopped when idle (benchmark/on-demand mode), its idle cost is $0, but every run pays image pull + setup: the actual task cost was **$0.066526** over 601 s for setup + warmup + 3 measured batches. Dividing that by 3 mixes setup/warmup into the batch and is **not** the fair per-batch figure; the fair per-batch row remains **$0.004119/1k**. A one-off batch is more expensive than the amortized row; many batches amortize the setup.
- The Fargate task has no EBS/EFS persistence: Postgres, uploads and results use ephemeral storage for the task lifetime; the harness uploads results to S3 before exit. This is a benchmark topology, not a production Immich deployment.

## 4. Caveats

- Same workload/data/concurrency as the 3-way report; the M1-Fargate dataset is rebuilt in the task (20 smoke + 2,000 COCO = 2,020).
- One task, one AZ, public IP, no inbound; images pulled from GHCR/Docker Hub/public ECR; model downloads included in the task cost but not the per-batch row.
- Fargate and c5.2xlarge are both nominally 8 vCPU/16 GB, but Fargate schedules the task on a shared host of a different CPU generation; the 21% speed difference may therefore include hardware/lack-of-pinning effects, not only topology. This is one task with 3 stable runs, not a same-host CPU benchmark.
- The M1-EC2 numbers are reused from 2026-11-24 (different instance/day); Fargate was run 2026-11-27. The workload/config match, but it is not a same-day controlled A/B.
- Postgres on task-ephemeral storage is unsafe for production; use RDS/EFS for a real deployment.
- No HA/TLS; `AWS` public images; demo-only.

## 5. Conclusion

- **Performance:** Fargate M1 is **75.2 s**, 21.1% faster than M1-EC2 (95.2 s) and 50.0% slower than S-opt (50.1 s). The S-opt Lambda remains the fastest.
- **Cost per batch:** Fargate **$0.004119/1k**, 7.5% cheaper than M1-EC2 ($0.004453) and 67.4% cheaper than S-opt ($0.012619), before idle/setup.
- **24/7 service cost:** Fargate's fixed idle is **$290.75/mo**, higher than M1-EC2 $248.2 and S-opt $124.1. Combining the prior M1-vs-S-opt break-even (~15.2M assets/month) with the Fargate/M1 break-even (~127.4M), the cheapest 24/7 server is S-opt below ~15.2M, M1-EC2 from ~15.2M to ~127.4M, and Fargate only above ~127.4M. Fargate's 24/7 case is therefore latency, not cost; Fargate also overtakes S-opt at ~19.6M on pure pairwise cost, but M1 undercuts both in the middle range.
- **On-demand/batch mode:** if the Fargate task is stopped between runs, idle is $0; the measured task (setup + warmup + 3 batches) cost **$0.0665** for 601 s. That can beat M1's $248/mo idle for occasional batches, but each task pays startup/model/dataset setup and has no persistent Postgres/uploads. This is the only Fargate mode where the cost comparison is clearly favorable at low duty cycle.

## 6. Raw data

- `results-fargate.json`, `fargate/single/run-*/batch.json`, `fargate/single/warmup/batch.json`
- `fargate/fargate-task.json`, `aws/fargate.log`, `teardown-fargate.json`
- Prior 3-way: `../2026-11-24/results-3way.json`.
