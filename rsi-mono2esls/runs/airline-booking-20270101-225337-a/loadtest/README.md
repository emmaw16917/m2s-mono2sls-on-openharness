# One-point open-loop preparation

```powershell
python loadtest/prepare_point.py --base-url $env:BASE_URL --label L1 --target-rps 40 --duration 180
python -B loadtest/check_contract.py
```

`prepare_point.py` exports `render_for_point(base_url, label, target_rps, duration_s, ...)` and writes `scenarios_<label>.json`, `canary_specs_<label>.json`, and fixture `keys_<label>.json` under `loadtest/rendered` by default. `--pool-size` is a floor for fixture sizing, not a cap. Confirm/cancel and refund pools are sized from rate × mix × duration × 1.2 (with extra variance headroom at small points); registration and new charge IDs use the load generator's dynamic `{{uuid}}` expansion. Auth is refreshed against the target at each preparation. Don't reuse rendered fixtures across points or repeat a one-shot fixture set in independently launched windows. When a burst driver launches multiple windows with the same scenario list, the caller must deliver disjoint transition pools to those windows to preserve one-shot semantics; the current stock burst runner does not do that automatically.

Prefer the native isolated DynamoDB reset. For a different schema, the renderer validates the full read catalog via public APIs, provisions accounts/bookings concurrently where needed, and can accept `--catalog-file`, `--keys-file`, `--auth-mode` and `--envelope-mode`. There is no HTTP route to delete accounts/bookings or populate the flight catalog. Supply a seeded backend and backend-specific reset (`RSI_REMOTE_RESET_CMD`, PostgreSQL, or a supported table map); forced points fail closed without one. `--skip-reset` is intended only for manually prepared/fresh deployments, and is rejected with `RSI_FORCE_RESET=1`.

Canaries run off the main measurement path. Each checkout probe gets a different buyer and charge, and uses a separate flight lane. One probe reads its extracted booking ID, the other baselines the buyer's loyalty points and verifies a positive delta. Both effects are synchronous in this monolith and eligible for later decoupling; neither probe requires an external service. No Stripe traffic is part of this benchmark; see the functional README for the golden deployment's simulated-payment prerequisites.
