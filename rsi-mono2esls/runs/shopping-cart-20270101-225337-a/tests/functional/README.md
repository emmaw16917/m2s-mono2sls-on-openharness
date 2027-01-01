# Shopping Cart Track B oracle

This suite was derived from `app.py`, `models.py`, `auth.py` and `storage/monolith_profile.json`, without external tests. Run after seeding a dedicated test deployment. Python 3.12 standard library only; no SDK, DB driver, JWT signing key or framework is needed by the oracle.

```powershell
$env:BASE_URL = 'http://127.0.0.1:5000'
python tests/functional/run_tests.py --json-out eval/tmp/functional.json --coverage-out eval/tmp/coverage.json
python tests/functional/run_tests.py --tier L-Sec
```

- **L-Core**: catalog/detail/total parity, guest cart create/read/set/delete, migrate/merge, checkout. Observes the cart and the aggregate using bounded polling of existing GET endpoints only (C4; default `T_func=60s`).
- **L-Sec**: protected migrate and checkout reject missing/invalid credentials with 401 or 403 and accept legitimate credentials with 200. An explicit same-origin 301/308 trailing-slash redirect must still end in a denial. Independent users and guest contexts are tested using their own issued credentials and carts. Framework sign-in/register/reset paths are public; the monolith does not implement them.
- **L-Strict**: structured 400/401/404 errors, duplicate username, missing product aggregate, absolute update upsert/default-zero, and scoped guest cookie. The source returns **400** for duplicate username, not 409; there is no HTTP 409 route contract. Framework-generated HEAD/OPTIONS and the empty static resource directory are not business endpoints.

The full runner requires 10/10 actual successful endpoints and H7 checks, besides all case assertions. It reports statuses reached by passing cases, uncovered endpoints and per-tier outcomes. `--tier` filters cases for diagnosis only; omitting it runs the golden gate. Default reports go to the OS temp directory, and explicit relative paths are relative to the working directory. No bytecode is written into the suite on execution.

Native defaults are `--auth-mode custom_jwt --envelope-mode native`. For variants the auth adapter supports `cognito`, `api_key`, `session` and `RSI_AUTH_CONFIG_JSON` keys `loginPath`, `registerPath`, `tokenField`, `idField`, `registerIdField`, `keyField`, `headerName`, `cookieName`. An explicitly configured evaluator-owned `provider` (`module:function`) may provision the test principal through a variant's real IdP and return `headers` plus optional `user_id`. The public register/login routes are still business contracts. `RSI_ENVELOPE_CONFIG_JSON` can specify `listLocation`/`objectLocation` globally or per logical route and an `errorField`; it does not transform business data. Neither adapter weakens status assertions.

A2 establishes source parity and offline harness checks. The deployed M-asg golden run and freeze are A4 responsibilities.
