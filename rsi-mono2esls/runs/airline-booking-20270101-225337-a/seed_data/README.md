# Airline deterministic benchmark snapshot

`fixtures.py` regenerates the snapshot. It includes 144 distinct departure/arrival/date search terms with a varying number of hits, 786 browse flights, 1,150 total flight rows (including isolated lanes and compatible stock flights), 382 stable bookings, 64 stable loyalty entries, 64 checkout buyers, 64 history readers, 12 auxiliary transition owners, and one test administrator. Workload writes never append orders to the steady history-reader accounts. The catalog manifest lists all browse flight IDs, not just a sample. Flight dates are literal schedule keys, not wall-clock dependent.

This is a **destructive benchmark reset, never a production tool**. Set `RSI_TABLE_MAP_JSON` to the four logical-name → physical-name mappings for an isolated DynamoDB deployment; `RSI_TABLE_MAP_BASE_URL` optionally binds that map to one exact URL. The original `*_TABLE_NAME` environment variables are accepted. Without either, only A3 `baseline_infra/*outputs.json` data whose `AlbUrl` exactly matches the requested URL is used. The physical schemas are checked before writes. No implicit write to the input's `-dev` tables is made.

```powershell
python seed_data/reset.py --base-url $env:BASE_URL --keys-out seed_data/keys.json
```

Restoration reuses `fast_purge_dynamodb_tables`: transient orders, loyalty events and users are purged while stable seed records are preserved. Mutable seat lanes are restored, and healthy read-only catalog rows are not rewritten on every point. Simulated payment data itself is process-local: the script warms explicit valid charge IDs instead of manufacturing missing-payment traffic. It cannot clear a worker's cache via HTTP; use a fresh process when a clean payment cache is required.

For an alternative PostgreSQL implementation, configure `RSI_DATABASE_URL`, explicit **mutable** `RSI_PG_RESET_TABLES` (make sure cascading constraints cannot remove the fixed roster/catalog), and if needed `RSI_SEED_SQL` containing that implementation's fixture load. No relational schema is inferred from the native DynamoDB application. On a private host with `psql` available, run the reset there or use `RSI_SSM_INSTANCE_ID`; the SSM recipient must be an isolated managed instance with the appropriate private connectivity and a protected `RSI_SSM_DB_ENV_FILE` (default `/etc/rsi/benchmark-db.env`) providing `RSI_DATABASE_URL`. The SSM command does not transmit the DSN. Large SQL files should be staged and run on the private host.

`--keys-file` / `RSI_KEYS_FILE` overlays the synthetic roster and `--keys-out` exports the resulting fixture credentials, including any supplied `ping_key`, `api_key`, or other fixture-specific fields. The native airline contracts do not use a tenant key. Treat rendered keys and scenario headers as ephemeral credentials; do not commit or publish them.
