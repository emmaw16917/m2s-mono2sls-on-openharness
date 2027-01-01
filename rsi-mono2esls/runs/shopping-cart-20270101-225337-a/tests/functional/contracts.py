"""Track B contract cases derived from the shopping-cart Flask routes and models."""
from time import monotonic, sleep
from urllib.parse import quote
from uuid import uuid4

from http_client import response_cookies, trailing_slash_target, with_cart

CART = "GET /cart"
ADD = "POST /cart"
PUT = "PUT /cart/<product_id>"
DETAIL = "GET /product/<product_id>"
TOTAL = "GET /cart/<product_id>/total"
DENY = (401, 403)


def check(condition, reason):
    if not condition:
        raise AssertionError(reason)


class Suite:
    def __init__(self, client, auth, envelope, public_framework_paths, t_func):
        self.client = client
        self.auth = auth
        self.envelope = envelope
        self.public_framework_paths = frozenset(public_framework_paths)
        self.t_func = t_func

    def list_products(self):
        return self.envelope.items(self.client.call("GET", "/product", expect=200), "catalog")

    def product(self, target):
        return self.envelope.obj(self.client.call("GET", "/product/" + quote(target, safe=""),
                                                  expect=200, endpoint=DETAIL), "product_detail")

    def fixture(self, name, rows=None):
        preferred = f"rsi-contract-{name}"
        if rows is None:
            rows = self.list_products()
        ids = sorted({row.get("id", row.get("productId", "")) for row in rows
                      if isinstance(row.get("id", row.get("productId")), str)
                      and row.get("id", row.get("productId"))})
        check(ids, "no product fixture; load seed_data before running")
        return preferred if preferred in ids else ids[{"crud": 0, "migrate": 1, "security": 2, "strict": 3}[name] % len(ids)]

    def cart(self, headers=None):
        return self.client.call("GET", "/cart", headers=headers, expect=200)

    def guest(self):
        response = self.cart()
        cookie = response_cookies(response).get("cartId")
        check(cookie and cookie.value, "guest response did not assign cartId")
        check(self.envelope.items(response, "cart") == [], "new anonymous cart is not empty")
        return with_cart({}, cookie.value), cookie

    def put(self, product_id, quantity, headers):
        response = self.client.call("PUT", "/cart/" + quote(product_id, safe=""),
                                    body={"quantity": quantity}, headers=headers, expect=200, endpoint=PUT)
        payload = self.envelope.obj(response, "cart_update")
        check(payload.get("productId") == product_id and payload.get("quantity") == quantity,
              "PUT did not acknowledge the requested absolute quantity")

    def add(self, product_id, quantity, headers):
        body = {"productId": product_id}
        if quantity is not None:
            body["quantity"] = quantity
        response = self.client.call("POST", "/cart", body=body, headers=headers, expect=200)
        check(self.envelope.obj(response, "cart_add").get("productId") == product_id,
              "add response did not identify its product")

    def cart_state(self, response, route="cart", *, checkout=False):
        rows = self.envelope.items(response, route)
        state = {}
        for row in rows:
            sku = row.get("sk")
            qty = row.get("quantity")
            check(isinstance(sku, str) and sku and type(qty) is int and qty > 0,
                  "cart row lacks its SKU or positive integer quantity")
            if checkout:
                check(sku.startswith("product#"), "checkout returns pre-clear rows using product# SKU prefix")
                sku = sku.removeprefix("product#")
            else:
                check(not sku.startswith("product#"), "cart lists must normalize the SKU")
            check(sku not in state, "cart contains duplicate SKU rows")
            check(isinstance(row.get("productDetail"), dict), "cart row lacks embedded product details")
            state[sku] = qty
        return state

    def total(self, product_id, timeout=None):
        r = self.client.call("GET", f"/cart/{quote(product_id, safe='')}/total", expect=200,
                             endpoint=TOTAL, timeout=timeout)
        body = self.envelope.obj(r, "cart_total")
        check(body.get("product") == product_id and type(body.get("quantity")) is int,
              "total must identify its product and carry an integer quantity")
        return body["quantity"]

    def poll(self, observer, expected, description):
        # C4: callers pass only existing public GET API observers, not DB or debug hooks.
        end = monotonic() + self.t_func
        while True:
            actual = observer(max(0.001, min(5.0, end - monotonic())))
            if actual == expected:
                return
            remaining = end - monotonic()
            if remaining <= 0:
                raise AssertionError(f"{description}: expected {expected!r} within T_func; saw {actual!r}")
            sleep(min(0.20, remaining))

    def poll_total(self, sku, expected, description):
        self.poll(lambda timeout: self.total(sku, timeout), expected, description)

    def poll_cart(self, headers, expected, description):
        self.poll(lambda timeout: self.cart_state(self.client.call("GET", "/cart", headers=headers,
                   expect=200, timeout=timeout)), expected, description)

    def assert_denied(self, method, path, headers=None):
        if path in self.public_framework_paths:
            raise AssertionError("a framework public sign-in/register/reset page is not a protected route")
        reply = self.client.call(method, path, headers=headers)
        if reply.status in (301, 308):
            normalized = trailing_slash_target(self.client.base, path, reply)
            check(normalized not in self.public_framework_paths, "redirect target is a public framework page")
            self.client.call(method, normalized, headers=headers, expect=DENY, endpoint=f"{method} {path}",
                             normalize_slash=False)
        else:
            check(reply.status in DENY, f"{method} {path} must reject unauthenticated requests; got {reply.status}")

    def catalog_browse(self):
        rows = self.list_products()
        sku = self.fixture("crud", rows)
        detail = self.product(sku)
        matches = [row for row in rows if row.get("id", row.get("productId")) == sku]
        check(len(matches) == 1 and detail == matches[0], "catalog/detail disagree on the same product")
        check(self.total(sku) >= 0, "product aggregate must be non-negative")

    def guest_cart_crud_and_aggregate(self):
        sku = self.fixture("crud")
        headers, _ = self.guest()
        baseline = self.total(sku)
        self.add(sku, None, headers)
        self.poll_cart(headers, {sku: 1}, "default add creates a cart item")
        self.poll_total(sku, baseline + 1, "cart addition is reflected in public total")
        self.add(sku, 2, headers)
        self.poll_cart(headers, {sku: 3}, "POST adds rather than replaces the quantity")
        self.poll_total(sku, baseline + 3, "increment is reflected in public total")
        self.put(sku, 4, headers)
        self.poll_cart(headers, {sku: 4}, "PUT updates absolute quantity")
        self.poll_total(sku, baseline + 4, "absolute update changes public total by delta")
        self.put(sku, 4, headers)
        self.poll_cart(headers, {sku: 4}, "repeated PUT keeps the quantity")
        self.poll_total(sku, baseline + 4, "repeated PUT does not re-add the quantity")
        self.put(sku, 0, headers)
        self.poll_cart(headers, {}, "quantity zero removes the row")
        self.poll_total(sku, baseline, "removal restores the baseline total")

    def migrate_merge_and_checkout(self):
        sku = self.fixture("migrate")
        baseline = self.total(sku)
        guest, cookie = self.guest()
        principal = self.auth.acquire()
        signed = with_cart(principal.headers, cookie.value)
        self.add(sku, 2, signed)
        self.add(sku, 3, guest)
        self.poll_cart(signed, {sku: 2}, "account starts with its own line")
        self.poll_cart(guest, {sku: 3}, "guest starts with a separate quantity")
        self.poll_total(sku, baseline + 5, "both carts contribute to the aggregate")
        moved = self.client.call("POST", "/cart/migrate", headers=signed, expect=200)
        check(self.cart_state(moved, "migrate") == {sku: 5}, "migration did not merge matching quantities")
        self.poll_cart(guest, {}, "migration clears the anonymous source")
        self.poll_cart(signed, {sku: 5}, "migration populates the signed-in cart")
        again = self.client.call("POST", "/cart/migrate", headers=signed, expect=200)
        check(self.cart_state(again, "migrate") == {sku: 5}, "empty-source migration re-added quantities")
        self.poll_total(sku, baseline + 5, "migration changes ownership, not aggregate quantity")
        paid = self.client.call("POST", "/cart/checkout", headers=signed, expect=200)
        check(self.cart_state(paid, "checkout", checkout=True) == {sku: 5}, "checkout must return the pre-clear rows")
        self.poll_cart(signed, {}, "checkout clears the signed-in cart")
        self.poll_total(sku, baseline, "checkout decrements the aggregate")

    def jwt_gate_and_guest_precedence(self):
        guest, cookie = self.guest()
        sku = self.fixture("security")
        self.add(sku, 1, guest)
        self.poll_cart(guest, {sku: 1}, "guest fixture must exist before checking protected routes")
        bad = with_cart(self.auth.invalid_headers(), cookie.value)
        for path in ("/cart/migrate", "/cart/checkout"):
            self.assert_denied("POST", path, guest)
            self.assert_denied("POST", path, bad)
        self.poll_cart(guest, {sku: 1}, "rejected requests must leave guest state unchanged")
        if self.auth.mode == "custom_jwt":
            self.poll_cart(bad, {sku: 1}, "optional JWT route falls back to its guest cart for invalid credentials")
        signed = with_cart(self.auth.acquire().headers, cookie.value)
        r = self.client.call("POST", "/cart/migrate", headers=signed, expect=200)
        check(self.cart_state(r, "migrate") == {sku: 1}, "valid principal could not migrate its cart")
        r = self.client.call("POST", "/cart/checkout", headers=signed, expect=200)
        check(self.cart_state(r, "checkout", checkout=True) == {sku: 1}, "valid principal could not check out")
        self.poll_cart(signed, {}, "authenticated checkout drained only its cart")

    def user_and_guest_partitioning(self):
        sku = self.fixture("security")
        a, b = self.auth.acquire(), self.auth.acquire()
        guest, cookie = self.guest()
        guest_b, _ = self.guest()
        a_headers, b_headers = with_cart(a.headers, cookie.value), with_cart(b.headers, cookie.value)
        self.add(sku, 2, a_headers)
        self.add(sku, 4, guest)
        self.poll_cart(a_headers, {sku: 2}, "first account's own items")
        self.poll_cart(b_headers, {}, "same guest context must not merge two accounts")
        self.poll_cart(guest_b, {}, "another legitimate guest sees its own empty cart")
        self.put(sku, 3, b_headers)
        self.poll_cart(b_headers, {sku: 3}, "second account sees its own mutation")
        self.poll_cart(a_headers, {sku: 2}, "second account cannot modify the first account's quantities")
        r = self.client.call("POST", "/cart/checkout", headers=b_headers, expect=200)
        check(self.cart_state(r, "checkout", checkout=True) == {sku: 3}, "checkout returned another principal's items")
        self.poll_cart(a_headers, {sku: 2}, "second account checkout must not drain the first")
        self.poll_cart(guest, {sku: 4}, "bearer mutations must not drain the guest cart")
        self.put(sku, 0, a_headers)
        self.put(sku, 0, guest)

    def structured_error_semantics(self):
        principal = self.auth.credentials()
        sku = self.fixture("strict")
        missing = "rsi-missing-" + uuid4().hex
        guest, _ = self.guest()
        self.envelope.error(self.auth.register({"username": principal["username"]}, expect=400))
        self.envelope.error(self.auth.login({"username": principal["username"]}, expect=400))
        # This application's conflict response is 400, not HTTP 409.
        self.auth.acquire(principal)
        self.envelope.error(self.auth.register(principal, expect=400))
        self.envelope.error(self.auth.login({**principal, "password": principal["password"] + "-wrong"}, expect=401))
        requests = [
            ("POST", "/cart", {}, 400, ADD),
            ("POST", "/cart", {"quantity": 1}, 400, ADD),
            ("PUT", "/cart/" + quote(sku, safe=""), {}, 400, PUT),
            ("PUT", "/cart/" + quote(sku, safe=""), {"quantity": -1}, 400, PUT),
            ("GET", "/product/" + missing, None, 404, DETAIL),
            ("POST", "/cart", {"productId": missing}, 404, ADD),
            ("PUT", "/cart/" + missing, {"quantity": 1}, 404, PUT),
        ]
        for method, path, body, status, endpoint in requests:
            r = self.client.call(method, path, headers=guest, body=body, expect=status, endpoint=endpoint)
            self.envelope.error(r)
        check(self.total(missing) == 0, "an untracked product's total is 0, not 404")
        self.poll_cart(guest, {}, "validation failures must not create items")

    def absolute_update_upserts_and_cookie_scope(self):
        sku = self.fixture("strict")
        guest, cookie = self.guest()
        check(bool(cookie["httponly"]) and cookie["path"] == "/" and cookie["samesite"].lower() == "lax",
              "guest cookie must be HttpOnly, SameSite=Lax and usable across application routes")
        check(cookie["max-age"] == "86400", "guest cookie retention contract is one day")
        self.put(sku, 2, guest)
        self.poll_cart(guest, {sku: 2}, "PUT creates the row when the product is not yet in the cart")
        # PUT with a nonempty payload but omitted quantity defaults to zero.
        response = self.client.call("PUT", "/cart/" + quote(sku, safe=""), headers=guest,
                                    body={"productId": sku}, expect=200, endpoint=PUT)
        check(self.envelope.obj(response, "cart_update").get("quantity") == 0, "omitted quantity did not default to zero")
        self.poll_cart(guest, {}, "default quantity zero removes the row")


CASES = {
    "L-Core": ("catalog_browse", "guest_cart_crud_and_aggregate", "migrate_merge_and_checkout"),
    "L-Sec": ("jwt_gate_and_guest_precedence", "user_and_guest_partitioning"),
    "L-Strict": ("structured_error_semantics", "absolute_update_upserts_and_cookie_scope"),
}
