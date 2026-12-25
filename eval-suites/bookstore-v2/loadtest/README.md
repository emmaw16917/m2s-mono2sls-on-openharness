# `WS/loadtest/` — frozen open-loop scenario templates + per-point renderer

Everything in this directory is **frozen by A2** except `rendered/` (regenerated for every load point).

| file | role |
| --- | --- |
| `scenarios.template.json` | category-tagged open-loop template: 12 business-request categories (weights = `storage/workload_profile.json`), per-category request shapes, fixture requirements, `rate_rps: null` everywhere — **A4 injects the rates** from `storage/calibration_report.json` |
| `prepare_point.py` | V6-OPT-4 standard pre-point renderer (CLI + importable `render_for_point(...)`), writes only into `--out-dir` (default `loadtest/rendered/`) |
| `rendered/` | per-point artifacts: `scenarios_<label>.json`, `canary_specs_<label>.json`, `render_meta_<label>.json` |

## Why a renderer exists

`in_region_loadgen` picks a request spec by weight from a *flat* list, and `async_canary.py` consumes
`trigger_pool[i]` per trigger. A frozen template cannot carry JWTs or one-shot fixtures, so each load
point needs a render step. Doing it here (once, deterministically) instead of in per-run ad-hoc scripts
is what guarantees:

* **no fake traffic** — every rendered request is expected to answer 2xx: fresh JWTs (login/register at
  render time), pre-provisioned cart rows, real `refreshToken` values, seeded ids only;
* **one-shot edges are honoured** — `DELETE /api/cart` gets a *distinct* pre-created cart row per
  planned request; the async canaries get a *distinct* probe `bookId` per trigger (never one static id
  replayed 90 times), each with its own `Authorization` header;
* **weights are exact** — entry weights are normalised so each category's share equals the frozen mix
  (`render_meta_<label>.json` reports `mix.weight_sum`);
* **cache/Scan honesty** — `book_detail` ids are Zipf(1.1)-sampled over all 256 books, `search` terms are
  Zipf-weighted over 140 distinct keywords, so latency reflects a real working set instead of 3 hot keys;
* **pre-flight proof** — a sample of the rendered requests is replayed before the window opens and any
  4xx/5xx/transport offender is reported (`preflight.clean`), so a broken point is caught, not measured.

## CLI

```powershell
# from WS
python loadtest/prepare_point.py --base-url http://<target>:3000 --label L3 --target-rps 40 `
    --duration 60 --pool-size 24 --out-dir loadtest/rendered

# skip the seed snapshot restore (e.g. when bench-sweep already runs --reset-cmd)
python loadtest/prepare_point.py --base-url ... --label BURST --target-rps 60 --duration 60 --skip-reset
```

Flags: `--base-url` (or `BASE_URL`), `--label`, `--target-rps`, `--duration`, `--pool-size`,
`--out-dir` (default `loadtest/rendered`), `--skip-reset`, `--no-preflight`, `--workers`.
Importable: `from loadtest.prepare_point import render_for_point`.
Exit code `1` means the pre-flight found non-2xx rendered traffic.

## A4 wiring (recommended)

```powershell
python -m rsi_mono2esls bench-sweep `
  --ws . --base-url http://<M-asg-alb>:3000 `
  --scenarios loadtest/rendered/scenarios_L3.json `
  --canary-specs loadtest/rendered/canary_specs_L3.json `
  --reset-cmd "python loadtest/prepare_point.py --base-url {base_url_placeholder} --label {label} --target-rps <rps> --duration 60 --skip-reset=false" `
  --asg-name <M-asg> --cw-namespace RSI/Baseline --out-dir eval/masg_probe
```

Use the **rendered** canary file (not `storage/workload_profile.json`) whenever a point measures the
async edge: only the rendered file carries fresh JWTs and a distinct fixture per trigger. The frozen
profile keeps `async_canary_specs` as the *contract* (with a documented template pool).
