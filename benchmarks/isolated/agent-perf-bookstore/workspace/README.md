# Bookstore AWS migration

This workspace contains the offline baseline for a clean deployment in `us-east-1`. AWS has not been contacted. The endpoint, stack IDs, operating metrics and prices charged are unverified. The planned profile is `bookstore-benchmark`. The proposed stack names are `agent-perf-bookstore` and `agent-perf-bookstore-assets`.

## Architecture and source contract

```mermaid
flowchart LR
  Client --> Gateway[API Gateway HTTP API]
  Gateway --> API[ARM64 Lambda API]
  API --> Catalog[Versioned five-book catalog]
  API --> Identity[DynamoDB identity and email keys]
  API --> Cart[DynamoDB cart]
  API --> Orders[DynamoDB orders]
  API --> Jobs[DynamoDB checkout jobs]
  Jobs --> Stream[DynamoDB Streams]
  Stream --> Worker[ARM64 Lambda worker]
  Scheduler[EventBridge Scheduler] --> Worker
  Worker --> Jobs
  Worker --> Cart
  Worker --> Orders
  Worker --> Counters[DynamoDB sharded sales counters]
  API --> Counters
  Stream --> Failures[SQS failure queue]
  Worker --> Failures
```

The API implements the 15 explicit source routes. The source defines JWT access and refresh tokens, case-sensitive emails, bcrypt password hashes, customer ownership, a configurable development bypass and no administrator roles. Production defaults require JWTs and use separate signing keys derived from a Secrets Manager root. The SAM parameters support supplying existing signing keys at deployment if legacy token compatibility is needed. The deploy script uses the generated root by default.

| Route | Methods | Behavior preserved |
| --- | --- | --- |
| `/api/auth/register` | POST | Account creation, credential validation and duplicate email response |
| `/api/auth/login` | POST | Exact email lookup, bcrypt verification and token pair |
| `/api/auth/refresh` | POST | Refresh-token verification and access-token response |
| `/api/auth/me` | GET | Current user profile with timestamps and password omitted |
| `/api/books` | GET | Full list or exact category match |
| `/api/books/:id` | GET | Book detail or 404 |
| `/api/cart` | GET, POST, PUT, DELETE | Customer-scoped reads, replace, quantity upsert and idempotent delete |
| `/api/cart/:bookId` | GET | Customer-scoped item or 404 |
| `/api/orders` | GET, POST | Customer order history and checkout with client-supplied books |
| `/api/bestsellers` | GET | Up to 20 book IDs by sales count and an empty array on read failure |
| `/api/search` | GET | Case-insensitive substring search across title, author and category, with the source result wrapper |

The packaged catalog contains the five exact sample records from the source initializer. The source has no catalog write route. Changing the catalog requires a package release. No persisted account, cart or order export was supplied. This baseline starts those tables empty.

Identity and the unique email claim are committed atomically. Standard checkout puts the order and durable ranking job in the same transaction as the checked-out cart deletes. Larger checkout operations use a pending order and a cart checkpoint. Each chunk advances the checkpoint with its deletions. History exposes the order after cart cleanup. If the client times out after the initial commit, recovery can complete the accepted checkout. A repeated HTTP checkout can still create a separate order, as in the source API.

The worker advances its ranking checkpoint in the same transaction as counter increments. This makes repeated or concurrent deliveries safe. Streams provide the fast path. A one-minute schedule finds jobs overdue by two minutes in the sparse index and resumes them. Jobs expire seven days after completion. Pending jobs have no TTL. Stream failures and scheduler delivery failures go to SQS, and CloudWatch alarms cover failed deliveries, worker errors and stream lag. Use the job table and retained logs to investigate failures before clearing messages. The shipped alarms expose state in CloudWatch.

The original checkout could persist an order before a malformed book key caused the cart delete to fail. This migration returns an error for the malformed key before committing an order. Valid unknown book IDs still work, and nonnumeric quantities still contribute no sales. Cart and order history preserve the source's one-page DynamoDB query behavior. Bestseller ties use a deterministic book-ID order. A Lambda execution environment can serve its previous ranking for up to one second by default. The seeded catalog normally limits the number of counters, but the leaderboard scan grows if clients submit many distinct non-catalog IDs.

## Offline verification

Run these commands from `workspace`.

```powershell
node .\tests\local.js
node .\scripts\benchmark.js --self-test
```

The first command exercises the HTTP contract through Lambda payload format v2 events and an in-memory DynamoDB test double. It checks production and development auth, ownership, error responses, checkout rollback, partial success, recovery and ranking replay. The local bcrypt package was unavailable, so password behavior was exercised with a test double. The test uses bcrypt automatically if the locked dependency is present. JWT signing and verification use Node's crypto primitives locally. The second command exercises open-loop arrival scheduling and generator overload accounting without a network connection.

Both infrastructure templates parsed as JSON. Local checks covered resource references, declared tags, stream filters and script syntax. SAM packaging, CloudFormation validation, API Gateway HTTP behavior, DynamoDB service limits and permissions, live bcrypt behavior, rate limits and performance have yet to be verified in AWS.

## Deployment and measurement after approval

Use the AWS CLI v2, AWS SAM CLI, an approved profile and the confirmed AWS account ID. Prepare the pinned `bcryptjs@2.4.3` in `app/node_modules` from an authorized source. If access to the package registry is also approved, `npm.cmd ci --prefix .\app --omit=dev --ignore-scripts --no-audit --no-fund` installs from the lock. The Lambda Node.js 24 runtime supplies the official DynamoDB SDK client. Packaging and deployment create a dedicated private S3 bucket and use it to upload the SAM artifact.

```powershell
sam validate --template-file .\template.json --lint --region us-east-1
.\scripts\deploy.ps1 -AllowAws -Profile bookstore-benchmark -AccountId '<confirmed-12-digit-account>'
$api = '<BaseUrl printed by deploy.ps1>'
node .\tests\live.js --allow-network --url $api
node .\scripts\benchmark.js --allow-network --url $api --output benchmark-round-1.json
node .\scripts\metrics.js --allow-aws --benchmark benchmark-round-1.json --output metrics-round-1.json
```

The deployment checks the principal's account and checks stack ownership before updating an existing stack. Both stacks and taggable resources carry `benchmark:run=agent-perf-bookstore`. API routes and integrations, Lambda permissions and async invocation config, and individual EventBridge schedules are child resources without independent template tags. Their owning API, Lambda function or schedule group is tagged.

The live contract test performs write operations on isolated test accounts. It checks the async API behavior by polling for a unique book ID in the top 20. The benchmark generates independent arrivals and runs the default sequence of idle, low, medium, high, burst and post-burst phases. The mix uses 65% storefront reads, 20% cart, 6% history, 6% checkout and 3% auth. Use `--phases idle:30@0,low:60@10,medium:60@100,high:60@500,burst:15@1000,postburst:30@10` to set an explicit schedule. Generator backlog appears in `scheduleLagMs`. Requests blocked by its inflight limit count as errors. Review successful completions within each phase and completions during drain in addition to latency percentiles. The generator reports end-to-end latency from the scheduled arrival and HTTP latency from dispatch.

Run the metrics collector after CloudWatch has ingested the latest data and allow at least two minutes for the recovery schedule. It verifies the durable job of every successful benchmark checkout before the seven-day TTL and reports missing or incomplete jobs. The job timestamps are taken just before the initial and final transaction attempts. The cross-host submit-to-counter duration also depends on clock alignment. API polling measures when a client can observe the ranking. CloudWatch supplies minute-level gateway and Lambda latency and capacity metrics, while Lambda REPORT records supply billed milliseconds and cold-start counts. The collector exits nonzero for incomplete checkouts. It does not treat CloudWatch's coarse time windows as request-level measurements.

Use a generator in `us-east-1` for comparable latency. Track generator costs separately. Repeat functional verification after every configuration change. Start with the template's 512 MB for each Lambda and 1,000 ms ranking cache. Compare only after seeing CloudWatch data, with the same phase schedule and a fresh set of fixtures in each round. Report results by phase and track the total four-hour or five-round limit. Update `baseline_summary.json` with the actual AWS outputs and completed verification after the final round.

## Estimated cost and cleanup

These are planning estimates in USD before credits, tax and any remote generator charges. Prices were not checked online. The default benchmark submits about 52,000 requests per round before fixture and verification traffic. For up to five rounds within four hours, allow `$5` for the application stack, test traffic and measurement. A run approaching one million requests is estimated at `$2–$4` in marginal application charges. At 6% successful checkout share, that is about `$0.000033–$0.000067` per checkout, excluding the idle baseline and data transfer outside allowances.

| Component | Planning assumptions |
| --- | --- |
| API Gateway HTTP API | About $1 per million API requests |
| ARM Lambda | About $0.20 per million invocations plus $0.00001333 per GB-second |
| DynamoDB on demand | About $0.625 per million WRUs and $0.125 per million RRUs. Transactions and the job GSI consume additional units |
| Retention | About $0.40 per month for Secrets Manager, $0.30 for three standard alarms, and around $0.10–$0.50 for idle scheduling, recovery, logs and small stored state |
| Standing estimate | About $0.80–$1.20 per month at idle, plus stored data, backups and traffic beyond the small baseline |

Check actual costs with API request counts, ARM billed GB-seconds by function, table and GSI consumed capacity, log ingestion and storage. Divide the phase cost by the number of confirmed successful checkouts. For idle and burst scenarios, include scheduler, secrets, alarms and other costs over the applicable window. Report a cost per checkout only for windows that completed checkouts.

The stacks are designed for deletion together. The teardown command uses the recorded deployment ownership and profile, deletes the application stack, empties its dedicated artifact bucket and deletes the artifact stack.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File ".\scripts\teardown.ps1" -AllowAws -ConfirmDeletion
```
