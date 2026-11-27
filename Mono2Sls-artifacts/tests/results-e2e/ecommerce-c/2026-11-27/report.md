# Ecommerce A/B/C — monolith vs sync serverless vs event-driven serverless

- Date: 2026-11-27
- Region: us-east-1
- Workload: 20 complete order lifecycles + 100 `GET /api/products` requests at 10 workers, after one warm-up order and 10 warm-up reads; two full runs.
- Data: the e2e fixture catalog (3 products), 1 user + warehouse + delivery role per run.

Follow-up: `express-inline/report.md` compares the Standard settlement workflow with an Express workflow and an inline-Lambda settlement.

## 1. Variants

| Variant | Deployment | Auth | Order fulfillment |
|---|---|---|---|
| **A. Monolith** | EC2 t3.small, Python 3.11 container, Gunicorn 2 workers × 8 threads; DynamoDB on-demand | native Flask JWT | synchronous inline |
| **B. Sync serverless** | `ecommerce-e0`: 26 API Lambdas, Python 3.12 / arm64 / 512 MB, API Gateway REST, DynamoDB on-demand | Cognito | synchronous inline |
| **C1. Event-driven** | fork of B: same 26 API Lambdas + 3 event Lambdas + EventBridge + 2 SQS queues/DLQs + Step Functions Standard | Cognito | asynchronous: OrderCreated → SQS → warehouse; PackagingCompleted → SQS → delivery; DeliveryCompleted → Step Functions settlement |

Both B and C1 use the same public API paths (`/api/...`) and the same DynamoDB schemas. C1's only intentional semantic change is that the warehouse request, delivery row and payment settlement are eventually consistent rather than inline. It has **no outbox** in this first variant; the API Lambda publishes to EventBridge after the DynamoDB write.

The load generator is an EC2 t3.small in the same VPC/subnet as A; A is reached over its private IP, B/C through API Gateway. The client-to-AWS hop is therefore in-region for all variants.

## 2. Correctness

The official ecommerce e2e suite (34 cases; 3 auth-compatibility cases are intentionally skipped for this app) was run against every variant:

| Variant | Passed | Failed | Skipped | Note |
|---|---|---|---|---|
| A | 31 | 0 | 3 | full pass |
| B | 30 | 1 | 3 | `TC-12` packaging-list was flaky (the same test passed in isolated reruns; no persistent contract failure) |
| C1 | 31 | 0 | 3 | full pass, including `ASYNC-01/02` |

Both performance runs completed with **0 request errors** (A/B/C), and C1's SQS DLQs stayed empty; its Step Functions executions succeeded.

## 3. Latency

Client-side, same-region. `run1 / run2` are the two full runs; the phase breakdown uses run 1. Times are ms unless stated.

| Metric | A monolith | B sync serverless | C1 event-driven |
|---|---|---|---|
| Product read p50 | **26.3 / 29.4** | 36.5 / 36.0 | 36.7 / 39.7 |
| Product read p90 | **68.4 / 89.9** | 83.3 / 174.6 | 84.4 / 257.0 |
| Product read p99 | **196.5 / 139.4** | 832.5 / 1,023.6 | 795.9 / 1,006.8 |
| Order create p50 | **44.4 / 37.4** | 86.7 / 82.1 | 69.5 / 77.5 |
| Packaging visible p50 | 9.0 | 37.5 | **265.2** |
| Packaging complete p50 | 38.3 | 91.9 | 73.3 |
| Delivery visible p50 | 8.7 | 50.6 | **270.5** |
| Delivery complete p50 | 42.4 | 84.9 | 49.1 |
| Settlement p50 | **16.0** | 76.8 | **535.7** |
| Full lifecycle p50 | **210.5 / 188.0** | 552.7 / 499.5 | 1,416.4 / 1,369.5 |

Interpretation:

- **A wins every measured path.** The single Gunicorn service keeps app and data access in one process/box; the synchronous routes complete in tens of ms.
- **B's floor is API Gateway + Lambda + DynamoDB.** Its order create is 86.7 ms and the lifecycle 552.7 ms. The read path is 36.5 ms p50, with cold-start tail at p99 (~0.8–1.0 s).
- **C1's create is faster than B (69.5 vs 86.7 ms)** because it no longer writes the packaging request inline. That advantage is lost immediately: the async warehouse row appears after ~265 ms, and the Step Functions settlement adds ~536 ms; the full lifecycle is **1.42 s**, 2.6× B and 6.7× A.
- The two async hops are the main C1 cost: EventBridge → SQS → consumer for packaging/delivery (~260–270 ms each), and EventBridge → Step Functions (three tasks) for settlement (~530 ms). The benchmark polls at 200 ms, so these figures include up to one poll interval of observation delay.
- C1 and B have essentially identical read latency. Event-driven order fulfillment does not help read-heavy paths.

Lambda function medians (warm, from CloudWatch REPORT lines):

| Function | B | C1 |
|---|---|---|
| OrdersCreate | 57.5 ms (21 inv.) | 46.0 ms (21) |
| PackagingRequestComplete | 56.6 ms (21) | 43.8 ms (21) |
| DeliveryComplete | 59.1 ms (21) | 25.3 ms (21) |
| WarehouseCreate | - | 28.5 ms (21) |
| DeliveryCreate | - | 16.1 ms (21) |
| Settlement | - | 6.9 ms (63; 3 tasks × 21 orders) |

C1 has 529 Lambda invocations vs B's 341 for the same 20-order workload; C1's API Gateway request count was 424 vs B's 341. C1's extra invocations are the two SQS consumers and the three Step Functions tasks per order.

## 4. Cost

Prices: us-east-1 on-demand, arm64 Lambda, API Gateway REST, DynamoDB on-demand, SQS, EventBridge, Step Functions Standard. See `raw/cost.json`.

| Cost item | A monolith | B sync serverless | C1 event-driven |
|---|---:|---:|---:|
| Lambda duration + requests | - | $0.000135 | $0.000183 |
| API Gateway | - | $0.001194 | $0.001484 |
| DynamoDB | $0.000360 | $0.000533 | $0.000539 |
| EC2 + EBS (benchmark duration) | $0.000046 | - | - |
| SQS | - | - | $0.000050 |
| EventBridge | - | - | $0.000063 |
| Step Functions | - | - | $0.001575 |
| **20-order workload total** | **$0.000406** | **$0.001861** | **$0.003894** |
| **Per 1k orders (same mix)** | **$0.0203** | **$0.0930** | **$0.1947** |
| Fixed monthly if kept running | **~$16.78** (t3.small + 20 GiB EBS) | ~$0 compute | ~$0 compute |

Notes:

- A's row is **incremental** cost for the short benchmark; its real cost is dominated by the fixed EC2/EBS monthly charge. B/C have no idle compute charge, but pay per request.
- The workload includes 100 reads (5 per order) and one warm-up order; the per-1k row is an approximate comparison, not a pure order price.
- **C1's Step Functions Standard workflow is ~40% of its cost** ($0.001575 of $0.003894) at this scale. It executes three tasks per order. An Express workflow, or moving this small settlement into the API Lambda, would be materially cheaper and likely faster; that is the next experiment, not a claim about all Step Functions workloads.
- Rough fixed-cost crossover vs A (ignoring A's DynamoDB and availability/HA): B ~180k orders/month, C1 ~86k orders/month. Below that, B/C's zero idle compute wins; above it, a fixed box is cheaper. These are order-of-magnitude estimates, not a capacity model.
- Excluded: CloudWatch Logs/metrics, Cognito Admin API calls, data transfer, AWS free tier, and any HA/backup for A. A is a single-AZ t3.small; B/C are managed services. This is not a same-availability TCO comparison.

## 5. Conclusions

1. **For this workload, the monolith is clearly fastest and cheapest on a marginal basis.** A's full lifecycle p50 is 210 ms vs 553 ms for B and 1,416 ms for C1. Adding API Gateway + Lambda + DynamoDB costs roughly 2.6× lifecycle latency; adding event-driven fulfillment costs roughly 6.7×.
2. **The synchronous serverless migration (B) has a fixed architectural floor.** API Gateway/Lambda/DynamoDB plus cold starts dominate; optimizing Lambda granularity alone will not reach the single-box 210 ms.
3. **C1's async design only speeds up the initial POST /orders** (69.5 vs 86.7 ms), not the business outcome. The warehouse/delivery hand-offs and Step Functions settlement add 0.3–0.5 s each; if the product needs an immediate completed order, C1 is the wrong shape.
4. **C1 is a decoupling/latency-tail experiment, not a latency win.** Its value would be resilience, independent scaling, retry/DLQ isolation, or accepting an async order status contract. Those are not measured here.
5. **Step Functions Standard is expensive for tiny workflows.** At 3 transitions/order it is the largest C1 cost item. If the workflow stays this simple, use an Express workflow or keep settlement in one Lambda.

## 6. Caveats

- A uses native JWT; B/C use Cognito. Public product reads are comparable, but the order-lifecycle auth path differs.
- A runs Gunicorn 2×8 in a Python 3.11 container; B/C use 512 MB arm64 Lambda. A is one instance, no HA; B/C have no provisioned concurrency.
- The load generator is in the same VPC/AZ; A is reached over its private IP, B/C through API Gateway. A still has a loopback/data-locality advantage; that is part of the monolithic architecture, not a measurement bug.
- C1 is asynchronous and therefore has different failure semantics from A/B. It has no outbox in v1; a PutEvents failure after the DynamoDB write is handled only by returning an error to the caller (the order row remains). This is a benchmark variant, not production.
- C1's async timings include the 200 ms client polling interval. The underlying event/queue latency is lower than the observed packaging/settlement figures.
- C1 uses one EventBridge bus, two SQS queues with DLQs, and one Standard Step Functions state machine. No SNS was added; there was no second subscriber that justified it.
- Two runs per variant, 20 orders each; not a high-throughput capacity test. B's e2e suite had one flaky packaging-list case; performance had zero errors.
- All AWS resources were torn down after the run; see `teardown.json` (generated after cleanup).

## 7. Raw data

- `raw/bench-a.json`, `raw/bench-b.json`, `raw/bench-c1.json` — run 1
- `raw/bench-a-r2.json`, `raw/bench-b-r2.json`, `raw/bench-c1-r2.json` — run 2
- `raw/b-metrics.json`, `raw/c1-metrics.json` — Lambda/DynamoDB metrics from CloudWatch
- `raw/a-metrics.json` — A DynamoDB capacity and benchmark duration
- `raw/cost.json` — cost inputs and calculations
- `raw/e2e-a.json`, `raw/e2e-b.json`, `raw/e2e-c1.json` — e2e suite results
- Code: `demo/ecommerce-event/` (C1 template, Lambda handlers, `bench.py`)
- Run-specific target configs were generated during the run; they are not committed because their stack IDs are no longer live.
