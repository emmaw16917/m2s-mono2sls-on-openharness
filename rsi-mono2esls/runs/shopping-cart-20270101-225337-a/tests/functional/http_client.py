"""Small HTTP-only transport. Requests never follow redirects implicitly."""
from dataclasses import dataclass
from http.cookies import SimpleCookie
import json
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


@dataclass
class Response:
    status: int
    headers: object
    data: object


class RequestFailed(AssertionError):
    def __init__(self, method, path, actual, expected):
        self.status = actual
        super().__init__(f"{method} {path}: HTTP {actual}; expected {expected}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class HttpClient:
    def __init__(self, base_url, timeout=10, on_response=None):
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                or parsed.query or parsed.fragment):
            raise ValueError("BASE_URL must be an HTTP(S) origin or API prefix")
        self.base = base_url.rstrip("/")
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.timeout = timeout
        self.on_response = on_response

    def call(self, method, path, *, body=None, headers=None, expect=None, endpoint=None, timeout=None,
             normalize_slash=True):
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("request must be a path on BASE_URL")
        hs = {"Accept": "application/json", **(headers or {})}
        data = None
        if body is not None:
            hs.setdefault("Content-Type", "application/json")
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        request = Request(self.base + path, data=data, headers=hs, method=method)
        try:
            response = self.opener.open(request, timeout=self.timeout if timeout is None else timeout)
        except HTTPError as error:
            response = error
        with response:
            status, response_headers, raw = response.status, response.headers, response.read()
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        key = endpoint or f"{method} {path}"
        if self.on_response:
            self.on_response(key, status)
        reply = Response(status, response_headers, payload)
        if normalize_slash and status in (301, 308) and expect is not None:
            normalized = trailing_slash_target(self.base, path, reply)
            return self.call(method, normalized, body=body, headers=headers, expect=expect, endpoint=key,
                             timeout=timeout, normalize_slash=False)
        if expect is not None and status not in ((expect,) if isinstance(expect, int) else expect):
            raise RequestFailed(method, key, status, expect)
        return reply


def trailing_slash_target(base, path, response):
    """Return only a single same-origin, same-path slash normalization target."""
    requested = base + path
    origin = urlsplit(requested)
    dest = urlsplit(urljoin(requested, response.headers.get("Location", "")))

    def authority(url):
        return url.scheme, url.hostname, url.port or (443 if url.scheme == "https" else 80)

    if (dest.username or authority(dest) != authority(origin) or dest.query or dest.fragment
            or dest.path not in {origin.path + "/", origin.path.removesuffix("/")}
            or dest.path == origin.path or dest.path.endswith("//")):
        raise AssertionError("expected a same-origin, same-path trailing-slash redirect only")
    return path.rstrip("/") + ("/" if dest.path.endswith("/") else "")


def response_cookies(response):
    jar = SimpleCookie()
    for value in response.headers.get_all("Set-Cookie", []):
        jar.load(value)
    return jar


def with_cart(headers, cart_id):
    result = dict(headers or {})
    jar = SimpleCookie()
    jar.load(result.get("Cookie", ""))
    jar["cartId"] = cart_id
    result["Cookie"] = "; ".join(f"{cookie.key}={cookie.coded_value}" for cookie in jar.values())
    return result
