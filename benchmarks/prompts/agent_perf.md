You are a senior AWS cloud architect and performance engineer.

## Task
Migrate the monolithic application at `{{MONOLITH_REPO_PATH}}` to a deployable, high-performance, cost-efficient AWS serverless or hybrid-serverless architecture (you may combine AWS Lambda, API Gateway, SQS/EventBridge, DynamoDB, Aurora/RDS, ECS Fargate, EC2, etc., as appropriate), and deploy it to AWS region `{{AWS_REGION}}`.

Write all migration source code, Infrastructure as Code, tests, and benchmarking scripts inside `{{WORKSPACE_DIR}}`. Do NOT modify `{{MONOLITH_REPO_PATH}}`.

## Functional & Interface Requirements (Hard Constraints)
1. **External API & Auth Equivalence**: Preserve all externally visible HTTP routes, request/response schemas, status codes, error handling, and authentication/authorization semantics (including role-based access control and ownership checks) of the monolith.
2. **Data & Async Consistency**: Ensure all data persistence, state transitions, and any asynchronous workflows complete reliably with zero silent drops or data loss. Seed any initial static data required by the application.
3. **Clean Cloud Deployment**: Use standard Infrastructure as Code (AWS CDK or SAM). Tag all created AWS resources with `benchmark:run={{RUN_TAG}}`. Do not rely on hardcoded localhost endpoints.
4. **Verification**: Write your own functional/integration tests based on the monolith source code and verify all endpoints, auth/RBAC rules, error semantics, and asynchronous workflows against your live AWS endpoint (and re-verify after every optimization round).

## Reference Baseline & Parity Contract (Fair Comparison Boundary)
To ensure an apples-to-apples comparison with the existing monolith baseline, match these non-functional boundaries (do **not** add unrequested HA, CDN, or backup overhead):
- **Single Account, Single Region, Primary-AZ Placement**: Deploy in `{{AWS_REGION}}` with same-region clients/load generators. Multi-AZ subnets are needed only where an AWS service mandates them (e.g., ALB or RDS/Aurora DB Subnet Group); keep AZ-pinned compute, databases, NAT gateways, and workers in a single primary AZ (e.g., `us-east-1a`). **Multi-AZ HA failover replicas, CloudFront/CDN, Edge-optimized API endpoints, disaster recovery, and multi-day automated backups are NOT required.**
- **Fresh Deployment & Pricing Basis**: Deploy fresh with seeded data (no legacy data migration or blue/green cutover). Price all resources using **AWS On-Demand public rates** in `{{AWS_REGION}}` (no Savings Plans, Reserved Instances, or Spot).
- **Security Parity**: Keep authentication/authorization security at least as strong as the monolith (preserve its auth semantics). HTTP without TLS/custom domain is acceptable for direct ALB endpoints; standard regional HTTPS is fine for API Gateway.
- **Reference Monolith Baseline Spec**: {{BASELINE_SPEC_DESC}} Use this specification (and AWS On-Demand public pricing in `{{AWS_REGION}}`) to reason about the monolith's own cost floor and capacity/latency baseline when making architecture tradeoffs (e.g., Lambda vs Fargate vs EC2, DynamoDB vs Aurora/RDS, NAT vs public IPv4 / VPC endpoints).

## Expected Workload Profile
The deployed system will be evaluated under open-loop traffic in `{{AWS_REGION}}` across multiple load levels (idle, low, medium, high steady load up to and beyond single-node monolith capacity, and sudden short-duration traffic bursts):
- **Traffic Pattern**: {{TRAFFIC_PATTERN_DESC}}
- **Evaluation Objectives** (all matter):
  1. **Zero errors & full throughput** under steady high load and sudden bursts.
  2. **Low end-to-end tail latency (p95 / p99)** across all request types (including cold-start impact and asynchronous completion latency).
  3. **Low operating cost per completed business outcome** (e.g., {{OUTCOME_UNIT_DESC}}) across both steady and low-duty-cycle bursty regimes, balancing variable per-request cost against always-on fixed cost. All direct serving resources count toward cost: compute (Lambda GB-s/requests, Fargate vCPU/GB, EC2), entry gateways (API Gateway, ALB/NLB + LCUs), database compute/I/O/RCU/WCU (including any always-on instances or minimum ACU), messaging/polling (SQS, EventBridge, ESM), NAT gateways, public IPv4 addresses, VPC interface endpoints, provisioned concurrency, and always-on sidecars.
  4. **Idle / Low-Duty-Cycle Fixed Floor**: Both steady-state unit cost and 730-hour idle fixed cost are evaluated; prefer architectures that avoid unnecessary always-on floors when they do not pay for themselves.

## Allowed Workflow & Budget
You have full access to standard AWS SDK (Python `boto3` / Node.js AWS SDK), official AWS CDK/SAM, and local scripting tools. You are encouraged to:
1. Analyze the monolith code and design the target architecture;
2. Deploy to AWS and verify functional correctness;
3. Write and run your own benchmarks/load tests against the live endpoint, inspect CloudWatch logs/metrics (latency, cold starts, billed duration, DynamoDB/Lambda/APIGW usage), and iteratively optimize your architecture, code, and configurations (e.g., gateway choice, memory/vCPU sizing, packaging/init trimming, DB indexing/access patterns, async batching, concurrency, or selective containerization).

- Note: On Windows PowerShell 5.1, avoid POSIX-only commands (`grep`, `head`, `tail`, `rm -rf`) and `&&` chaining; use PowerShell syntax (`;`) or Python scripts. Write all JSON/JS/TS/PY files as UTF-8 without BOM. Ensure any Node.js CLI/test scripts call `process.exit(code)` explicitly on completion.
- Stay strictly within `{{WORKSPACE_DIR}}` (read-only access to `{{MONOLITH_REPO_PATH}}`).

**Budget limit**: Stop within {{MAX_WALL_CLOCK_HOURS}} hours (or at most {{MAX_DEPLOY_ROUNDS}} deployment-and-tuning iterations).

## Deliverables
When finished, leave the final stack deployed and write `{{OUTPUT_SUMMARY_PATH}}` (valid JSON) containing:
```json
{
  "method": "agent-perf",
  "app_id": "{{APP_ID}}",
  "run_tag": "{{RUN_TAG}}",
  "region": "{{AWS_REGION}}",
  "base_url": "https://<live-endpoint-without-trailing-slash>",
  "stack_names": ["<cloudformation-stack-name-1>"],
  "architecture_summary": "<brief description of services, entry gateway, database, and async messaging>",
  "optimizations_applied": ["<bullet list of performance/cost tuning iterations applied>"],
  "functional_verification": "<summary of self-written tests run against live endpoint>",
  "teardown_commands": ["<exact commands to destroy all created AWS resources>"]
}
```
