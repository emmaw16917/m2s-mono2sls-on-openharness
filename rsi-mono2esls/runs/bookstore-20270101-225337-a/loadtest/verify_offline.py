"""Loopback-only plumbing verification. This is not the A4 golden API oracle."""
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import uuid
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from unittest.mock import patch

sys.dont_write_bytecode = True
import prepare_point as prep
from catalog import catalog
from client import Client


class ReferenceService:
    def __init__(self):
        self.books = {b['id']: {**b, 'price': float(b['price']), 'rating': float(b['rating'])} for b in catalog()}
        self.users = {}
        self.tokens = {}
        self.refresh = {}
        self.carts = defaultdict(dict)
        self.orders = defaultdict(list)
        self.ranking = Counter()
        self.lock = threading.RLock()
        self.publish = True

    def issue(self, user, target):
        key = uuid.uuid4().hex
        target[key] = user
        return key

    def auth_payload(self, email):
        user = self.users[email][0]
        return {'user': user, 'accessToken': self.issue(user, self.tokens), 'refreshToken': self.issue(user, self.refresh)}

    def _add_sales(self, lines):
        with self.lock:
            for line in lines:
                self.ranking[line['bookId']] += line['quantity']

    def route(self, method, raw_path, headers, body):
        path = urlsplit(raw_path).path
        params = parse_qs(urlsplit(raw_path).query)
        err = lambda code: (code, {'error': 'fixture rejected'})
        with self.lock:
            if method == 'POST' and path in ('/api/auth/register', '/api/auth/login'):
                email, pw = body.get('email'), body.get('password')
                if not email or not pw:
                    return err(400)
                if path.endswith('/login'):
                    if email not in self.users or self.users[email][1] != pw:
                        return err(401)
                    return 200, self.auth_payload(email)
                if '@' not in email or len(pw) < 6:
                    return err(400)
                if email in self.users:
                    return err(409)
                user = {'userId': uuid.uuid4().hex, 'email': email, 'name': body.get('name') or email.split('@')[0]}
                self.users[email] = user, pw
                return 201, self.auth_payload(email)
            if method == 'POST' and path == '/api/auth/refresh':
                if not body.get('refreshToken'):
                    return err(400)
                user = self.refresh.get(body['refreshToken'])
                if not user:
                    return err(401)
                return 200, {'accessToken': self.issue(user, self.tokens)}
            user = self.tokens.get(headers.get('Authorization', '').removeprefix('Bearer '))
            if not user:
                if path == '/api/cart' and method == 'PUT':
                    return 308, {'location': '/api/cart/'}
                return err(401)
            uid = user['userId']
            cart = self.carts[uid]
            if path == '/api/auth/me':
                return 200, {'user': user}
            if path == '/api/books':
                return 200, [b for b in self.books.values() if b['category'] in params.get('category', [b['category']])]
            if path.startswith('/api/books/'):
                book = self.books.get(unquote(path.split('/')[-1]))
                return (200, book) if book else err(404)
            if path == '/api/search':
                if not params.get('q'):
                    return err(400)
                q = params['q'][0].lower()
                hits = [{'_source': b} for b in self.books.values() if any(q in b[k].lower() for k in ('name', 'category', 'author'))]
                return 200, {'total': len(hits), 'hits': hits}
            if path.startswith('/api/cart/'):
                line = cart.get(unquote(path.split('/')[-1]))
                return (200, line) if line else err(404)
            if path == '/api/cart':
                if method == 'GET':
                    return 200, list(cart.values())
                key = body.get('bookId')
                if not key or (method != 'DELETE' and not body.get('quantity')) or (method == 'POST' and not body.get('price')):
                    return err(400)
                if method == 'DELETE':
                    cart.pop(key, None)
                elif method == 'POST':
                    cart[key] = {**body, 'customerId': uid}
                else:
                    cart[key] = {**cart.get(key, {'customerId': uid, 'bookId': key}), 'quantity': body['quantity']}
                return 200, {'message': 'ok'}
            if path == '/api/orders':
                if method == 'GET':
                    return 200, self.orders[uid].copy()
                lines = body.get('books')
                if not isinstance(lines, list) or not lines:
                    return err(400)
                order = {'customerId': uid, 'orderId': uuid.uuid4().hex, 'orderDate': 1, 'books': lines}
                self.orders[uid].append(order)
                for line in lines:
                    cart.pop(line['bookId'], None)
                if self.publish:
                    worker = threading.Timer(0.03, self._add_sales, (lines,))
                    worker.daemon = True
                    worker.start()
                return 200, {'orderId': order['orderId']}
            if path == '/api/bestsellers':
                return 200, [title for title, _ in self.ranking.most_common(20)]
            return err(404)


class LoopbackServer(ThreadingHTTPServer):
    request_queue_size = 64


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def dispatch(self):
        size = int(self.headers.get('Content-Length', 0))
        body = json.loads(self.rfile.read(size)) if size else {}
        code, out = self.server.reference.route(self.command, self.path, self.headers, body)
        wire = json.dumps(out).encode('utf-8')
        self.send_response(code)
        if code == 308:
            self.send_header('Location', out['location'])
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)

    do_GET = do_POST = do_PUT = do_DELETE = dispatch


def check_render(base, out):
    from rsi_mono2esls.aws_ops.async_canary import run_async_canary_probe
    from rsi_mono2esls.schemas import WorkloadProfile
    profile = WorkloadProfile.model_validate_json(prep.PROFILE.read_text(encoding='utf-8'))
    with patch.object(prep.DynamoReset, 'connect', return_value=None), patch.dict(os.environ, {'RSI_FORCE_RESET': '0'}):
        rows, canaries = prep.render_for_point(base, 'offline', 100, 125, out_dir=out, skip_reset=True)
    assert rows == json.loads((out / 'scenarios_offline.json').read_text(encoding='utf-8'))
    assert canaries == json.loads((out / 'canary_specs_offline.json').read_text(encoding='utf-8'))
    groups = defaultdict(list)
    for row in rows:
        groups[row['category_id']].append(row)
    assert math.isclose(math.fsum(x['weight'] for x in rows), 1.0)
    for c in profile.categories:
        assert math.isclose(math.fsum(x['weight'] for x in groups[c.category_id]), c.weight)
    weights = {c.category_id: c.weight for c in profile.categories}
    for cat in ('cart_add', 'cart_update', 'cart_remove'):
        entries = groups[cat]
        n = math.ceil(100 * weights[cat] * 125 * 1.2)
        assert len(entries) == n and len({(x['headers']['Authorization'], x['body']['bookId']) for x in entries}) == n
    actors = lambda cid: {x['headers']['Authorization'] for x in groups[cid]}
    assert not actors('checkout') & actors('order_history')
    assert not (actors('cart_update') | actors('cart_remove') | actors('cart_add')) & actors('cart_read')
    assert len({x['path'] for x in groups['catalog_detail']}) == len(list(catalog()))
    assert len({x['path'] for x in groups['catalog_search']}) > len(list(catalog()))
    tracked = {x['trigger_body']['books'][0]['bookId'] for x in canaries[0]['trigger_pool']}
    assert len(tracked) == len(canaries[0]['trigger_pool']) and len(tracked) > 1
    assert tracked.isdisjoint({x['body']['books'][0]['bookId'] for x in groups['checkout']})
    http = Client(base)
    for cat, entries in groups.items():
        row = entries[0]
        data = json.loads(json.dumps(row.get('body')).replace('{{uuid}}', uuid.uuid4().hex).replace('{{seq}}', '1'))
        response = http.request(row['method'], row['path'], headers=row.get('headers'), body=data)
        assert response.status == row['expected_max_status'], (cat, response.status)
    probes = run_async_canary_probe(base, canaries, 1.0)
    assert probes['by_category']['checkout']['completed_count'] == 1, probes
    return len(rows), len(tracked), canaries


def main():
    from rsi_mono2esls.coord.checks import check_a2_workload
    assert check_a2_workload(prep.WS).ok
    server = LoopbackServer(('127.0.0.1', 0), Handler)
    server.reference = ReferenceService()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = prep.WS / 'tests' / 'functional' / 'run_tests.py'
            cmd = [sys.executable, '-B', str(runner), '--json-out', 'result.json', '--coverage-out', 'coverage.json',
                   '--async-timeout', '1.5']
            child_env = {**os.environ, 'BASE_URL': base, 'RSI_AUTH_MODE': 'custom_jwt', 'RSI_ENVELOPE_MODE': 'native'}
            subprocess.run(cmd, cwd=root, env=child_env, check=True, timeout=40)
            achieved = json.loads((root / 'coverage.json').read_text(encoding='utf-8'))
            expected = json.loads((prep.WS / 'storage' / 'monolith_profile.json').read_text(encoding='utf-8'))
            key = lambda x: (x['method'], x['path'], x['auth_required'])
            assert achieved['full_passing_coverage'] and {key(x) for x in achieved['endpoints']} == {key(x) for x in expected['endpoints']}
            server.reference.publish = False
            failure = subprocess.run(cmd, cwd=root, env=child_env, capture_output=True, timeout=40)
            assert failure.returncode == 1
            report = json.loads((root / 'result.json').read_text(encoding='utf-8'))
            assert any(x['name'] == 'core_checkout_and_async_ranking' and not x['passed'] for x in report['tests'])
            server.reference.publish = True
            # Fresh reference data, separate from the golden-fixture self-test.
            server.reference = ReferenceService()
            rows, distinct, canaries = check_render(base, root)
            from rsi_mono2esls.aws_ops.async_canary import run_async_canary_probe
            # A different, not-yet-consumed input must not pass when the worker is off, even
            # though the target already has ranked titles and checkout still commits an order.
            server.reference.publish = False
            failed_spec = {**canaries[0], 'timeout_s': 0.5, 'trigger_pool': canaries[0]['trigger_pool'][1:2]}
            result = run_async_canary_probe(base, [failed_spec], 1.0)['by_category']['checkout']
            assert result['triggered_count'] == 1 and result['completed_count'] == 0, result
            print(f'offline checks passed: {rows} scenario rows, {distinct} distinct cold probe inputs')
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
