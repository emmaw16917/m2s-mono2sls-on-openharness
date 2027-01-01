"""Small HTTP-only client; do not silently follow redirects or replay writes."""
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class Reply:
    status: int
    headers: object
    body: object


class Client:
    def __init__(self, base_url):
        url = urlsplit(base_url)
        if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.query or url.fragment:
            raise ValueError('BASE_URL must be an absolute http(s) base URL')
        self.base_url = base_url.rstrip('/')

    def send(self, method, path, body=None, headers=None, timeout=20):
        if not path.startswith('/') or path.startswith('//'):
            raise ValueError('Only origin-relative paths are supported')
        hdrs = {'Accept': 'application/json', **(headers or {})}
        if body is not None:
            hdrs.setdefault('Content-Type', 'application/json')
        req = urllib.request.Request(self.base_url + path, method=method, headers=hdrs,
                                     data=None if body is None else json.dumps(body).encode('utf-8'))
        try:
            response = urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            raw = response.read().decode('utf-8', errors='replace')
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw
            return Reply(response.code, response.headers, body)


def expect(reply, statuses):
    if isinstance(statuses, int):
        statuses = (statuses,)
    if reply.status not in statuses:
        raise AssertionError(f'expected HTTP {statuses}, received {reply.status}')
    return reply.body


def poll(call, predicate, seconds=60.0):
    """Observe only through an idempotent GET. Do not mask auth, throttling or 5xx."""
    from time import monotonic, sleep
    end = monotonic() + seconds
    while True:
        remaining = end - monotonic()
        if remaining <= 0:
            raise AssertionError('Read-only poll did not converge before T_func')
        reply = call(min(remaining, 10.0))
        if reply.status == 200 and predicate(reply.body):
            return reply.body
        if reply.status not in (200, 404):
            expect(reply, (200, 404))
        sleep(min(0.15, max(0, end - monotonic())))
