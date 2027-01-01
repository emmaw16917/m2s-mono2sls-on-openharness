# Bookstore benchmark seed and reset

`catalog.py` generates 384 deterministic titles (12 categories, 48 topics, multiple authors and exact long-tail search terms). Prices and ratings are `Decimal` at the DynamoDB write boundary. Point preparation fills missing seed IDs without replacing existing rows. Runtime fixture accounts are registered/logged in through the public API; no signing secrets or password hashes are built by the fixture scripts.

Native DynamoDB: set `RSI_TABLE_MAP_JSON` to the five logical/physical pairs (e.g. keys `Bookstore-Books`, `Bookstore-Cart`, `Bookstore-Orders`, `Bookstore-Users`, `Bookstore-Bestsellers`). For M-asg the renderer can also read `TablesJson` from the generated CDK outputs matching the same `--base-url`. It verifies the expected key schema and indexes and uses an actual catalog buyer to bind the Users table to the serving target before mutating. Standalone reset is for a deliberately configured, disposable benchmark target. It clears cart/order/bestseller state through `fast_purge_dynamodb_tables` (in-region Lambda with built-in local batch fallback), deletes only temporary A2 accounts, and preserves existing catalog data and stable accounts. Do not run against shared or production tables.

```powershell
python seed_data/reset.py --base-url $env:BASE_URL
# --no-in-region uses the same pipeline helper's local batch path
```

PostgreSQL is an optional **migration target** adapter, not Bookstore's monolith store. Configure `RSI_DATABASE_URL`, `RSI_POSTGRES_TABLES` (the exact mutable tables, comma separated), and optionally `RSI_POSTGRES_SEED_SQL` for schema-specific reseeding. The execution host needs `psql` and the pipeline package. Seed the catalog on PostgreSQL through the target deployment before preparing points. Supply only an isolated benchmark schema; `CASCADE` follows foreign keys. On private 0-NAT RDS, either run the script on the private host (`--postgres-local`) or set `RSI_SSM_INSTANCE_ID`, `RSI_SSM_WORKDIR` and `RSI_SSM_ENV_FILE` for a managed Linux node with SSM endpoints, RDS access and a pre-staged workspace/package. The private host sources its protected env file; no DSN is embedded in the SendCommand payload. External resources are not exercised by the A2 offline check.

`RSI_PING_KEY` / `RSI_API_KEY` can be written as `ping_key` / `api_key` to an explicitly requested `--keys-file` or to the point renderer's per-target handoff file. Native Bookstore does not have those fields. Treat handoff and rendered scenario files as credentials; do not commit them. Use a private directory/ACL on Windows.
