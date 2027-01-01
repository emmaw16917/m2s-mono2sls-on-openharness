"""Build open-loop scenarios and C4 canary trigger pools for one benchmark point."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from math import ceil, isfinite
import os
from pathlib import Path
import random
import re
import sys
from time import monotonic, sleep
from urllib.parse import quote
from uuid import uuid4
from warnings import warn

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "loadtest" / "rendered"
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT / "tests" / "functional"), str(ROOT / "seed_data")]
from auth_adapter import AuthAdapter, MODES
from catalog import CONTRACT_IDS, FIXTURE_ACCOUNT_PREFIX, LOAD_ACCOUNT_PREFIX, login_accounts, products
from envelope_adapter import EnvelopeAdapter
from http_client import HttpClient, RequestFailed, with_cart
from reset import BackendUnavailable, reset_snapshot, synthetic_password, tenant_keys, write_private_json


def read_ids(client, envelope, *, expect_seed=False):
    required = {p["id"] for p in products()} if expect_seed else set()
    deadline = monotonic() + (20 if expect_seed else 0)
    while True:
        response = client.call("GET", "/product", expect=200)
        rows = envelope.items(response, "catalog")
        ids = sorted({r.get("id", r.get("productId")) for r in rows if isinstance(r.get("id", r.get("productId")), str)
                      and r.get("id", r.get("productId"))})
        missing = required.difference(ids)
        if not missing:
            return ids
        if monotonic() >= deadline:
            raise RuntimeError(f"{len(missing)} seeded SKUs not visible via GET /product; verify the table mapping and target")
        sleep(0.25)


def long_tail(ids):
    # The load driver round-robins each category. Repeat ranked entries instead of
    # assigning per-row probabilities that the driver would sum but not sample.
    ranked = sorted(ids)
    random.Random(70901).shuffle(ranked)
    hot = ranked[:max(1, ceil(len(ranked) * 0.10))]
    medium = ranked[len(hot):max(len(hot), ceil(len(ranked) * 0.35))]
    result = ranked + hot * 4 + medium
    random.Random(70902).shuffle(result)
    return result


def fixture_count(target_rps, weight, duration_s, pool_size=0):
    return max(1, pool_size, ceil(target_rps * weight * duration_s * 1.2))


def render_for_point(base_url, label, target_rps, duration_s=None, pool_size=0, out_dir=DEFAULT_OUT,
                     skip_reset=False, *, duration=None, auth_mode=None, envelope_mode=None,
                     workers=None, keys_file=None):
    """Return absolute paths for the two rendered arrays and point credential handoff.

    A non-forced run can use fresh HTTP-only fixture namespaces against a pre-seeded
    deployment with no compatible reset backend. It is not a global snapshot reset.
    """
    duration_s = duration_s if duration_s is not None else duration
    target_rps = float(target_rps)
    duration_s = float(duration_s) if duration_s is not None else 0
    pool_size = int(pool_size or 0)
    workers = int(os.getenv("RSI_FIXTURE_WORKERS", "24") if workers is None else workers)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", label):
        raise ValueError("invalid point label")
    if (not isfinite(target_rps) or target_rps < 0 or not isfinite(duration_s) or duration_s <= 0
            or workers < 1 or pool_size < 0):
        raise ValueError("expected finite non-negative RPS, positive duration/workers and non-negative pool size")
    client = HttpClient(base_url, timeout=30)
    envelope = EnvelopeAdapter(envelope_mode)
    auth = AuthAdapter(client, envelope, auth_mode)
    keys = tenant_keys()
    forced = os.getenv("RSI_FORCE_RESET", "") == "1"
    if forced and skip_reset:
        raise ValueError("RSI_FORCE_RESET=1 conflicts with --skip-reset")
    reset_result = {"backend": "http_only", "snapshot_reset": False}
    if not skip_reset:
        try:
            reset_result = {**reset_snapshot(base_url), "snapshot_reset": True}
        except BackendUnavailable as exc:
            if forced:
                raise RuntimeError("point requires a snapshot reset; configure an active table, PostgreSQL or SSM") from exc
            warn("No compatible reset backend; creating isolated HTTP fixtures only (snapshot not reset).")
    ids = read_ids(client, envelope, expect_seed=reset_result["backend"] == "dynamodb")
    if not ids:
        raise RuntimeError("Empty public catalog. Provision seed products first; the source has no HTTP product-create route.")

    workload = json.loads((ROOT / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
    categories = {cat["category_id"]: cat for cat in workload["categories"]}
    # Enable distinct product-level aggregate deltas while the main workload is mutating other SKUs.
    canary_specs = workload["async_canary_specs"]
    canary_counts = [max(1, ceil(duration_s * spec["canary_rps"] * 1.2)) for spec in canary_specs]
    business_ids = [sku for sku in ids if sku not in CONTRACT_IDS]
    reserved = sorted(sku for sku in business_ids if sku.startswith("rsi-beacon-"))
    reserved_set = set(reserved)
    rest = [sku for sku in business_ids if sku not in reserved_set]
    cold_ranked = reserved + list(reversed(rest))
    if len(cold_ranked) <= sum(canary_counts):
        raise RuntimeError("Not enough distinct catalog SKUs to isolate canaries and main mutations. Add product fixtures before rendering.")
    held_out = set(cold_ranked[:sum(canary_counts)]) | set(reserved)
    write_set = [sku for sku in business_ids if sku not in held_out]
    if not write_set:
        raise RuntimeError("No non-canary business SKU remains for main mutations")
    weighted_ids = long_tail(write_set)
    nonce = uuid4().hex[:16]

    def http():
        # A separate opener per worker; never share session/cookie state across fixtures.
        transport = HttpClient(base_url, timeout=30)
        return transport, AuthAdapter(transport, envelope, auth_mode)

    def guest(kind, index):
        # Anonymous cart keys are API-level cookie identities; never use a fixture of another user.
        return with_cart({}, f"rsi-{kind}-{nonce}-{index}")

    def wait_cart(transport, headers, sku, quantity):
        deadline = monotonic() + 12
        while True:
            reply = transport.call("GET", "/cart", headers=headers, expect=200,
                                   timeout=max(0.01, min(5, deadline - monotonic())))
            visible = envelope.items(reply, "cart")
            if any(row.get("sk") == sku and row.get("quantity") == quantity for row in visible):
                return
            if monotonic() >= deadline:
                raise RuntimeError("pre-point cart fixture never became visible in public GET /cart")
            sleep(0.15)

    def populate(transport, headers, sku, quantity=1, verify=True):
        # Do not retry writes with ambiguous delivery: an ADD would increment twice.
        transport.call("POST", "/cart", body={"productId": sku, "quantity": quantity}, headers=headers, expect=200)
        if verify:
            wait_cart(transport, headers, sku, quantity)

    def fixture_user(adapter, kind, index):
        creds = {"username": f"{FIXTURE_ACCOUNT_PREFIX}{kind}-{nonce}-{index}", "password": synthetic_password()}
        return adapter.acquire(creds).headers

    def login_row(credentials):
        _, adapter = http()
        exists = False
        if adapter.mode == "custom_jwt" and not adapter.provider:
            try:
                adapter.acquire(credentials, create=False)
                exists = True
            except RequestFailed as exc:
                if exc.status != 401:
                    raise
        if not exists:
            credentials = {**credentials, "username": f"{FIXTURE_ACCOUNT_PREFIX}{nonce}-{credentials['username']}"}
            adapter.acquire(credentials)
            if adapter.provider:
                # The mix still needs the deployed login endpoint to accept this account.
                adapter.login(credentials)
        return {"path": adapter.login_path, "body": credentials}

    def read_row(index):
        transport, _ = http()
        headers = guest("browse", index)
        for offset in range(1 + index % 3):
            sku = weighted_ids[(index * 3 + offset) % len(weighted_ids)]
            populate(transport, headers, sku, quantity=1 + offset, verify=False)
        return {"path": "/cart", "headers": headers}

    def update_row(index):
        transport, _ = http()
        sku = weighted_ids[index % len(weighted_ids)]
        headers = guest("edit", index)
        populate(transport, headers, sku)
        return {"path": "/cart/" + quote(sku, safe=""), "headers": headers,
                "body": {"quantity": index % 4}, "one_shot": True}

    def checkout_row(index):
        transport, adapter = http()
        headers = fixture_user(adapter, "checkout", index)
        populate(transport, headers, weighted_ids[index % len(weighted_ids)], quantity=2)
        return {"path": "/cart/checkout", "headers": headers, "one_shot": True}

    # Distinct guest source per request, bounded recipient cart per small cohort.
    # Never mix recipients with checkout or GET /cart benchmark read partitions.
    cohort = min(8, len(write_set))

    def migrate_rows(start, stop):
        transport, adapter = http()
        signed = fixture_user(adapter, "migrate", start)
        rows = []
        for index in range(start, stop):
            guest_headers = guest("migrate", index)
            sku = write_set[index % len(write_set)]
            populate(transport, guest_headers, sku)
            rows.append({"path": "/cart/migrate", "headers": with_cart(signed, f"rsi-migrate-{nonce}-{index}"),
                         "one_shot": True})
        return rows

    def count(key):
        return fixture_count(target_rps, categories[key]["weight"], duration_s, pool_size)

    def make_rows(key, method, templates, status=200):
        weight = categories[key]["weight"] / len(templates)
        return [{"category_id": key, "method": method, "weight": weight,
                 "expected_min_status": status, "expected_max_status": status, **row} for row in templates]

    scenarios = []
    reg = {"path": auth.register_path, "body": {"username": f"{LOAD_ACCOUNT_PREFIX}{nonce}-{{{{uuid}}}}",
                                               "password": synthetic_password()}}
    scenarios.extend(make_rows("register", "POST", [reg], 201))
    scenarios.extend(make_rows("catalog", "GET", [{"path": "/product"}]))
    # Include the entire catalog in detail reads but never promote a reserved or
    # active canary SKU into the detail hot set.
    cold_ids = [sku for sku in ids if sku in held_out or sku in CONTRACT_IDS]
    detail_ids = weighted_ids + cold_ids
    random.Random(70903).shuffle(detail_ids)
    scenarios.extend(make_rows("product_detail", "GET", [{"path": "/product/" + quote(sku, safe="")} for sku in detail_ids]))
    scenarios.extend(make_rows("cart_total", "GET", [{"path": "/cart/" + quote(sku, safe="") + "/total"} for sku in weighted_ids]))
    scenarios.extend(make_rows("cart_add", "POST", [{"path": "/cart", "body": {"productId": sku, "quantity": 1},
                  "headers": {"Cookie": f"cartId=rsi-add-{nonce}-{{{{uuid}}}}"}} for sku in weighted_ids]))
    migration_count = count("cart_migrate")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        scenarios.extend(make_rows("login", "POST", list(pool.map(login_row, login_accounts(synthetic_password())))))
        scenarios.extend(make_rows("cart_read", "GET", list(pool.map(read_row, range(64)))))
        scenarios.extend(make_rows("cart_update", "PUT", list(pool.map(update_row, range(count("cart_update"))))))
        groups = [(i, min(migration_count, i + cohort)) for i in range(0, migration_count, cohort)]
        migrations = pool.map(lambda pair: migrate_rows(*pair), groups)
        scenarios.extend(make_rows("cart_migrate", "POST", [row for group in migrations for row in group]))
        scenarios.extend(make_rows("cart_checkout", "POST", list(pool.map(checkout_row, range(count("cart_checkout"))))))

    offset = 0
    for spec, n in zip(canary_specs, canary_counts):
        # The SKU is known before POST. A concrete per-fixture poll path lets both
        # canary runners measure the pre-trigger baseline even with extract_id_path set.
        spec["trigger_pool"] = [
            {"canary_cart": f"rsi-canary-{nonce}-{i}", "canary_sku": sku,
             "poll_path_template": spec["poll_path_template"].replace("{id}", quote(sku, safe=""))}
            for i, sku in enumerate(cold_ranked[offset:offset + n], start=offset)
        ]
        offset += n

    dest = Path(os.path.abspath(out_dir))
    scenario_path = write_private_json(dest / f"scenarios_{label}.json", scenarios)
    canary_path = write_private_json(dest / f"canary_specs_{label}.json", canary_specs)
    key_path = write_private_json(keys_file or dest / f"keys_{label}.json", keys)
    return {"scenarios_path": str(scenario_path), "canary_specs_path": str(canary_path), "keys_file": str(key_path),
            "reset": reset_result, "catalog_size": len(ids), "scenario_count": len(scenarios),
            "one_shot_counts": {cid: count(cid) for cid in ("cart_update", "cart_migrate", "cart_checkout")}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.getenv("BASE_URL"), required="BASE_URL" not in os.environ)
    parser.add_argument("--label", required=True)
    parser.add_argument("--target-rps", required=True, type=float)
    parser.add_argument("--duration", "--duration-s", required=True, type=float, dest="duration_s")
    parser.add_argument("--pool-size", type=int, default=0, help="Optional minimum per stateful category; never a cap")
    parser.add_argument("--out-dir", default=DEFAULT_OUT)
    parser.add_argument("--skip-reset", action="store_true")
    parser.add_argument("--auth-mode", choices=MODES)
    parser.add_argument("--envelope-mode", choices=("native", "configured"))
    parser.add_argument("--workers", type=int)
    parser.add_argument("--keys-file")
    args = parser.parse_args(argv)
    print(json.dumps(render_for_point(**vars(args))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
