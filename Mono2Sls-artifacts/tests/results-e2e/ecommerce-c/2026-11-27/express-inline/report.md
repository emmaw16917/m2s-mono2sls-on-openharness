# Ecommerce C1 settlement A/B — Step Functions Standard vs Express vs inline Lambda

- Date: 2026-11-27
- Region: us-east-1
- Workload: 20 complete order lifecycles + 100 `GET /api/products` requests at 10 workers, one warm-up order + 10 reads before measurement; two runs per variant.
- Test client: EC2 t3.small in us-east-1, same region as the APIs.

## 1. Variants

All three variants share the **same 26 REST API Lambdas**, Cognito user pool, DynamoDB schemas, EventBridge bus, SQS packaging/delivery queues, and asynchronous `OrderCreated` / `PackagingCompleted` flow. Only the post-delivery settlement differs:

| Variant | DeliveryCompleted target | Settlement work |
|---|---|---|
| **Standard** | Step Functions Standard state machine | 3 tasks: capture payment → complete order → publish OrderCompleted |
| **Express** | Step Functions Express state machine | Same 3 tasks, `StateMachineType: EXPRESS` |
| **Inline** | EventBridge → one Settlement Lambda directly | One Lambda does capture + complete + publish; no Step Functions |

The inline rule invokes the `SettlementFunction` directly from EventBridge; the workflow-level retry/history of Step Functions is intentionally absent. The inline stack still contains an unused Standard state machine from the shared C1 template; it had **zero executions** and is not in the measured path.

## 2. Correctness

The full ecommerce e2e suite (34 cases; 3 auth-compatibility cases skipped) passed on all three variants:

| Variant | Passed | Failed | Skipped |
|---|---:|---:|---:|
| Standard | 31 | 0 | 3 |
| Express | 31 | 0 | 3 |
| Inline | 31 | 0 | 3 |

Both performance runs had 0 request errors; SQS DLQs stayed empty.

## 3. Latency

Client-side, same region. `run1 / run2`, ms.

| Metric | Standard | Express | Inline |
|---|---:|---:|---:|
| Product read p50 | 35.3 / 34.9 | 37.4 / 36.2 | 38.5 / 35.7 |
| Product read p99 | 1,046.7 / 139.2 | 1,048.0 / 179.2 | 1,070.4 / 155.3 |
| Order create p50 | 92.0 / 74.4 | 88.1 / 73.7 | 100.5 / 68.7 |
| Packaging visible p50 | 289.9 / 279.1 | 284.4 / 268.2 | 298.3 / 281.4 |
| Delivery visible p50 | ~300 | ~270–290 | ~285–300 |
| Delivery complete p50 | ~50–80 | ~50–75 | ~50–85 |
| **Settlement p50** | **574.4 / 548.6** | **321.0 / 300.0** | **324.6 / 303.5** |
| **Full lifecycle p50** | **1,582.0 / 1,480.9** | **1,300.1 / 1,181.6** | **1,309.9 / 1,222.4** |

Interpretation:

- **Express cuts settlement latency roughly in half** vs Standard: 321/300 ms vs 574/549 ms. The full lifecycle drops from 1,482–1,582 ms to 1,182–1,300 ms (~17–20% lower).
- **Inline and Express are effectively tied on latency.** Express was 1–4% faster in these runs, within run-to-run noise and the 200 ms client polling interval.
- Packaging/delivery visibility is unchanged (~270–300 ms): this A/B only changes how the final settlement is executed.
- The cold p99 on product reads (~1 s) is present in all variants; the APIs use no provisioned concurrency.

Step Functions execution metrics confirm the difference:

| Variant | Executions | Avg execution time | Settlement p50 |
|---|---:|---:|---:|
| Standard | 21 | 478.7 ms | 574 / 549 ms |
| Express | 21 | 203.7 ms | 321 / 300 ms |
| Inline | 0 | - | 325 / 304 ms |

Client settlement latency includes EventBridge delivery and the 200 ms polling cadence; the state machine's own average explains most of the Standard-vs-Express gap.

## 4. Cost

Prices: us-east-1 on-demand; Lambda arm64, API Gateway REST, DynamoDB on-demand, SQS, EventBridge, Step Functions Standard/Express. See `raw/cost.json`.

| Cost item | Standard | Express | Inline |
|---|---:|---:|---:|
| Lambda duration + requests | $0.000294 | $0.000308 | $0.000216 |
| API Gateway | $0.001474 | $0.001425 | $0.001411 |
| DynamoDB | $0.000539 | $0.000538 | $0.000538 |
| SQS | $0.000050 | $0.000050 | $0.000050 |
| EventBridge | $0.000063 | $0.000063 | $0.000063 |
| Step Functions | **$0.001575** | **$0.000025** | **$0** |
| **20-order workload total** | **$0.003996** | **$0.002409** | **$0.002277** |
| **Per 1k orders** | **$0.1998** | **$0.1205** | **$0.1139** |

- **Express is ~40% cheaper than Standard** for this workflow. Standard's 3 state transitions/order cost $0.001575; Express's per-request plus ~204 ms at the 64 MB minimum is only ~$0.000025. The orchestration charge almost disappears.
- **Inline is ~6% cheaper than Express** and uses 466 Lambda invocations vs 512; it has one settlement Lambda per order instead of three task invocations.
- Express's price advantage assumes short executions and no heavy CloudWatch Logs. Express execution logging is not enabled here; enabling it can add CloudWatch ingest cost.
- The cost is dominated by API Gateway and DynamoDB in all three variants; Step Functions Standard is the only variant where orchestration is a first-order line item.

## 5. Conclusions

1. **Use Express if the settlement remains a short 3-step workflow.** It keeps the workflow abstraction/retry model, cuts settlement latency by ~44%, and removes ~39% of the total C1 cost.
2. **Inline is the cheapest and simplest, and is not slower than Express at this scale.** It is a good choice if the settlement is fixed, has no need for workflow-level retries/history, and the team accepts plain Lambda retries/DLQ semantics.
3. Standard is only justified when execution history, long-running waits, or more complex orchestration/compensation are needed. For this 3-task, sub-second settlement it is the wrong tool economically.
4. The remaining C1 latency is not settlement-specific: packaging and delivery visibility each cost ~270–300 ms, and the full lifecycle is ~1.2–1.3 s even with Express/inline. Further gains require changing those asynchronous hops (or the API contract), not just the settlement engine.

## 6. Caveats

- 20 orders per run, two runs; not a high-throughput capacity test.
- Client polling is 200 ms; settlement p50 includes up to one poll interval. The state-machine execution-time metrics are independent and show the same ordering.
- Express execution cost uses the observed 203.7 ms average and the 64 MB minimum billing increment; actual billing is rounded up to 100 ms and may differ slightly.
- Inline still has an unused Standard state machine resource from the shared template; it has zero executions and does not affect latency or measured cost.
- Express has no execution history by default; adding logging for production would add CloudWatch cost and is not included.
- All variants use public API Gateway endpoints and demo credentials; no provisioned concurrency, HA, or production security. All AWS resources were torn down after the run; see `teardown.json`.

## 7. Raw data

- `raw/bench-std.json`, `raw/bench-exp.json`, `raw/bench-inl.json` — run 1
- `raw/bench-std-r2.json`, `raw/bench-exp-r2.json`, `raw/bench-inl-r2.json` — run 2
- `raw/std-metrics.json`, `raw/exp-metrics.json`, `raw/inl-metrics.json` — Lambda/DynamoDB CloudWatch metrics
- `raw/cost.json` — API counts, Step Functions inputs, cost calculation
- `raw/e2e-std.json`, `raw/e2e-exp.json`, `raw/e2e-inl.json` — e2e results
- Code: `demo/ecommerce-event/template.yaml` (Standard), `template-express.yaml`, `template-inline.yaml`, `lambdas/events/settlement/handler.py`
- Run-specific target configs were generated during the run; they are not committed because their stack IDs are no longer live.
