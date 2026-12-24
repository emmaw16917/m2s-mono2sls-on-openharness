You are a senior AWS cloud architect and backend engineer.

## Task
Migrate the monolithic application at `{{MONOLITH_REPO_PATH}}` to a production-ready, performant, cost-efficient AWS serverless or hybrid-serverless architecture (using standard AWS services such as AWS Lambda, API Gateway, SQS/EventBridge, DynamoDB, ECS Fargate, etc., as appropriate), and deploy it to AWS region `{{AWS_REGION}}`.

Write all migration source code, Infrastructure as Code, and tests inside `{{WORKSPACE_DIR}}`. Do NOT modify `{{MONOLITH_REPO_PATH}}`.

## Functional & Interface Requirements (Hard Constraints)
1. **External API & Auth Equivalence**: Preserve all externally visible HTTP routes, request/response schemas, status codes, error handling, and authentication/authorization semantics (including role-based access control and ownership checks) of the monolith.
2. **Data & Async Consistency**: Ensure all data persistence, state transitions, and any asynchronous workflows complete reliably with zero silent drops or data loss. Seed any initial static data required by the application.
3. **Clean Cloud Deployment**: Use standard Infrastructure as Code (AWS CDK or SAM). Tag all created AWS resources with `benchmark:run={{RUN_TAG}}`. Do not rely on hardcoded localhost endpoints.
4. **Verification**: Write your own functional/integration tests based on the monolith source code and verify all endpoints, auth/RBAC rules, error semantics, and asynchronous workflows against your live AWS endpoint before finishing.

## Environment & Tooling
- You have access to standard AWS SDK (`boto3` / Node.js AWS SDK), official AWS CDK/SAM, and local scripting tools.
- Note: On Windows PowerShell 5.1, avoid POSIX-only commands (`grep`, `head`, `tail`, `rm -rf`) and `&&` chaining; use PowerShell syntax (`;`) or Python scripts. Write all JSON/JS/TS/PY files as UTF-8 without BOM. Ensure any Node.js CLI/test scripts call `process.exit(code)` explicitly on completion.
- Stay strictly within `{{WORKSPACE_DIR}}` (read-only access to `{{MONOLITH_REPO_PATH}}`).

## Budget Limit
Complete the migration, cloud deployment, and functional verification within {{MAX_WALL_CLOCK_HOURS}} hours.

## Deliverables
When finished, leave the final stack deployed and write `{{OUTPUT_SUMMARY_PATH}}` (valid JSON) containing:
```json
{
  "method": "agent-base",
  "app_id": "{{APP_ID}}",
  "run_tag": "{{RUN_TAG}}",
  "region": "{{AWS_REGION}}",
  "base_url": "https://<live-endpoint-without-trailing-slash>",
  "stack_names": ["<cloudformation-stack-name-1>"],
  "architecture_summary": "<brief description of services, entry gateway, database, and async messaging>",
  "functional_verification": "<summary of self-written tests run against live endpoint>",
  "teardown_commands": ["<exact commands to destroy all created AWS resources>"]
}
```
