"""Offline preflight: source parity, frozen schema, rendering and canary wiring.

Mocks check the harness, not functional equivalence of the deployed application.
"""
import argparse
import ast
from collections import Counter
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
import prepare_point as prep
from auth_adapter import Principal
from contracts import Suite
from http_client import Response, RequestFailed
from rsi_mono2esls.aws_ops import async_canary, in_region_loadgen
from rsi_mono2esls.coord import checks
from rsi_mono2esls.schemas import AsyncCanarySpec, WorkloadProfile


def source_inventory(source):
    tree = ast.parse((source / "app.py").read_text(encoding="utf-8"))
    routes = {}
    for fn in (node for node in tree.body if isinstance(node, ast.FunctionDef)):
        for dec in fn.decorator_list:
            if isinstance(dec, ast.Call) and ast.unparse(dec.func) == "app.route":
                methods = next(ast.literal_eval(k.value) for k in dec.keywords if k.arg == "methods")
                for method in methods:
                    routes[f"{method} {ast.literal_eval(dec.args[0])}"] = any(
                        ast.unparse(d) == "login_required" for d in fn.decorator_list)
    return routes


def check_redirects():
    class Scripted:
        base = "https://example.test/prefix"

        def __init__(self, status, location, terminal):
            self.responses = iter((Response(status, {"Location": location}, None), Response(terminal, {}, {})))
            self.calls = []

        def call(self, method, path, *, headers=None, expect=None, **kwargs):
            self.calls.append((method, path))
            reply = next(self.responses)
            if expect and reply.status not in expect:
                raise RequestFailed(method, path, reply.status, expect)
            return reply

    allowed = {"/admin/login/", "/accounts/login/", "/login"}
    for status, location, terminal in [(301, "migrate/", 401), (308, "/prefix/cart/migrate/", 403),
                                        (308, "/prefix/cart/migrate/", 200), (301, "/login", 401),
                                        (308, "https://elsewhere.test/prefix/cart/migrate/", 401)]:
        client = Scripted(status, location, terminal)
        should_pass = terminal in (401, 403) and location in {"migrate/", "/prefix/cart/migrate/"}
        try:
            Suite(client, None, None, allowed, 1).assert_denied("POST", "/cart/migrate")
        except AssertionError:
            assert not should_pass
        else:
            assert should_pass and client.calls == [("POST", "/cart/migrate"), ("POST", "/cart/migrate/")]


class FakeTransport:
    products = [{**row, "price": float(row["price"])} for row in prep.products()]

    def __init__(self, base_url, timeout):
        self.base = base_url

    def call(self, method, path, *, body=None, headers=None, **kwargs):
        if (method, path) == ("GET", "/product"):
            return Response(200, {}, {"products": self.products})
        key = ((headers or {}).get("Authorization") or (headers or {}).get("Cookie"))
        if (method, path) == ("POST", "/cart"):
            assert body["productId"] in self.ids
            self.rows[key, body["productId"]] = body["quantity"]
            return Response(200, {}, {"productId": body["productId"]})
        if (method, path) == ("GET", "/cart"):
            return Response(200, {}, {"products": [{"sk": sku, "quantity": quantity}
                                                   for (owner, sku), quantity in self.rows.copy().items() if owner == key]})
        raise AssertionError((method, path))


def verify_canaries(base_url, spec_dict):
    local_spec = AsyncCanarySpec.model_validate(spec_dict)
    lambda_ns = {"__name__": "a2_offline_probe"}
    exec(compile(in_region_loadgen._PROBE_CODE, "<in-region probe>", "exec"), lambda_ns)
    item = spec_dict["trigger_pool"][0]
    sku = item["canary_sku"]

    for side in ("local", "lambda"):
        calls = []

        def http(method, url, headers, body, timeout):
            assert headers["X-RSI-Canary"] == "1"
            calls.append(method)
            if method == "POST":
                assert url == base_url + "/cart" and body == {"productId": sku, "quantity": 1}
                assert headers["Cookie"] == "cartId=" + item["canary_cart"]
                return 200, json.dumps({"productId": sku})
            assert url == f"{base_url}/cart/{sku}/total" and body is None
            return 200, json.dumps({"quantity": 6 if calls.count("GET") < 3 else 7})

        if side == "local":
            from time import monotonic
            result = async_canary._run_single_canary_probe(base_url, local_spec, http, lambda _: None, monotonic, item)
        else:
            with patch.dict(lambda_ns, {"_canary_http": http, "time": SimpleNamespace(
                    perf_counter=lambda: 1.0, sleep=lambda _: None)}):
                result = lambda_ns["_run_one_canary"](base_url, spec_dict, item)
        assert calls == ["GET", "POST", "GET", "GET"] and result["completed"], (side, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monolith-dir", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    args = parser.parse_args()
    root = prep.ROOT
    profile = json.loads((root / "storage/monolith_profile.json").read_text(encoding="utf-8"))
    wl = WorkloadProfile.model_validate_json((root / "storage/workload_profile.json").read_text(encoding="utf-8"))
    routes = json.loads((root / "tests/functional/routes.json").read_text(encoding="utf-8"))
    source = source_inventory(args.monolith_dir)
    assert source == {f"{ep['method']} {ep['path']}": ep["auth_required"] for ep in profile["endpoints"]}
    assert source == {**dict.fromkeys(routes["public"], False), **dict.fromkeys(routes["protected"], True)}
    assert set(source) == {route for c in wl.categories for route in c.endpoints}
    assert wl.frozen and wl.mix_source == "synthesized_core_flow" and math.fsum(c.weight for c in wl.categories) == 1
    # Explicit mode: do not read coordinator config from the worker.
    with patch.object(checks, "_effective_async_eval_mode", return_value="full_async"):
        gate = checks.check_a2_workload(root)
    assert gate.ok, repr(gate)
    check_redirects()

    FakeTransport.ids = {product["id"] for product in FakeTransport.products}
    FakeTransport.rows = {}
    def acquire(adapter, credentials, **kwargs):
        return Principal({"Authorization": "Bearer fixture-" + credentials["username"]})

    base_url = "http://localhost:5000"
    target, duration = 102, 60
    with patch.object(prep, "HttpClient", FakeTransport), patch.object(prep.AuthAdapter, "acquire", acquire), \
            patch.dict(prep.os.environ, {"RSI_FORCE_RESET": "0"}):
        rendered = prep.render_for_point(base_url, "OFFLINE", target, duration, out_dir=args.out_dir, skip_reset=True)
    rows = json.loads(Path(rendered["scenarios_path"]).read_text(encoding="utf-8"))
    specs = json.loads(Path(rendered["canary_specs_path"]).read_text(encoding="utf-8"))
    by_cat = {c.category_id: [row for row in rows if row["category_id"] == c.category_id] for c in wl.categories}
    for c in wl.categories:
        assert math.isclose(math.fsum(r["weight"] for r in by_cat[c.category_id]), c.weight)
    for cid in ("cart_checkout", "cart_migrate", "cart_update"):
        templates = by_cat[cid]
        count = math.ceil(target * next(c.weight for c in wl.categories if c.category_id == cid) * duration * 1.2)
        assert len(templates) == count == rendered["one_shot_counts"][cid]
        identities = [(r["headers"].get("Authorization"), r["headers"].get("Cookie")) for r in templates]
        assert len(set(identities)) == count and all(r["one_shot"] for r in templates)
    assert {row["path"].split("/")[-1] for row in by_cat["product_detail"]} == FakeTransport.ids
    assert len({r["body"]["username"] for r in by_cat["login"]}) == 64
    active = {r["body"]["productId"] for r in by_cat["cart_add"]}
    for spec in specs:
        fixtures = Counter(item["canary_sku"] for item in spec["trigger_pool"])
        assert not (active & fixtures.keys()) and set(fixtures.values()) == {1}
        verify_canaries(base_url, spec)
    print(json.dumps({"gate": gate.summary, "routes": len(source), "catalog": len(FakeTransport.ids),
                      "one_shot_counts": rendered["one_shot_counts"], "canary_pool": len(specs[0]["trigger_pool"]),
                      "scenario_bytes": Path(rendered["scenarios_path"]).stat().st_size}))


if __name__ == "__main__":
    main()
