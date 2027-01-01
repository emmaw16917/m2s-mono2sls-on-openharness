# Airline Track B functional oracle

Run against an **isolated** airline deployment after seeding. No fixtures or expectations come from an outside test suite. The runner requires Python 3.12 and only the standard library.

```powershell
$env:BASE_URL = 'http://127.0.0.1:5000'
python tests/functional/run_tests.py
python tests/functional/run_tests.py --tier L-Sec
python tests/functional/run_tests.py --json-out eval/tmp/airline-result.json --coverage-out eval/tmp/airline-coverage.json
```

Omitting `--tier` runs all three tiers. Omitted report paths are unique files under the system temp directory. Explicit relative paths resolve against the caller's working directory. A failed case (or missing verified 2xx route on a full run) exits nonzero. The coverage report records method, Flask path, auth policy and observed status codes separately from asserted successes.

| Tier | Public HTTP contracts |
| --- | --- |
| L-Core | Scheduled search/detail, reserve/release inventory, registration/login and sanitized identity/user reads, checkout and customer history, payment capture/read/refund, loyalty award/tier boundaries. |
| L-Sec | Anonymous and invalid-token 401 on all nine protected routes; cross-account and non-admin 403; owner/admin successes; denied mutations leave state unchanged. A same-origin 301/308 slash redirect is rechecked with the original method and credentials, not accepted by itself. |
| L-Strict | Malformed inputs, missing and duplicate records, seat bounds and checkout compensation. Missing bookings return 404; flight/payment lookup misses, duplicate registrations and capacity conflicts return 400. The original source has no 409 response or DELETE CRUD endpoint. |

Booking state, capacity and accrued points are observed through existing read-only API calls (up to 60 seconds). Only the existing admin fixture and buyer/customer APIs are used; tests never access a datastore. Start with a fresh seeded test environment and do not run concurrent functional suites against its shared functional flight. For A3 smoke before dedicated seeding, the default functional flight can fall back to the stock `FL001`; the explicit sold-out boundary fixture is present after A2 seeding.

Use `--auth-mode custom_jwt` and `--envelope-mode native` for M-asg. The thin adapters accept `cognito` (normal login broker or explicitly issued test tokens), `api_key` (test `api_key` or `ping_key` from `--keys-file`), and `session` (login cookie and optional `csrf_token`). `RSI_AUTH_LOGIN_PATH`, `RSI_AUTH_REGISTER_PATH`, `RSI_AUTH_TOKEN_LOCATION` and `RSI_API_KEY_HEADER` configure adapter-level differences only. For non-native response wrappers, pass JSON such as `{"objectLocation":"data","listLocation":"data"}` for method-independent extraction; HTTP and domain assertions do not change. These modes require a compatible target and credentials, and have not been live-tested against variants.

**M-asg startup:** use simulated payments (`STRIPE_SECRET_KEY` unset), a shared deployment `JWT_SECRET_KEY`, and keep the simulated payment state in a single application process for functional parity (threads are fine). The source keeps payment/refund maps in process memory. Multiple web workers/instances do not share a payment view. A 400 on a legitimate warmed charge with a different worker is a baseline runtime limitation, not a reason to weaken the oracle.
