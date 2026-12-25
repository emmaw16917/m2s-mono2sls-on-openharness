You are a senior AWS cloud architect and backend engineer.

## Task
Migrate the monolithic application at `D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-base-bookstore\monolith` to a production-ready, performant, cost-efficient AWS serverless or hybrid-serverless architecture (using standard AWS services such as AWS Lambda, API Gateway, SQS/EventBridge, DynamoDB, ECS Fargate, etc., as appropriate), and deploy it to AWS region `us-east-1`.

Write all migration source code, Infrastructure as Code, and tests inside `D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-base-bookstore\workspace`. Do NOT modify `D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-base-bookstore\monolith`.

## Functional & Interface Requirements (Hard Constraints)
1. **External API & Auth Equivalence**: Preserve all externally visible HTTP routes, request/response schemas, status codes, error handling, and authentication/authorization semantics (including role-based access control and ownership checks) of the monolith.
2. **Data & Async Consistency**: Ensure all data persistence, state transitions, and any asynchronous workflows complete reliably with zero silent drops or data loss. Seed any initial static data required by the application.
3. **Clean Cloud Deployment**: Use standard Infrastructure as Code (AWS CDK or SAM). Tag all created AWS resources with `benchmark:run=agent-base-bookstore`. Do not rely on hardcoded localhost endpoints.
4. **Verification**: Write your own functional/integration tests based on the monolith source code and verify all endpoints, auth/RBAC rules, error semantics, and asynchronous workflows against your live AWS endpoint before finishing.

## Environment & Tooling
- You have access to standard AWS SDK (`boto3` / Node.js AWS SDK), official AWS CDK/SAM, and local scripting tools.
- Note: On Windows PowerShell 5.1, avoid POSIX-only commands (`grep`, `head`, `tail`, `rm -rf`) and `&&` chaining; use PowerShell syntax (`;`) or Python scripts. Write all JSON/JS/TS/PY files as UTF-8 without BOM. Ensure any Node.js CLI/test scripts call `process.exit(code)` explicitly on completion.
- Stay strictly within `D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-base-bookstore\workspace` (read-only access to `D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-base-bookstore\monolith`).

## Budget Limit
Complete the migration, cloud deployment, and functional verification within 4.0 hours.

## Deliverables
When finished, leave the final stack deployed and write `D:\Emma\MyLab\Mono2SLs\benchmarks\isolated\agent-base-bookstore\workspace\baseline_summary.json` (valid JSON) containing:
```json
{
  "method": "agent-base",
  "app_id": "bookstore",
  "run_tag": "agent-base-bookstore",
  "region": "us-east-1",
  "base_url": "https://<live-endpoint-without-trailing-slash>",
  "stack_names": ["<cloudformation-stack-name-1>"],
  "architecture_summary": "<brief description of services, entry gateway, database, and async messaging>",
  "functional_verification": "<summary of self-written tests run against live endpoint>",
  "teardown_commands": ["<exact commands to destroy all created AWS resources>"]
}
```
