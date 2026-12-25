# A2 functional / contract test suite (`WS/tests/functional/`) — Track B self-generated

Generated **independently from the monolith source** (`MONOLITH/routes/*.js`, `middleware/auth.js`,
`utils/*.js`) plus `WS/storage/monolith_profile.json`. No external reference suite was read
(`--no-official-tests`), and nothing here imports a test framework.

This suite is the **golden Oracle**: A4 runs it against the real deployed monolith (`M-asg`) until
100% PASS, after which it is frozen and becomes the *only* functional-equivalence gate for C3 and
every architecture variant (B/C/D/E). A variant that changes any observable behaviour below fails.

## Run

```powershell
# from WS (works against any deployment of the same contract)
node tests/functional/run.cjs --base-url http://<M-asg-alb>:3000
# or
$env:BASE_URL = "https://api.example/stage"; node tests/functional/run.cjs --tier L-Core
node tests/functional/run.cjs --base-url $env:BASE_URL --out storage/functional_report.json
```

* `--base-url` / `BASE_URL` (required) — target under test. Nothing else about the target is assumed.
* `--tier all|L-Core|L-Sec|L-Strict` — subset.
* `--out` — JSON report path (default `WS/storage/functional_report.json`).
* `--fail-fast` — stop after the first failure.
* `T_FUNC_S` (default 60) — the functional gate budget for asynchronous effects; `POLL_INTERVAL_MS` (default 250).
* Exit codes: `0` = 100% PASS **and** 100% endpoint coverage, `2` = contract failure / coverage gap, `3` = harness error.

Requirements: Node >= 18 (built-in `fetch`). No npm install, no jest/mocha/cypress/k6.

## Layout

| file | role |
| --- | --- |
| `run.cjs` | single entry point, CLI, report writer, coverage gate |
| `lib/http.cjs` | thin transport adapter (`BASE_URL`, timeouts, JSON normalisation) |
| `lib/auth.cjs` | thin **auth adapter**: register/login/refresh, hostile token minting (wrong-secret HS256, `alg=none`, malformed) |
| `lib/envelope.cjs` | thin **envelope adapter**: `{error}` shape, leak checks, `pollUntil` (C4-compliant async observation, capped by `T_FUNC`) |
| `lib/fixtures.cjs` | idempotent fixture builder: unique mailboxes, catalog/category/keyword discovery, disjoint id segments, monotonic quantities |
| `lib/runner.cjs` | micro runner: tiers, skip semantics, per-case request trace, 100%-endpoint-coverage proof from `storage/monolith_profile.json` |
| `suites/l-core.cjs` | **L-Core** — 13 business-flow cases (funnel, session lifecycle, catalog/category/detail/search, cart CRUD state machine, checkout, order history, C4 async bestseller materialisation + fan-out) |
| `suites/l-sec.cjs` | **L-Sec** — 11 authentication / horizontal-privilege cases (H7) |
| `suites/l-strict.cjs` | **L-Strict** — 22 source-level contract cases (exact codes, exact error strings, falsy-guard quirks, idempotency, Top-20 slice) |
| `tools/local_verify.py` | A2 self-verification harness: boots the real monolith against the disposable `RSI-A2-Verify-Bookstore-*` tables, imports the seed snapshot, runs the suite, kills the server by exact PID |
| `tools/canary_selfcheck.ps1` + `tools/verify_canary_contract.py` | run the pipeline's own async canary engine against the rendered `trigger_pool` (pool exhaustion / rejected triggers / timeouts / unrendered placeholders) |
| `tools/mix_selfcheck.py` | asserts a rendered point reproduces the frozen 12-category mix exactly |
| `tools/probe_server.py` | 5-line live smoke probe of the transport/auth surface used while writing the contract |

## What the tiers pin

* **L-Core** — the business outcome: one order per checkout, one viewed book per discovery, the
  cart lifecycle `add -> inspect -> update -> remove`, checkout clearing *only* its own tenant's
  lines, and the **async** edge: `POST /api/orders` returns `orderId` before `updateBestSellers()`
  finishes, so completion is proven only by polling the pre-existing public read API
  `GET /api/bestsellers` until the ordered `bookId` surfaces in the Top-20 (within `T_func = 60 s`).
* **L-Sec** — H7: 12 protected routes must answer 401 to anonymous traffic, garbage / foreign-signed /
  `alg=none` / mis-framed tokens; the `x-customer-id` dev-mode bypass must not authenticate; tenant A's
  cart/order rows are invisible and unmutable by tenant B (404, not 200/403 — the monolith scopes by the
  composite key); `refresh` tokens cannot act as `access` tokens and vice versa; empty-state reads are
  200 with `[]` (never a fabricated 404); rejected anonymous writes must not mutate state.
* **L-Strict** — the fine print a refactor is most likely to "fix" away: `400 Email and password are
  required`, `400 Invalid email format` (validated *before* password strength),
  `400 Password must be at least 6 characters long`, `409 User with this email already exists`,
  `401 Invalid email or password` (identical bodies for unknown email and wrong password — no
  enumeration), `400 Refresh token is required` / `401 Invalid or expired refresh token`,
  `404 Book not found`, `200 []` for an unknown category, `400 Missing required query parameter: q`,
  `hits.length === total` and the exact substring filter, `400 Missing required fields: bookId,
  quantity, price` (incl. the falsy-guard: `quantity: 0` is rejected), PUT-without-condition upsert
  semantics, idempotent `DELETE`, `400 Missing or invalid books array`, sparse basket lines stored
  verbatim (no server-side validation beyond the array check), Top-20 descending `salesCount`, and no
  `stack`/`password` leakage in any error body.

## Coverage

`run.cjs` proves coverage mechanically: it records every request each case issues, collapses paths
onto the profile's route templates and requires all **15/15** `monolith_profile.json` endpoints to be
exercised (`endpoint_coverage` block of the JSON report; missing routes => exit code 2).

| method+path | exercised by |
| --- | --- |
| `POST /api/auth/register` | CORE-001, SEC-002, STRICT-001..005 |
| `POST /api/auth/login` | CORE-001/002, SEC-002, STRICT-005/006/022 |
| `POST /api/auth/refresh` | CORE-002, SEC-002/008, STRICT-007 |
| `GET /api/auth/me` | CORE-002, SEC-005/009, STRICT-008 |
| `GET /api/books` | CORE-003, SEC-001/003, STRICT-004(implicit)/022 |
| `GET /api/books/{id}` | CORE-001/005, SEC-001, STRICT-009 |
| `GET /api/cart` | CORE-001/007, SEC-006/010, STRICT-013 |
| `GET /api/cart/{bookId}` | CORE-007/008, SEC-006/011, STRICT-014/016/019 |
| `POST /api/cart` | CORE-001/007/013, SEC-006/011, STRICT-013 |
| `PUT /api/cart` | CORE-007, SEC-006/011, STRICT-014 |
| `DELETE /api/cart` | CORE-007, SEC-006/011, STRICT-015 |
| `GET /api/orders` | CORE-001/008/009, SEC-003/007/010, STRICT-017/018/019 |
| `POST /api/orders` | CORE-008/009/011/012, SEC-007/011, STRICT-017..020 |
| `GET /api/bestsellers` | CORE-010/011/012, SEC-001, STRICT-020 |
| `GET /api/search` | CORE-006, SEC-001, STRICT-011/012 |

## Assumptions the golden run must satisfy (A3/A4 contract)

1. **`AUTH_DEV_MODE=false`** on the monolith baseline — otherwise `SEC-001` legitimately fails (the
   suite refuses to bless a trust path that H7 forbids on the migrated entry).
2. Seed snapshot imported (`python seed_data/reset_seed.py --base-url ... --tables Books,Cart,Orders,Bestsellers`),
   i.e. 256 books / 8 categories. `CORE-003` asserts `>= 10` rows and the fixture builder errors out
   with an explicit "import seed_data/books.json" message if the catalog is the 5-row developer default.
3. The 64 `seed_data/users.json` accounts may or may not exist — the renderer/fixture layer registers
   what is missing (idempotent through `409`).
4. Requests are cheap but not free: the full 46-case run issues ~215 HTTP calls; from outside
   `us-east-1` expect ~8-9 min wall time. **Verified 2026-12-25 (attempt 2): 46/46 PASS, 15/15 endpoint
   coverage, 476.7 s** against the real monolith (`node server.js`) + a us-east-1 DynamoDB, reproducible
   with `python tests/functional/tools/local_verify.py --tier all` (machine-readable report kept at
   `tests/functional/tools/local-report.json`). Run from an in-region hop if A4 needs it faster.
5. The async canary contract is verified with the pipeline's own engine, not by eye:
   `powershell -File tests/functional/tools/canary_selfcheck.ps1` boots the monolith on the disposable
   `RSI-A2-Verify-Bookstore-*` table set, renders one point through `loadtest/prepare_point.py` (fresh
   JWTs + a real `trigger_pool`, one distinct probe fixture per trigger) and runs
   `rsi_mono2esls.aws_ops.async_canary.run_async_canary_probe`. Result: 9/9 + 6/6 triggers accepted,
   0 rejected, 0 timeouts, `pool_capped=false`, ids resolved through the pool only; p50 10.5 s / p95 13.0 s
   out-of-region (RTT-bound, 44 canary HTTP requests) — in-region A4 numbers are expected sub-second and
   always inside `T_func = 60 s`.
6. `python tests/functional/tools/mix_selfcheck.py` proves a rendered point reproduces the frozen mix:
   weight total 1.000000 with per-category absolute deviation 0.0000 for all 12 categories (the load
   driver samples by the per-entry `weight`, so entry counts may exceed variant counts for one-shot
   destructive edges while the realised mix stays exact).

