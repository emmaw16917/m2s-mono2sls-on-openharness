# Ecommerce in us-east-1

The live URL and teardown commands are in baseline_summary.json. The original source tree was only read. The deployment uses a regional public Lambda Function URL, one on-demand 1536 MiB ARM64 Python 3.12 function and five on-demand DynamoDB tables. AWS manages AZ placement. No provisioned concurrency, separate HTTP gateway, VPC, NAT, queue, worker, backup policy or CDN is configured.

## Reproduction

Use Python 3.12 and an authenticated AWS CLI in this workspace and account. The private artifact bucket name includes the account ID. For a fresh deployment after teardown run `python deps.py` and `python deploy.py --fresh`. For updates run `python deploy.py` to retain the generated signing secret. The script generates template.json, uploads the zip under its content hash, uses CloudFormation's SAM transform, and seeds the accounts. The bucket is bootstrapped and tagged separately by deploy.py. The runtime supplies boto3. The static product seed in catalog.json uses the original sample values with stable generated IDs and dates. Changing it requires redeployment.

Run `python verify.py` against url.txt or use the following PowerShell commands for in-region verification and load generation.

```powershell
python -c "from deploy import *; invoke(dict(verify=True,url=Path('url.txt').read_text()),'verified.json')"
python race_test.py
python benchmark.py 20 8 low.json
python benchmark.py 180 15 high.json
python benchmark.py 400 5 burst.json
python metrics.py 12
```

For the steady pair run `python benchmark.py 120 35 steady-a.json` and the same command with steady-b.json concurrently. Setup, verification and load generation use signed Lambda invocations. The Function URL always supplies requestContext, routing public calls through Flask. Tests create real records and leave them in the benchmark stack. Use only synthetic card data. As required for parity, sample credentials, registration with caller-selected roles, and unauthenticated simulated payment operations remain available. This is a benchmark environment.

## Consistency

storage.py memoizes strong point reads for one request, stages writes and applies revision checks. A single write uses a conditional API call. Multi-record transitions include conditions on read dependencies and commit atomically before the HTTP response. Conflicts cause bounded retries of the request. Email lookup records enforce uniqueness. Each package embeds its sorted product list. Sparse indexes select pending work, and a user index lists orders newest first. Index reads can lag committed point reads. The original service calls are synchronous. There is no queued completion delay. A simulated payment independently cancelled before capture can still be refused by the provider. The original delivery response is preserved and the refusal is logged. The API has no client idempotency key, so submitting a fresh POST after losing its response can duplicate an order.

## Results

The two deployments used the same memory and CPU configuration. The first passed 146 HTTP checks. first.json used a higher login fraction and no cancellations. The second restored decimal serialization for catalog values, precompiled Python modules and deferred SDK loading. CloudWatch maximum observed initialization fell from 1274 to 386 ms in the sampled windows. Deferred work can appear in first database call duration. These were different traffic samples.

Final results use open-loop scheduled jobs with latency in ms from scheduled start, including dispatch delays. Every 40 jobs comprise 35 catalog reads, one login, three fulfilled orders and one cancellation. These generate 71 HTTP calls including updates, status and payment checks. Each checkout includes preauthorization through confirmed settlement. The setup calls are excluded.

| Run | Jobs/s target | Seconds | Jobs | Settled | Browse p95 / p99 | Checkout p95 / p99 |
|---|---:|---:|---:|---:|---:|---:|
| Low | 20 | 8 | 160 | 12 | 26 / 44 | 720 / 720 |
| High | 180 | 15 | 2700 | 203 | 85 / 219 | 807 / 1517 |
| Burst | 400 | 5 | 2000 | 150 | 379 / 447 | 816 / 1303 |
| Steady A | 120 | 35 | 4200 | 315 | 22 / 40 | 369 / 422 |
| Steady B | 120 | 35 | 4200 | 315 | 21 / 31 | 344 / 402 |

All five samples reported zero errors. The paired steady run targeted 426 HTTP calls/s combined. The burst targeted 710 calls/s and drained in 5.36 seconds including the scheduled interval. Single-generator CPU, connection setup and queuing can affect these measurements. The tests do not establish sustained maximum capacity. metrics.json contains CloudWatch REPORT aggregates in UTC, excluding durations over 5 seconds to omit load drivers. The 14:20 minute included the steady pair and a few other calls, averaging 12.79 billed ms with function duration p95/p99 of 36/103 ms.

## On-demand cost model

At 730 hours, the reference m7g.large at $0.0816/h and ALB at $0.0225/h cost about $75.99 before EBS, LCUs, database, logs and IPs. Two public IPv4 addresses add $7.30 if internet-facing. The reference has 1.4 vCPU at its 70% scaling target. Password hashing competes with API processing on that CPU budget. The monolith was not load-tested here.

The new compute and ingress fixed floor is $0. Stored tables, indexes, deployment artifacts and one-day logs still incur usage charges. Assuming 12.79 ms billed, 1.5 GiB at $0.0000133334 per GB-second plus $0.20 per million requests costs about $0.456 per million calls or $10.79 per million settled outcomes at 71 calls per three settlements. This excludes load drivers. At sustained volume the reference fixed compute plus ALB alone equates to roughly 167 million such calls/month before scaling and variable charges. DynamoDB Standard adds $0.625 per million write units and $0.125 per million read units. Count transactional units twice, index writes and item-size rounding. For example, 30 write and 18 read units per settlement add $21 per million settlements. This is illustrative, not measured consumption. Add CloudWatch ingestion, retention, storage, and any billable transfer for actual payload sizes. Free tiers and discounts are excluded.

[EC2 price reference](https://infrarabbit.com/prices/vps/aws-ec2/m7g.large-us-east-1) · [ALB](https://aws.amazon.com/elasticloadbalancing/pricing/) · [IPv4](https://aws.amazon.com/vpc/pricing/) · [Lambda](https://aws.amazon.com/lambda/pricing/) · [DynamoDB](https://aws.amazon.com/dynamodb/pricing/)
