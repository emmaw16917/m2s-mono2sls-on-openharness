#!/usr/bin/env python3
"""A2 standardized pre-point renderer (V6-OPT-4) for the Bookstore workload.

One command prepares EVERYTHING a single open-loop load point needs, so A4 / D / E never hand-roll
per-point fixtures:

    python loadtest/prepare_point.py --base-url http://<target> --label L3 --target-rps 40 \
        --duration 60 [--pool-size 24] [--out-dir loadtest/rendered] [--skip-reset]

Steps, in order:
  1. snapshot restore (unless --skip-reset) by invoking seed_data/reset_seed.py
  2. mint a FRESH JWT per fixture shopper (login, register-on-miss) - no expired/static tokens
  3. pre-provision the stateful fixtures so no category degenerates into empty 404/401 traffic:
     cart lines for cart_inspect / cart_update, and one dedicated cart row per planned cart_remove
     request (one-shot destructive edge => never replayed against a single id)
  4. render <out-dir>/scenarios_<label>.json : flat open-loop request list tagged with `category_id`,
     entry weights reproducing the frozen storage/workload_profile.json mix exactly (the absolute
     rates are A4's job, injected from calibration_report.json)
  5. render <out-dir>/canary_specs_<label>.json : AsyncCanarySpec list with a REAL trigger_pool -
     one distinct probe bookId + fresh Authorization headers per trigger, cap = len(trigger_pool)
  6. pre-flight: replay a sample of the rendered requests and report their status distribution, so a
     mis-rendered point is caught before it pollutes a calibration window

Importable API: ``render_for_point(base_url, label, target_rps, duration, ...)``.
Nothing is ever written into the frozen ``loadtest/`` directory itself: ``--out-dir`` defaults to
``loadtest/rendered/``. Python standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
WS = HERE.parent
PROFILE_PATH = WS / "storage" / "workload_profile.json"
SEED_DIR = WS / "seed_data"
DEFAULT_OUT = HERE / "rendered"

CART_SEGMENT_END = 80          # books.json ids used by the cart categories
CHECKOUT_SEGMENT = (80, 200)   # disjoint id window for checkout payloads
MAX_CANARY_FIXTURES = 600
MAX_CART_FIXTURES = 2000


# --------------------------------------------------------------------------- tiny http helper
def http_call(base: str, method: str, path: str, headers: dict[str, str] | None = None,
              body: Any = None, timeout: float = 25.0) -> tuple[int, Any, str]:
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(base.rstrip("/") + path, data=data, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, _try_json(raw), raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        return exc.code, _try_json(raw), raw
    except Exception as exc:  # noqa: BLE001
        return 0, None, str(exc)


def _try_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


# --------------------------------------------------------------------------- fixtures
def mint_sessions(base: str, users: list[dict], pool_size: int, *, workers: int = 12) -> list[dict]:
    """Fresh access+refresh token pair per shopper (register on miss so a point never 401s)."""
    chosen = users[: max(4, min(pool_size, len(users)))]

    def one(u: dict) -> dict | None:
        st, js, _raw = http_call(base, "POST", "/api/auth/login",
                                 body={"email": u["email"], "password": u["password"]})
        if st != 200 or not (js or {}).get("accessToken"):
            st, js, _raw = http_call(base, "POST", "/api/auth/register",
                                     body={"email": u["email"], "password": u["password"], "name": u["name"]})
            if st not in (200, 201):
                return None
            js = js or {}
        js = js or {}
        return {
            "email": u["email"],
            "password": u["password"],
            "userId": (js.get("user") or {}).get("userId"),
            "accessToken": js.get("accessToken"),
            "refreshToken": js.get("refreshToken"),
        }

    with ThreadPoolExecutor(max_workers=workers) as pool:
        sessions = [s for s in pool.map(one, chosen) if s and s.get("accessToken")]
    if len(sessions) < 2:
        raise RuntimeError(f"could not mint usable JWT sessions (got {len(sessions)}); is the target healthy?")
    return sessions


def provision_carts(base: str, sessions: list[dict], cart_ids: list[str], plan: dict[str, int],
                    *, workers: int = 16) -> dict[str, Any]:
    """Pre-create the cart rows consumed by cart_inspect / cart_update / cart_remove.

    Windows are disjoint per kind so the destructive `remove` fixtures cannot erase the rows that
    `inspect` / `update` are supposed to hit.
    """
    kinds = ("inspect", "update", "remove")
    rows: dict[str, list[dict]] = {k: [] for k in kinds}
    n_ids = len(cart_ids)
    per = max(1, n_ids // 3)
    windows = {"inspect": (0, per), "update": (per, 2 * per), "remove": (2 * per, n_ids)}

    jobs: list[tuple[dict, str, int]] = []
    for kind in kinds:
        lo, hi = windows[kind]
        window = cart_ids[lo:hi] or cart_ids
        for i in range(plan.get(kind, 0)):
            sess = sessions[i % len(sessions)]
            book = window[i % len(window)]
            rows[kind].append({"email": sess["email"], "bookId": book, "userId": sess["userId"]})
            jobs.append((sess, book, 1 + (i % 4)))

    def put(job: tuple[dict, str, int]) -> int:
        sess, book, qty = job
        st, _js, _raw = http_call(base, "POST", "/api/cart", bearer(sess["accessToken"]),
                                  body={"bookId": book, "quantity": qty, "price": 19.99})
        return st

    with ThreadPoolExecutor(max_workers=workers) as pool:
        statuses = list(pool.map(put, jobs))
    return {
        **rows,
        "provisioned": len(jobs),
        "failed": sum(1 for s in statuses if s not in (200, 201)),
        "by_session_email": {s["email"]: s for s in sessions},
    }


# --------------------------------------------------------------------------- scenario renderer
def render_scenarios(profile: dict, sessions: list[dict], carts: dict, books: list[dict],
                     search_terms: list[dict], target_rps: float, duration_s: float,
                     rng: random.Random) -> tuple[list[dict], dict[str, Any]]:
    """Frozen category mix -> concrete, individually 200-class request specs with exact weights."""
    cats = {c["category_id"]: c for c in profile["categories"]}
    total_weight = sum(c["weight"] for c in profile["categories"]) or 1.0
    planned_total = max(1.0, target_rps * duration_s)

    catalog_ids = [b["id"] for b in books]
    price_of = {b["id"]: b["price"] for b in books}
    seen_cats: list[str] = []
    for b in books:
        if b["category"] not in seen_cats:
            seen_cats.append(b["category"])

    def planned(cat_id: str) -> int:
        return max(1, int(round(planned_total * cats[cat_id]["weight"] / total_weight)))

    by_email = {s["email"]: s for s in sessions}
    scenarios: list[dict] = []
    notes: dict[str, Any] = {}

    def emit(cat_id: str, method: str, path: str, sess: dict, body: Any = None,
             headers: dict[str, str] | None = None) -> None:
        scenarios.append({
            "category_id": cat_id,
            "method": method,
            "path": path,
            "headers": dict(headers if headers is not None else bearer(sess["accessToken"])),
            "body": body,
            "timeout_s": 20.0,
            "weight": 1.0,
        })

    simple_paths = {"catalog_browse": "/api/books", "orders_history": "/api/orders",
                    "bestsellers_view": "/api/bestsellers", "cart_inspect": "/api/cart"}

    for cat_id, variants in (("catalog_browse", 4), ("orders_history", 10), ("bestsellers_view", 4),
                             ("cart_inspect", 12)):
        if cat_id not in cats:
            continue
        n = min(variants, planned(cat_id))
        for i in range(n):
            sess = sessions[i % len(sessions)]
            if cat_id == "cart_inspect" and i % 2 == 1 and carts.get("inspect"):
                row = carts["inspect"][(i // 2) % len(carts["inspect"])]
                emit(cat_id, "GET", f"/api/cart/{row['bookId']}", by_email[row["email"]])
            else:
                emit(cat_id, "GET", simple_paths[cat_id], sess)
        notes[cat_id] = {"planned_requests": planned(cat_id), "rendered_variants": n}

    if "category_browse" in cats:
        n = min(8, planned("category_browse"))
        picks = [seen_cats[(i * 3) % len(seen_cats)] for i in range(n)]
        for i, category in enumerate(picks):
            emit("category_browse", "GET", f"/api/books?category={urllib.parse.quote(category)}",
                 sessions[i % len(sessions)])
        notes["category_browse"] = {"planned_requests": planned("category_browse"), "rendered_variants": n,
                                    "categories": sorted(set(picks))}

    if "book_detail" in cats:
        n = min(len(catalog_ids), planned("book_detail"))
        ids = zipf_sample(catalog_ids, n, rng)
        for i, bid in enumerate(ids):
            emit("book_detail", "GET", f"/api/books/{bid}", sessions[i % len(sessions)])
        notes["book_detail"] = {"planned_requests": planned("book_detail"), "rendered_variants": n,
                                "distinct_ids": len(set(ids))}

    if "search_discovery" in cats:
        n = min(len(search_terms), planned("search_discovery"))
        weights = [t["weight"] for t in search_terms]
        picked, seen_terms = rng.choices(search_terms, weights=weights, k=n * 2), []
        for term in picked:
            if term["q"] in seen_terms:
                continue
            seen_terms.append(term["q"])
            if len(seen_terms) >= n:
                break
        for i, q in enumerate(seen_terms):
            emit("search_discovery", "GET", f"/api/search?q={urllib.parse.quote(q)}", sessions[i % len(sessions)])
        notes["search_discovery"] = {"planned_requests": planned("search_discovery"),
                                     "rendered_variants": len(seen_terms), "distinct_terms": len(seen_terms)}

    if "cart_add" in cats:
        n = min(20, planned("cart_add"))
        seg = catalog_ids[:CART_SEGMENT_END]
        for i in range(n):
            book = seg[(i * 7 + 3) % len(seg)]
            emit("cart_add", "POST", "/api/cart", sessions[i % len(sessions)],
                 {"bookId": book, "quantity": 1 + (i % 5), "price": round(price_of.get(book, 25.0), 2)})
        notes["cart_add"] = {"planned_requests": planned("cart_add"), "rendered_variants": n}

    for cat_id, method in (("cart_update", "PUT"), ("cart_remove", "DELETE")):
        if cat_id not in cats:
            continue
        kind = cat_id.split("_")[1]
        rows = carts.get(kind) or []
        n = max(1, min(len(rows), planned(cat_id)))
        for i in range(n):
            row = rows[i]
            emit(cat_id, method, "/api/cart", by_email[row["email"]],
                 {"bookId": row["bookId"], **({"quantity": 2 + i} if method == "PUT" else {})})
        notes[cat_id] = {"planned_requests": planned(cat_id), "rendered_variants": n,
                         "pre_provisioned_rows": len(rows), "one_shot": method == "DELETE",
                         "capped": planned(cat_id) > len(rows)}

    if "checkout" in cats:
        n = min(24, planned("checkout"))
        seg = catalog_ids[CHECKOUT_SEGMENT[0]:CHECKOUT_SEGMENT[1]] or catalog_ids
        lines_total = 0
        for i in range(n):
            lines = 1 + (i % 3)
            chosen = [seg[(i * 5 + k) % len(seg)] for k in range(lines)]
            lines_total += lines
            emit("checkout", "POST", "/api/orders", sessions[i % len(sessions)],
                 {"books": [{"bookId": b, "price": round(price_of.get(b, 25.0), 2), "quantity": 1}
                            for b in chosen]})
        notes["checkout"] = {"planned_requests": planned("checkout"), "rendered_variants": n,
                             "avg_basket_lines": round(lines_total / max(1, n), 2)}

    if "session_auth" in cats:
        n = min(16, planned("session_auth"))
        for i in range(n):
            sess = sessions[i % len(sessions)]
            kind = i % 4
            if kind == 0:
                emit("session_auth", "POST", "/api/auth/login", sess,
                     {"email": sess["email"], "password": sess["password"]}, headers={})
            elif kind == 1:
                emit("session_auth", "POST", "/api/auth/refresh", sess,
                     {"refreshToken": sess["refreshToken"]}, headers={})
            else:
                emit("session_auth", "GET", "/api/auth/me", sess)
        notes["session_auth"] = {"planned_requests": planned("session_auth"), "rendered_variants": n}

    per_cat: dict[str, list[dict]] = {}
    for s in scenarios:
        per_cat.setdefault(s["category_id"], []).append(s)
    for cid, items in per_cat.items():
        share = cats[cid]["weight"] / total_weight / len(items)
        for it in items:
            it["weight"] = round(share, 10)
    drift = 1.0 - sum(it["weight"] for it in scenarios)
    if scenarios:
        scenarios[-1]["weight"] = round(scenarios[-1]["weight"] + drift, 10)
    return scenarios, {"categories_rendered": len(per_cat),
                       "weight_sum": round(sum(it["weight"] for it in scenarios), 8),
                       "planned": notes}


def zipf_sample(items: list[str], n: int, rng: random.Random) -> list[str]:
    """Zipf(s=1.1) popularity over the catalog: a realistic head, but a long tail stays cold."""
    weights = [1.0 / ((i + 1) ** 1.1) for i in range(len(items))]
    return rng.choices(items, weights=weights, k=n)


# --------------------------------------------------------------------------- canary renderer
def render_canaries(profile: dict, sessions: list[dict], label: str, duration_s: float,
                    pool_size: int) -> list[dict]:
    """Fill every frozen AsyncCanarySpec with a per-trigger fixture pool (no id is reused)."""
    out: list[dict] = []
    qty_base = 1_000_000_000_000 + int(time.time() * 1000)
    for spec in profile.get("async_canary_specs") or []:
        planned = max(1, int(round(float(spec.get("canary_rps", 1.0)) * duration_s)))
        count = max(4, min(max(planned, pool_size), MAX_CANARY_FIXTURES))
        multi = "multi" in spec["canary_id"]
        tag = spec["canary_id"].replace("async_", "").replace("checkout_", "")[:14]
        pool: list[dict] = []
        for i in range(count):
            sess = sessions[i % len(sessions)]
            lines = 3 if multi else 1
            ids = [f"probe-{label}-{tag}-{i}-{k}" for k in range(lines)]
            books = [{"bookId": ids[k], "price": round(19.99 + k, 2), "quantity": qty_base + i * 4 + (lines - 1 - k)}
                     for k in range(lines)]
            # for a fan-out basket the observable completion point is the LAST sequential ADD
            pool.append({
                "id": ids[-1],
                "probe_book_id": ids[-1],
                "trigger_body": {"books": books},
                "trigger_headers": bearer(sess["accessToken"]),
                "poll_headers": bearer(sess["accessToken"]),
            })
        rendered = {k: v for k, v in spec.items() if k not in ("trigger_pool", "trigger_headers", "poll_headers")}
        rendered["trigger_pool"] = pool
        rendered["trigger_headers"] = {}
        rendered["poll_headers"] = {}
        rendered["max_triggers"] = count
        out.append(rendered)
    return out


# --------------------------------------------------------------------------- pre-flight
def preflight(base: str, scenarios: list[dict], *, sample: int = 32) -> dict[str, Any]:
    per_cat: dict[str, list[dict]] = {}
    for s in scenarios:
        per_cat.setdefault(s["category_id"], []).append(s)
    picks: list[dict] = []
    for items in per_cat.values():
        picks.extend(items[: max(1, sample // max(1, len(per_cat)))])
    picks = picks[:sample]

    def one(s: dict) -> tuple[str, int]:
        st, _js, _raw = http_call(base, s["method"], s["path"], s.get("headers") or {}, s.get("body"),
                                  timeout=float(s.get("timeout_s", 20.0)))
        return s["category_id"], st

    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(one, picks))
    dist: dict[str, dict[str, int]] = {}
    for cid, st in rows:
        e = dist.setdefault(cid, {"ok_2xx": 0, "client_error": 0, "server_error": 0, "transport": 0})
        if 200 <= st < 300:
            e["ok_2xx"] += 1
        elif 400 <= st < 500:
            e["client_error"] += 1
        elif st >= 500:
            e["server_error"] += 1
        else:
            e["transport"] += 1
    offenders = {c: v for c, v in dist.items() if v["client_error"] or v["server_error"] or v["transport"]}
    return {"sampled": len(rows), "per_category": dist, "clean": not offenders, "offenders": offenders}


# --------------------------------------------------------------------------- entry point
def render_for_point(base_url: str, label: str, target_rps: float, duration: float,
                     pool_size: int = 24, out_dir: str | Path | None = None,
                     skip_reset: bool = False, *, profile_path: str | Path | None = None,
                     seed_dir: str | Path | None = None, reset_tables: str = "Books,Cart,Orders,Bestsellers",
                     do_preflight: bool = True, workers: int = 12,
                     points: list[tuple[str, float]] | None = None) -> dict[str, Any]:
    """Render one load point (or a whole sweep) of scenarios + async canary trigger pools.

    ``points`` (optional) is a ``[(label, rps), ...]`` list: the canary pool / cart fixture budget is
    then sized for the largest window, and a ``render_plan_<label>.json`` is emitted telling the caller
    that a Bestsellers/Cart/Orders restore is required between points (``async_canary`` always restarts
    its pool at index 0, so re-using one rendered file across points is only honest if the derived
    ranking rows are restored in between - which ``--reset-cmd``/`reset_seed.py` does).
    """
    base = base_url.rstrip("/")
    out = Path(out_dir) if out_dir else DEFAULT_OUT
    out.mkdir(parents=True, exist_ok=True)
    profile = json.loads(Path(profile_path or PROFILE_PATH).read_text(encoding="utf-8"))
    seed = Path(seed_dir or SEED_DIR)
    books = json.loads((seed / "books.json").read_text(encoding="utf-8"))
    search_terms = json.loads((seed / "search_terms.json").read_text(encoding="utf-8"))
    users = json.loads((seed / "users.json").read_text(encoding="utf-8"))
    rng = random.Random(f"{label}|{int(target_rps)}|{int(duration)}")
    max_rps = max([rps for _l, rps in (points or [])] + [float(target_rps)])

    reset_info: Any = {"skipped": True}
    if not skip_reset:
        cmd = [sys.executable, str(SEED_DIR / "reset_seed.py"), "--base-url", base, "--tables", reset_tables]
        proc = subprocess.run(cmd, cwd=str(WS), capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=1800)
        reset_info = {"returncode": proc.returncode, "stdout_tail": proc.stdout.strip()[-500:],
                      "stderr_tail": proc.stderr.strip()[-300:]}

    sessions = mint_sessions(base, users, max(4, min(pool_size, len(users))), workers=workers)

    cat_w = {c["category_id"]: c["weight"] for c in profile["categories"]}
    planned_total = max(1.0, float(max_rps) * float(duration))
    cart_ids = [b["id"] for b in books][:CART_SEGMENT_END]
    plan = {
        "inspect": min(MAX_CART_FIXTURES // 3, max(4, int(round(planned_total * cat_w.get("cart_inspect", 0.09) / 2)))),
        "update": min(MAX_CART_FIXTURES // 3, max(2, int(round(planned_total * cat_w.get("cart_update", 0.04))))),
        "remove": min(MAX_CART_FIXTURES // 3, max(2, int(round(planned_total * cat_w.get("cart_remove", 0.03))))),
    }
    carts = provision_carts(base, sessions, cart_ids, plan, workers=workers)

    scenarios, mix_notes = render_scenarios(profile, sessions, carts, books, search_terms,
                                            float(max_rps), float(duration), rng)
    canaries = render_canaries(profile, sessions, label, float(duration), pool_size)

    s_file = out / f"scenarios_{label}.json"
    c_file = out / f"canary_specs_{label}.json"
    s_file.write_text(json.dumps(scenarios, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    c_file.write_text(json.dumps(canaries, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    pf = preflight(base, scenarios) if do_preflight else {"skipped": True}
    meta = {
        "label": label,
        "base_url": base,
        "target_rps": target_rps,
        "duration_s": duration,
        "pool_size": pool_size,
        "scenarios_file": str(s_file),
        "canary_specs_file": str(c_file),
        "scenario_count": len(scenarios),
        "sessions": len(sessions),
        "cart_fixtures": {"provisioned": carts["provisioned"], "failed": carts["failed"],
                          "inspect": len(carts["inspect"]), "update": len(carts["update"]),
                          "remove": len(carts["remove"])},
        "canary_pools": {c["canary_id"]: len(c["trigger_pool"]) for c in canaries},
        "mix": mix_notes,
        "reset": reset_info,
        "preflight": pf,
    }
    if points:
        meta["points"] = [{"label": l, "target_rps": r} for l, r in points]
        meta["sweep_discipline"] = (
            "async_canary always restarts trigger_pool at index 0, so if this single rendered file is reused "
            "for several points in one process, restore Bookstore-Bestsellers/Cart/Orders between points "
            "(reset_seed.py, which prepare_point.py runs) so a probe id cannot already be Top-20 at t=0. "
            "Preferred per-point form: python loadtest/prepare_point.py --label <L> --target-rps <rps> "
            "--duration <d> ; then mcp run_in_region_load_point(scenarios_path=..., canary_specs_path=...)."
        )
        (out / f"render_plan_{label}.json").write_text(
            json.dumps({"points": meta["points"], "commands": [
                f"python loadtest/prepare_point.py --base-url {base} --label {l} --target-rps {r} "
                f"--duration {duration} --pool-size {pool_size}" for l, r in points],
                "scenarios_template": str(s_file), "canary_template": str(c_file)},
                ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (out / f"render_meta_{label}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1) + "\n",
                                                   encoding="utf-8")
    return meta


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Render per-load-point scenarios + async canary trigger pools")
    ap.add_argument("--base-url", default=os.environ.get("BASE_URL", ""))
    ap.add_argument("--label", default="")
    ap.add_argument("--target-rps", dest="target_rps", type=float, default=10.0)
    ap.add_argument("--duration", type=float, default=60.0)
    ap.add_argument("--pool-size", dest="pool_size", type=int, default=24)
    ap.add_argument("--out-dir", dest="out_dir", default=str(DEFAULT_OUT))
    ap.add_argument("--skip-reset", action="store_true")
    ap.add_argument("--no-preflight", action="store_true")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--points", default="", help="optional label:rps list, e.g. L0:8,L1:16,L2:24")
    args = ap.parse_args(argv)
    if not args.base_url:
        ap.error("--base-url (or env BASE_URL) is required")
    points: list[tuple[str, float]] = []
    for item in [p for p in args.points.split(",") if p.strip()]:
        lbl, rps = item.split(":", 1)
        points.append((lbl.strip(), float(rps)))
    label = args.label or ("sweep" if points else "L0")
    meta = render_for_point(args.base_url, label, args.target_rps, args.duration,
                            pool_size=args.pool_size, out_dir=args.out_dir, skip_reset=args.skip_reset,
                            do_preflight=not args.no_preflight, workers=args.workers, points=points or None)
    print(json.dumps({k: v for k, v in meta.items() if k != "mix"}, ensure_ascii=False, indent=2))
    return 0 if meta.get("preflight", {}).get("clean", True) else 1


if __name__ == "__main__":
    sys.exit(main())
