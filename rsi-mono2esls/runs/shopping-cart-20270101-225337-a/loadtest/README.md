# Point preparation

`prepare_point.py` renders the frozen sources into the pipeline's scenario and canary **JSON arrays**. The importable entry is `render_for_point(base_url, label, target_rps, duration_s, ...)` and returns the three absolute output paths plus reset and sizing metadata.

```powershell
python loadtest/prepare_point.py --base-url $env:BASE_URL --label L3 --target-rps 30 --duration 120
```

Output defaults to `loadtest/rendered/{scenarios,canary_specs,keys}_<label>.json`. This directory contains fresh synthetic credentials and should be kept out of version control and retained only as needed. `--pool-size` is an optional **minimum**, not a cap. `--workers`/`RSI_FIXTURE_WORKERS` controls parallel fixture construction. `--auth-mode` and `--envelope-mode` share the oracle adapters.

Before each point, the script runs the configured backend reset, verifies the public catalog, acquires current JWTs and prepares fresh cart fixtures over HTTP. `--skip-reset`, or missing/incompatible DynamoDB credentials/table on an unforced run, can use a pre-seeded HTTP-only deployment. This fallback isolates the new carts but does **not** reset shared aggregates/data; it is not suitable for a forced calibration point. `RSI_FORCE_RESET=1` never skips and fails if reset cannot run. An empty catalog fails early because the source has no public product-create route.

PUT, migrate and checkout fixture counts are computed independently as `ceil(RPS × category weight × duration × 1.2)` (at least one). Checkouts use distinct authenticated carts. Migrations use distinct guest source carts and isolated authenticated recipients in bounded cohorts of eight different SKUs; they never share with checkout or the 64 browse carts. This keeps each `GET /cart` result bounded independently of load duration. Add/register use request-time `{{uuid}}` instead of growing a prebuilt pool. Catalog reads hit the native full-table Scan; a larger dynamic table can affect that source path even with cart partition isolation. Plans do not substitute a different route or hide this cost.

Point reads cover every seeded SKU; business reads and writes combine hot, middle and long-tail selections. There is no native search or refresh endpoint and no 404/401 placeholder traffic. Canary product totals use a separate cold SKU per trigger, outside the main mutation set. The canary pre-reads the total, issues one add, and polls public GET for an increase. The rendered fixture provides the concrete poll path (the seeded SKU is known before the trigger) so pre-read works even though the trigger response also identifies the SKU. This is an inline source side effect eligible for async decoupling, not a monolith background worker.

Offline harness checks (no live AWS or app calls):

```powershell
python -B loadtest/verify_a2_offline.py --monolith-dir <monolith> --out-dir <temp-dir>
```
