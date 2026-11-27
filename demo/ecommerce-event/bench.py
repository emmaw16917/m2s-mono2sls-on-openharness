"""Small AWS ecommerce A/B/C workload.

Usage:
    python demo/ecommerce-event/bench.py config/ecommerce-a.json --orders 20
    python demo/ecommerce-event/bench.py config/ecommerce-b.json --orders 20

The script is deliberately dependency-light (requests + boto3).  It measures:

  * public GET /api/products
  * POST /api/orders (user-facing write latency)
  * time from order creation to the warehouse packaging row
  * packaging completion request
  * time from packaging completion to the delivery row
  * delivery completion request
  * time from delivery completion to order COMPLETED / payment no longer ok
  * the full order lifecycle, including all polling waits

For B/C the auth provider is Cognito; for A it is the monolith's native JWT.
The same products/address/payloads are used for every target.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import boto3
import requests

try:
    ROOT = Path(__file__).resolve().parents[2]
except IndexError:
    ROOT = Path(__file__).resolve().parent
CONTRACT = None
FIXTURES = None
PRODUCTS = None
ADDRESS = None
CARD = None
PASSWORD = "TestPass123!"


def _load_contract(config_path: str) -> None:
    """Load the fixtures next to the target config (works both in-repo and in
    the benchmark container, where the configs are copied flat)."""
    global CONTRACT, FIXTURES, PRODUCTS, ADDRESS, CARD
    CONTRACT = json.loads((Path(config_path).parent / "normalized_business_contract.json").read_text(encoding="utf-8"))
    FIXTURES = CONTRACT["fixtures"]
    PRODUCTS = FIXTURES["products"]
    ADDRESS = FIXTURES["defaultAddress"]
    CARD = FIXTURES["defaultCardNumber"]

requests_session = requests.Session()
requests_session.trust_env = False


def _url(cfg: dict[str, Any], path: str) -> str:
    base = cfg["baseUrl"].rstrip("/")
    prefix = cfg.get("pathPrefix") or ""
    if prefix:
        prefix = "/" + prefix.strip("/")
    return f"{base}{prefix}{path}"


def _json(response: requests.Response) -> Any:
    try:
        return response.json()
    except Exception:
        return response.text


def _call(cfg: dict[str, Any], method: str, path: str, token: str | None = None,
          body: Any = None, timeout: int = 30) -> tuple[int, Any, float]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    started = time.perf_counter()
    try:
        response = requests_session.request(method, _url(cfg, path), headers=headers, json=body, timeout=timeout)
        elapsed = (time.perf_counter() - started) * 1000
        return response.status_code, _json(response), elapsed
    except requests.RequestException as exc:
        return type(exc).__name__, str(exc)[:300], (time.perf_counter() - started) * 1000


class Auth:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.kind = cfg["authType"]
        self.cognito = None
        self.created: list[str] = []
        if self.kind == "cognito":
            self.cognito = boto3.client("cognito-idp", region_name=cfg["region"])
            self.pool = cfg["authConfig"]["userPoolId"]
            self.client_id = cfg["authConfig"]["clientId"]

    def _cognito_user(self, label: str, role: str) -> str:
        suffix = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
        email = f"bench-{label}-{suffix}@example.com"
        self.cognito.admin_create_user(
            UserPoolId=self.pool,
            Username=email,
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
                {"Name": "custom:role", "Value": role},
            ],
            MessageAction="SUPPRESS",
            TemporaryPassword="Temp1234!",
        )
        self.cognito.admin_set_user_password(
            UserPoolId=self.pool, Username=email, Password=PASSWORD, Permanent=True
        )
        response = self.cognito.initiate_auth(
            ClientId=self.client_id,
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": email, "PASSWORD": PASSWORD},
        )
        self.created.append(email)
        token = response["AuthenticationResult"].get("IdToken") or response["AuthenticationResult"]["AccessToken"]
        return token

    def _jwt_user(self, label: str, role: str) -> str:
        suffix = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
        email = f"bench-{label}-{suffix}@example.com"
        user_id = f"bench-{label}-{suffix}"
        register = requests_session.post(
            _url(self.cfg, "/auth/register"),
            json={"email": email, "password": PASSWORD, "userId": user_id, "role": role},
            timeout=30,
        )
        if register.status_code not in (200, 201, 409):
            raise RuntimeError(f"register failed: {register.status_code} {register.text[:300]}")
        login = requests_session.post(
            _url(self.cfg, "/auth/login"),
            json={"email": email, "password": PASSWORD},
            timeout=30,
        )
        if login.status_code >= 300:
            raise RuntimeError(f"login failed: {login.status_code} {login.text[:300]}")
        return login.json()["accessToken"]

    def session(self, label: str, role: str = "user") -> str:
        if self.kind == "cognito":
            return self._cognito_user(label, role)
        if self.kind == "custom_jwt":
            return self._jwt_user(label, role)
        raise ValueError(f"unknown authType {self.kind!r}")

    def teardown(self) -> None:
        if not self.cognito:
            return
        for username in self.created:
            try:
                self.cognito.admin_delete_user(UserPoolId=self.pool, Username=username)
            except Exception:
                pass


def _product_selection() -> list[dict[str, Any]]:
    return [
        {"productId": PRODUCTS["laptop"]["productId"], "name": PRODUCTS["laptop"]["name"],
         "package": PRODUCTS["laptop"]["package"], "price": PRODUCTS["laptop"]["price"], "quantity": 1},
        {"productId": PRODUCTS["mouse"]["productId"], "name": PRODUCTS["mouse"]["name"],
         "package": PRODUCTS["mouse"]["package"], "price": PRODUCTS["mouse"]["price"], "quantity": 2},
    ]


def _total(products: list[dict[str, Any]], delivery_price: int) -> int:
    return sum(p["price"] * p.get("quantity", 1) for p in products) + delivery_price


def _poll(fn, predicate, timeout_s: float = 60.0, interval_s: float = 0.2):
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        last = fn()
        if predicate(last):
            return last
        time.sleep(interval_s)
    raise TimeoutError(f"poll timed out; last={last}")


def _wait_for_packaging(cfg: dict[str, Any], token: str, order_id: str):
    def get():
        return _call(cfg, "GET", f"/warehouse/packaging-requests/{order_id}", token)
    status, data, _ = _poll(get, lambda r: r[0] == 200)
    return status, data


def _wait_for_delivery(cfg: dict[str, Any], token: str, order_id: str):
    def get():
        return _call(cfg, "GET", f"/delivery/deliveries/{order_id}", token)
    status, data, _ = _poll(get, lambda r: r[0] == 200)
    return status, data


def _wait_for_completed(cfg: dict[str, Any], token: str, order_id: str):
    def get():
        return _call(cfg, "GET", f"/orders/{order_id}", token)
    status, data, _ = _poll(get, lambda r: r[0] == 200 and ((r[1].get("order") or r[1]).get("status") == "COMPLETED"))
    return status, data


def _wait_for_payment_done(cfg: dict[str, Any], payment_token: str, amount: int):
    def check():
        return _call(cfg, "POST", "/payment-3p/check", body={"paymentToken": payment_token, "amount": amount})
    status, data, _ = _poll(check, lambda r: r[0] == 200 and r[1].get("ok") is False)
    return status, data


def _one_lifecycle(cfg: dict[str, Any], auth: Auth, user: str, warehouse: str, delivery: str) -> dict[str, Any]:
    products = _product_selection()
    status, pricing, _ = _call(cfg, "POST", "/orders/delivery-pricing", user,
                               {"products": products, "address": ADDRESS})
    if status != 200:
        raise RuntimeError(f"pricing {status}: {pricing}")
    delivery_price = int(pricing["pricing"])
    total = _total(products, delivery_price)
    status, preauth, _ = _call(cfg, "POST", "/payment-3p/preauth", body={"cardNumber": CARD, "amount": total})
    if status != 200:
        raise RuntimeError(f"preauth {status}: {preauth}")
    payment_token = preauth["paymentToken"]

    started = time.perf_counter()
    status, created, create_ms = _call(cfg, "POST", "/orders", user, {
        "products": products, "address": ADDRESS, "deliveryPrice": delivery_price, "paymentToken": payment_token,
    })
    if status != 201:
        raise RuntimeError(f"create order {status}: {created}")
    order_id = (created.get("order") or created)["orderId"]

    t0 = time.perf_counter()
    _wait_for_packaging(cfg, warehouse, order_id)
    packaging_visible_ms = (time.perf_counter() - t0) * 1000

    status, _, packaging_start_ms = _call(cfg, "POST", f"/warehouse/packaging-requests/{order_id}/start", warehouse)
    if status != 200:
        raise RuntimeError(f"packaging start {status}")
    status, _, packaging_complete_ms = _call(cfg, "POST", f"/warehouse/packaging-requests/{order_id}/complete", warehouse)
    if status != 200:
        raise RuntimeError(f"packaging complete {status}")

    t0 = time.perf_counter()
    _wait_for_delivery(cfg, delivery, order_id)
    delivery_visible_ms = (time.perf_counter() - t0) * 1000

    status, _, delivery_start_ms = _call(cfg, "POST", f"/delivery/deliveries/{order_id}/start", delivery)
    if status != 200:
        raise RuntimeError(f"delivery start {status}")
    t0 = time.perf_counter()
    status, _, delivery_complete_ms = _call(cfg, "POST", f"/delivery/deliveries/{order_id}/complete", delivery)
    if status != 200:
        raise RuntimeError(f"delivery complete {status}")
    completion_request_end = time.perf_counter()

    _wait_for_completed(cfg, user, order_id)
    _wait_for_payment_done(cfg, payment_token, total)
    settle_ms = (time.perf_counter() - completion_request_end) * 1000
    lifecycle_ms = (time.perf_counter() - started) * 1000

    return {
        "orderId": order_id,
        "create_ms": round(create_ms, 2),
        "packaging_visible_ms": round(packaging_visible_ms, 2),
        "packaging_start_ms": round(packaging_start_ms, 2),
        "packaging_complete_ms": round(packaging_complete_ms, 2),
        "delivery_visible_ms": round(delivery_visible_ms, 2),
        "delivery_start_ms": round(delivery_start_ms, 2),
        "delivery_complete_ms": round(delivery_complete_ms, 2),
        "settle_ms": round(settle_ms, 2),
        "lifecycle_ms": round(lifecycle_ms, 2),
    }


def _percentiles(values: list[float]) -> dict[str, float | int]:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    def q(p: float) -> float:
        return round(ordered[int(p * (len(ordered) - 1))], 2)
    return {"n": len(values), "p50": q(0.5), "p90": q(0.9), "p99": q(0.99),
            "mean": round(statistics.mean(values), 2), "max": round(max(values), 2)}


def _read_bench(cfg: dict[str, Any], requests_n: int = 100, workers: int = 10) -> dict[str, Any]:
    def one(_):
        return _call(cfg, "GET", "/products")
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, range(requests_n)))
    elapsed = time.perf_counter() - started
    latencies = [r[2] for r in results]
    statuses = {}
    for status, _, _ in results:
        statuses[str(status)] = statuses.get(str(status), 0) + 1
    return {"requests": requests_n, "workers": workers, "wall_s": round(elapsed, 3),
            "throughput_per_s": round(requests_n / elapsed, 2), "statuses": statuses,
            "latency_ms": _percentiles(latencies)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("config")
    parser.add_argument("--orders", type=int, default=20)
    parser.add_argument("--reads", type=int, default=100)
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--out")
    parser.add_argument("--base-url", help="override the target baseUrl (e.g. an EC2 private IP)")
    args = parser.parse_args()

    _load_contract(args.config)
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if args.base_url:
        cfg["baseUrl"] = args.base_url
    auth = Auth(cfg)
    result: dict[str, Any] = {"target": cfg.get("shortName") or cfg.get("name"), "config": args.config,
                              "started": time.time()}
    try:
        user = auth.session("bench-user", "user")
        warehouse = auth.session("bench-warehouse", "warehouse")
        delivery = auth.session("bench-delivery", "delivery")

        # warm the auth path and at least one order before measuring
        _one_lifecycle(cfg, auth, user, warehouse, delivery)
        read_warm = _read_bench(cfg, 10, 2)
        result["read_warm"] = read_warm

        read = _read_bench(cfg, args.reads, args.workers)
        result["reads"] = read

        orders = []
        errors = []
        for i in range(args.orders):
            try:
                orders.append(_one_lifecycle(cfg, auth, user, warehouse, delivery))
            except Exception as exc:  # noqa: BLE001 - keep measuring; report the error
                errors.append({"i": i, "error": str(exc)[:500]})
        result["orders"] = {
            "n": len(orders), "errors": errors,
            "create_ms": _percentiles([o["create_ms"] for o in orders]),
            "packaging_visible_ms": _percentiles([o["packaging_visible_ms"] for o in orders]),
            "packaging_complete_ms": _percentiles([o["packaging_complete_ms"] for o in orders]),
            "delivery_visible_ms": _percentiles([o["delivery_visible_ms"] for o in orders]),
            "delivery_complete_ms": _percentiles([o["delivery_complete_ms"] for o in orders]),
            "settle_ms": _percentiles([o["settle_ms"] for o in orders]),
            "lifecycle_ms": _percentiles([o["lifecycle_ms"] for o in orders]),
            "raw": orders,
        }
        result["ended"] = time.time()
        result["wall_s"] = round(result["ended"] - result["started"], 2)
    finally:
        auth.teardown()
    out = Path(args.out) if args.out else (ROOT / "demo" / "ecommerce-event" / "results" / f"{result['target']}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k not in ("orders",)}, indent=2, ensure_ascii=False))
    print("orders summary:", json.dumps(result["orders"], indent=2, ensure_ascii=False)[:4000])
    print("written", out)


if __name__ == "__main__":
    main()
