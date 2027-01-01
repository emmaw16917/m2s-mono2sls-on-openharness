# Bookstore Track B functional contracts

Source: `storage/monolith_profile.json` plus the mounted Express routers in `server.js`, `routes/`, and the order-to-bestseller code in `utils/bestsellers.js`. There are 15 explicit business endpoints (3 access-token-exempt and 12 protected). Express's implied `HEAD` and global CORS preflights are not separate business contracts. No external suite is used.

```powershell
$env:BASE_URL = 'http://127.0.0.1:3000'
python tests/functional/run_tests.py
python tests/functional/run_tests.py --level L-Sec --json-out local-report.json --coverage-out local-coverage.json
```

Use a **dedicated test** target in production auth mode (`AUTH_DEV_MODE=false`) with the seeded catalog and at least one free slot in the bestseller ranking (run point preparation after reset). It creates temporary accounts, carts and orders; re-run after reset if the shared Top-20 is close to saturation. No direct datastore reads, writes, or lookups are used in the suite. Output defaults to the OS temporary directory and explicitly supplied relative paths are relative to the caller's current working directory.

- **L-Core**: anonymous signup/login/refresh with real tokens; identity; browse/detail/category; case-insensitive search by title, author and category; cart create/read/update/delete; checkout, owner history, removal of just the purchased line; poll the public bestseller read API for the exact previously unranked title, up to `T_func=60s` by default.
- **L-Sec**: all protected methods deny anonymous access, including after same-route slash normalization; valid credentials work; two real buyers have isolated cart and order state. Common framework public login/register/reset views are excluded from anonymous-denial checks.
- **L-Strict**: HTTP 400/401/404/409 and nonempty structured errors without matching English messages; default account name, idempotent absent-line deletion, empty search and ranking shape.

`--auth-mode` adapts credential transport (`custom_jwt`, Cognito bearer, per-identity `api_key`, or `session` cookies). Alternate targets still need Bookstore's equivalent business operations and separate identities. `--envelope-mode configured` reads `RSI_ENVELOPE_JSON` (example: `{"listLocation":"data.items","objectLocation":"data","errorLocation":"problem.detail"}`); a literal JSON mapping may also be passed instead of `configured`. The runner uses no third-party framework. A4 must validate the default all-level run against the real M-asg before freezing this suite. `loadtest/verify_offline.py` validates the harness over loopback and does not replace that deployment gate.
