# Benchmark seed/reset (dedicated test infrastructure only)

`catalog.py` reproduces 384 searchable-description products (8 departments × 8 keywords × 6 variants), 4 oracle products and 96 cold canary products. The monolith has no product-create or search API; reset installs native DynamoDB `DETAIL` rows, and the load generator exercises both full catalog reads and point reads over the entire catalog. It also provides 64 stable unprivileged accounts for valid login load. Set `RSI_SEED_PASSWORD` before first installation to override the benchmark-only default; keep it unchanged for the test table or provision matching static accounts out of band.

On the dedicated baseline table, configure `RSI_TABLE_MAP_JSON` (logical key `shopping-cart-monolith`) or `DYNAMODB_TABLE_NAME`, or use the A3 CDK outputs for the matching `--base-url`. No implicit shared-table name is used. Example:

```powershell
$env:RSI_TABLE_MAP_JSON = '{"shopping-cart-monolith":"my-dedicated-cart-benchmark"}'
python seed_data/reset.py --base-url $env:BASE_URL
```

The reset preserves existing catalog and static profiles and removes cart rows, `TOTAL` counters and dynamically generated benchmark accounts. It uses the pipeline's in-region batched purge when `RSI_RUN_TAG` is set, followed by an exact PK/SK pass with parallel boto3 resource batch writers. It inserts only missing seeds; prices use `Decimal`. `RSI_DYNAMODB_ENDPOINT_URL` selects a local DynamoDB endpoint. Run only with no concurrent traffic to the target table.

For PostgreSQL-backed variants, `RSI_DATABASE_URL` plus comma-separated `RSI_RESET_PG_TABLES` uses the pipeline's `TRUNCATE ... RESTART IDENTITY CASCADE`. Supply only mutable tables; catalog and fixed accounts should live in retained tables. Optional `RSI_PG_SEED_SQL` is a variant-owned fixture script. PostgreSQL is not needed for the native source. For a private no-NAT DB, stage this workspace's `seed_data` and the pipeline Python package on an SSM-managed Linux worker inside the VPC with `psql` and the appropriate network reachability/endpoints. Set `RSI_RESET_SSM_INSTANCE_ID`, `RSI_RESET_SSM_REMOTE_DIR`, and `RSI_RESET_SSM_ENV_FILE` (absolute remote paths). The remote protected env file supplies the DB URL and other options; no DB URL/password is passed as an SSM argument. The orchestrator waits for completion and fails on a non-success result. These integration paths are not exercised by A2 offline validation.

The native app has no tenant keys. For variants, `--keys-file` writes `RSI_TENANT_KEYS_JSON` and optionally `RSI_PING_KEY`/`RSI_API_KEY` as `ping_key`/`api_key` without logging values. Supply those variables to the orchestrator for the handoff even if the DB reset itself is remote.
