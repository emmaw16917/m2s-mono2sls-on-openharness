import json
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:3199"


def call(m, p, body=None, hdr=None):
    d = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if hdr:
        h.update(hdr)
    r = urllib.request.Request(BASE + p, data=d, headers=h, method=m)
    try:
        with urllib.request.urlopen(r, timeout=20) as x:
            return x.status, x.read()[:300].decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300].decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return 0, str(e)


stamp = str(int(time.time()))
print("anon books      ", call("GET", "/api/books"))
print("register        ", call("POST", "/api/auth/register", {"email": f"probe-{stamp}@bench.local", "password": "Bench#2026pw", "name": "Probe"}))
st, body = call("POST", "/api/auth/login", {"email": f"probe-{stamp}@bench.local", "password": "Bench#2026pw"})
print("login           ", st, body[:120])
tok = json.loads(body)["accessToken"] if st == 200 else ""
print("books authed    ", call("GET", "/api/books", None, {"Authorization": "Bearer " + tok}))
print("bestsellers     ", call("GET", "/api/bestsellers", None, {"Authorization": "Bearer " + tok}))
print("devmode bypass  ", call("GET", "/api/books", None, {"x-customer-id": "some-user"}))
