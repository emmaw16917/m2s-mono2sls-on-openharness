"""Small black-box HTTP client. Redirects are always explicit."""
import json
import time
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class Response:
    status: int
    data: object
    headers: object


class Client:
    def __init__(self, base_url):
        u = urlsplit(base_url)
        if u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError('BASE_URL must be an explicit HTTP(S) URL without credentials, query or fragment')
        self.base_url = base_url.rstrip('/')
        self.prefix = u.path.rstrip('/')
        self.opener = build_opener(NoRedirect())

    def request(self, method, path, *, body=None, headers=None, timeout=15):
        if not path.startswith('/') or path.startswith('//'):
            raise ValueError('expected an API-relative path starting with one slash')
        hdr = {'Accept': 'application/json', **(headers or {})}
        wire = None
        if body is not None:
            hdr.setdefault('Content-Type', 'application/json')
            wire = json.dumps(body).encode('utf-8')
        req = Request(self.base_url + path, data=wire, headers=hdr, method=method)
        try:
            resp = self.opener.open(req, timeout=timeout)
        except HTTPError as exc:
            resp = exc
        with resp:
            raw = resp.read()
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeError):
                data = None
            return Response(resp.code, data, resp.headers)

    def anonymous(self, method, path, *, body=None):
        result = self.request(method, path, body=body)
        if result.status not in (301, 308):
            return result
        original = urlsplit(self.base_url + path)
        loc = result.headers.get('Location')
        if not loc:
            raise AssertionError('redirect without Location')
        from urllib.parse import urljoin
        norm = urlsplit(urljoin(original.geturl(), loc))
        allowed_paths = {original.path + '/'} if not original.path.endswith('/') else {original.path[:-1]}
        if ((norm.scheme, norm.netloc, norm.query, norm.fragment) !=
                (original.scheme, original.netloc, original.query, original.fragment)
                or norm.path not in allowed_paths):
            raise AssertionError('unexpected redirect, not same-route slash normalization')
        api_path = urlunsplit(('', '', norm.path[len(self.prefix):], norm.query, ''))
        return self.request(method, api_path, body=body)


def query(path, **params):
    return path + '?' + urlencode(params)


def eventually(read, predicate, what, timeout=12.0, interval=0.25, *, pass_remaining=False):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        val = read(remaining) if pass_remaining else read()
        left = deadline - time.monotonic()
        if left >= 0 and predicate(val):
            return val
        if left > 0:
            time.sleep(min(interval, left))
    raise AssertionError(f'timed out waiting for {what}')


def status(response, expected, path):
    accepted = (expected,) if isinstance(expected, int) else tuple(expected)
    if response.status not in accepted:
        raise AssertionError(f'{path}: expected status {accepted}, got {response.status}')
    return response.data
