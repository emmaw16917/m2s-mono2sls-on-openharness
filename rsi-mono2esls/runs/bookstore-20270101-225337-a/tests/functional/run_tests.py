"""Track B Bookstore contract runner (standard library only)."""
import argparse
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import quote

# A4/C3 execute this source in a read-only artifact scope.
sys.dont_write_bytecode = True
from auth_adapter import AuthAdapter
from client import Client, eventually, query, status
from envelope_adapter import EnvelopeAdapter


ROUTES = {
    'register': ('POST', '/api/auth/register', False),
    'login': ('POST', '/api/auth/login', False),
    'refresh': ('POST', '/api/auth/refresh', False),
    'me': ('GET', '/api/auth/me', True),
    'books': ('GET', '/api/books', True),
    'book': ('GET', '/api/books/:id', True),
    'cart': ('GET', '/api/cart', True),
    'cart_item': ('GET', '/api/cart/:bookId', True),
    'add': ('POST', '/api/cart', True),
    'update': ('PUT', '/api/cart', True),
    'remove': ('DELETE', '/api/cart', True),
    'history': ('GET', '/api/orders', True),
    'checkout': ('POST', '/api/orders', True),
    'ranking': ('GET', '/api/bestsellers', True),
    'search': ('GET', '/api/search', True),
}
# These framework landing/form routes are never considered protected resources.
PUBLIC_PATHS = frozenset({p for _, p, protected in ROUTES.values() if not protected} | {
    '/admin/login/', '/accounts/login/', '/accounts/signup/', '/accounts/register/',
    '/accounts/password_reset/', '/login', '/signup', '/register', '/password-reset',
    '/reset-password', '/forgot-password',
})
LEVELS = ('L-Core', 'L-Sec', 'L-Strict')


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def password():
    return 'Test-a2-' + uuid.uuid4().hex


class Suite:
    def __init__(self, client, envelopes, auth, wait_s):
        self.client, self.env, self.auth, self.wait_s = client, envelopes, auth, wait_s
        self.case_hits = set()
        self.actor_password = password()
        self.missing = 'missing-a2-' + uuid.uuid4().hex

    def hit(self, route, response):
        self.case_hits.add(route)
        return response

    def path(self, route, *, ident=None, params=None):
        path = ROUTES[route][1]
        if ':' in path:
            check(ident is not None, f'{route}: missing fixture id')
            path = path.split(':')[0] + quote(str(ident), safe='')
        return query(path, **params) if params else path

    def call(self, route, actor=None, *, ident=None, params=None, body=None, headers=None, timeout=15):
        return self.hit(route, self.client.request(
            ROUTES[route][0], self.path(route, ident=ident, params=params), body=body, timeout=timeout,
            headers={**(actor.headers if actor else {}), **(headers or {})}))

    def data(self, route, actor=None, *, code=200, **kwargs):
        return status(self.call(route, actor, **kwargs), code, route)

    def listed(self, route, actor=None, **kwargs):
        return self.env.listing(self.data(route, actor, **kwargs))

    def obj(self, route, actor=None, **kwargs):
        return self.env.obj(self.data(route, actor, **kwargs))

    def rejects(self, response, code, route):
        return self.env.error(status(response, code, route))

    def account(self, *, name=None):
        email = f'a2.functional.{uuid.uuid4().hex}@example.com'
        response = self.hit('register', self.auth.register(email, self.actor_password, name))
        data = self.env.obj(status(response, 201, 'registration'))
        actor = self.auth.acquire(email, self.actor_password, response=response)
        return email, data, actor

    def logged_in(self, email):
        response = eventually(lambda: self.hit('login', self.auth.login(email, self.actor_password)),
                              lambda r: r.status != 401, 'registered account login', timeout=self.wait_s)
        data = self.env.obj(status(response, 200, 'login'))
        return data, self.auth.acquire(email, self.actor_password, response=response)

    def current(self, actor):
        def read():
            return self.call('me', actor)
        r = eventually(read, lambda resp: resp.status != 404, 'current user visibility', timeout=self.wait_s)
        obj = self.env.obj(status(r, 200, 'me')).get('user')
        check(isinstance(obj, dict) and isinstance(obj.get('userId'), str) and obj['userId'], 'expected user with id')
        check('password' not in obj, 'response disclosed password field')
        return obj

    def books(self, actor):
        rows = self.listed('books', actor)
        check(rows and all(isinstance(b, dict) and b.get('id') for b in rows), 'seeded catalog required')
        return sorted(rows, key=lambda b: b['id'])

    @staticmethod
    def line(book, quantity=1):
        check(type(book.get('price')) in (int, float) and book['price'] > 0, 'expected positive book price')
        return {'bookId': book['id'], 'quantity': quantity, 'price': book['price']}

    def cart_item(self, actor, book_id, quantity):
        r = eventually(lambda: self.call('cart_item', actor, ident=book_id),
                       lambda r: r.status != 404 and (r.status != 200 or self.env.obj(r.data).get('quantity') == quantity),
                       'cart item/quantity', timeout=self.wait_s)
        obj = self.env.obj(status(r, 200, 'cart item'))
        check(obj.get('bookId') == book_id and obj.get('quantity') == quantity, 'wrong cart line')
        return obj

    def cart_absent(self, actor, book_id):
        resp = eventually(lambda: self.call('cart_item', actor, ident=book_id), lambda r: r.status != 200,
                          'cart line removal', timeout=self.wait_s)
        self.rejects(resp, 404, 'removed cart item')

    def core_auth_roundtrip(self):
        email, signup, _ = self.account(name='A2 Reader')
        registered = signup.get('user') or {}
        check(registered.get('email') == email and registered.get('name') == 'A2 Reader', 'wrong registered user')
        logged, actor = self.logged_in(email)
        check(logged.get('user', {}).get('userId') == registered.get('userId'), 'login returned a different identity')
        check(self.current(actor).get('email') == email, 'bearer did not resolve to the registered reader')
        refresh = actor.refresh_token or logged.get('refreshToken')
        check(isinstance(refresh, str) and refresh, 'public login must provide a refresh credential')
        result = self.hit('refresh', self.auth.refresh(refresh))
        status(result, 200, 'refresh')
        renewed = self.auth.acquire(email, self.actor_password, response=result)
        check(self.current(renewed)['userId'] == registered.get('userId'), 'renewed credentials lost owner identity')

    def core_catalog(self):
        _, _, actor = self.account()
        book = self.books(actor)[0]
        got = self.obj('book', actor, ident=book['id'])
        check(all(got.get(k) == book.get(k) for k in ('id', 'name', 'author', 'category', 'price')),
              'book detail and catalog disagree')
        category = book.get('category')
        check(isinstance(category, str) and category, 'catalog row has no category')
        rows = eventually(lambda: self.listed('books', actor, params={'category': category}),
                          lambda rows: any(b.get('id') == book['id'] for b in rows),
                          'category index visibility', timeout=self.wait_s)
        check(all(row.get('category') == category for row in rows), 'category browse returned a different category')
        results = self.obj('search', actor, params={'q': book['name'].swapcase()})
        hits = results.get('hits')
        check(isinstance(hits, list) and results.get('total') == len(hits), 'invalid search total/hits envelope')
        check(any(h.get('_source', {}).get('id') == book['id'] for h in hits), 'case-insensitive search missed title')
        for key in ('author', 'category'):
            term = book.get(key)
            check(isinstance(term, str) and term, f'catalog row missing {key}')
            matches = self.obj('search', actor, params={'q': term.upper()})
            hits = matches.get('hits')
            check(isinstance(hits, list) and matches.get('total') == len(hits)
                  and any(hit.get('_source', {}).get('id') == book['id'] for hit in hits),
                  f'case-insensitive search missed {key}')

    def core_cart_crud(self):
        _, _, actor = self.account()
        book = self.books(actor)[0]
        line = self.line(book)
        check(self.listed('cart', actor) == [], 'new account should have an empty cart')
        self.obj('add', actor, body=line)
        check(self.cart_item(actor, book['id'], 1).get('price') == book['price'], 'cart price did not round-trip')
        self.obj('update', actor, body={'bookId': book['id'], 'quantity': 3})
        self.cart_item(actor, book['id'], 3)
        rows = eventually(lambda: self.listed('cart', actor),
                          lambda xs: any(b.get('bookId') == book['id'] and b.get('quantity') == 3 for b in xs),
                          'updated line in cart list', timeout=self.wait_s)
        check(len(rows) == 1, 'cart mutation duplicated a line')
        self.obj('remove', actor, body={'bookId': book['id']})
        self.cart_absent(actor, book['id'])

    def core_checkout_and_async_ranking(self):
        _, _, actor = self.account()
        check(self.listed('history', actor) == [], 'new buyer should have empty order history')
        before = self.listed('ranking', actor)
        check(len(before) < 20, 'C4 requires a reset or a ranking with spare Top-20 capacity')
        titles = [row for row in reversed(self.books(actor)) if row['id'] not in before]
        check(len(titles) >= 2, 'need two unranked catalog fixtures')
        chosen, keep = titles[:2]
        line = self.line(chosen, 2)
        self.obj('add', actor, body=line)
        self.obj('add', actor, body=self.line(keep))
        self.cart_item(actor, chosen['id'], 2)
        self.cart_item(actor, keep['id'], 1)
        order_id = self.obj('checkout', actor, body={'books': [line]}).get('orderId')
        check(isinstance(order_id, str) and order_id, 'checkout did not return a new order ID')
        # Actual async side effect, not the synchronous order record. Only public reads after the trigger.
        eventually(lambda remaining: self.listed('ranking', actor, headers={'X-RSI-Canary': '1'},
                                                   timeout=min(10.0, remaining)),
                   lambda xs: chosen['id'] in xs, 'checkout book to enter the public bestseller ranking',
                   timeout=self.wait_s, interval=0.4, pass_remaining=True)
        history = eventually(lambda: self.listed('history', actor),
                             lambda rows: any(r.get('orderId') == order_id for r in rows),
                             'new order in owner history', timeout=self.wait_s)
        order = next(r for r in history if r.get('orderId') == order_id)
        check(order.get('books') == [line] and order.get('customerId') == self.current(actor)['userId'],
              'order did not retain buyer and line payload')
        check(type(order.get('orderDate')) in (int, float) and order['orderDate'] > 0, 'order date missing')
        self.cart_absent(actor, chosen['id'])
        self.cart_item(actor, keep['id'], 1)

    def sec_auth_boundary(self):
        _, _, actor = self.account()
        book = self.books(actor)[0]
        bodies = {
            'add': self.line(book), 'update': {'bookId': book['id'], 'quantity': 2},
            'remove': {'bookId': book['id']}, 'checkout': {'books': [self.line(book)]},
        }
        for route, (method, canonical, protected) in ROUTES.items():
            if not protected or canonical in PUBLIC_PATHS:
                continue
            path = self.path(route, ident=book['id'], params={'q': book['name']} if route == 'search' else None)
            response = self.hit(route, self.client.anonymous(method, path, body=bodies.get(route)))
            self.rejects(response, (401, 403), f'anonymous {method} {canonical}')
        self.current(actor)
        self.books(actor)
        if self.auth.mode in ('custom_jwt', 'cognito'):
            self.rejects(self.call('me', headers={'Authorization': 'Bearer not-a-token'}), (401, 403), 'malformed bearer')

    def sec_owner_isolation(self):
        _, _, a = self.account()
        _, _, b = self.account()
        check(self.current(a)['userId'] != self.current(b)['userId'], 'same identity used for both buyers')
        book = self.books(a)[0]
        self.obj('add', a, body=self.line(book, 1))
        self.cart_item(a, book['id'], 1)
        check(not self.listed('cart', b), 'cart data crossed buyer boundary')
        self.rejects(self.call('cart_item', b, ident=book['id']), 404, 'book present only in other buyer cart')
        self.obj('add', b, body=self.line(book, 4))
        self.cart_item(b, book['id'], 4)
        self.cart_item(a, book['id'], 1)
        self.obj('remove', b, body={'bookId': book['id']})
        self.cart_absent(b, book['id'])
        self.cart_item(a, book['id'], 1)
        # Reuse a ranked title when available so this security test doesn't consume another Top-20 slot.
        ranked = set(self.listed('ranking', a))
        title = next((t for t in self.books(a) if t['id'] in ranked), book)
        order_id = self.obj('checkout', a, body={'books': [self.line(title)]}).get('orderId')
        check(isinstance(order_id, str) and order_id, 'expected a created order')
        eventually(lambda: self.listed('history', a), lambda rows: any(r.get('orderId') == order_id for r in rows),
                   'owner history', timeout=self.wait_s)
        check(self.listed('history', b) == [], 'buyer received another buyer’s order history')

    def strict_auth_errors(self):
        for route, body in (
            ('register', {}), ('register', {'email': 'bad-email', 'password': self.actor_password}),
            ('register', {'email': f'short.{uuid.uuid4().hex}@example.com', 'password': 'abc'}),
            ('login', {}), ('refresh', {}),
        ):
            self.rejects(self.hit(route, self.auth.bad_request(route, body)), 400, route)
        email, payload, actor = self.account()
        self.logged_in(email)  # confirms the email index is visible before testing conflict
        self.rejects(self.hit('register', self.auth.register(email, self.actor_password)), 409, 'duplicate email')
        self.rejects(self.hit('login', self.auth.login(email, 'incorrect-' + uuid.uuid4().hex)), 401, 'wrong password')
        self.rejects(self.hit('refresh', self.auth.refresh('not-a-refresh-token')), 401, 'invalid refresh')
        check(payload.get('user', {}).get('name') == email.split('@')[0], 'default name is not email local part')
        self.current(actor)

    def strict_resource_errors(self):
        _, _, actor = self.account()
        for route, kwargs, code in (
            ('book', {'ident': self.missing}, 404), ('cart_item', {'ident': self.missing}, 404),
            ('search', {}, 400), ('add', {'body': {'bookId': self.missing, 'price': 1}}, 400),
            ('update', {'body': {'bookId': self.missing, 'quantity': 0}}, 400), ('remove', {'body': {}}, 400),
            ('checkout', {'body': {'books': []}}, 400), ('checkout', {'body': {'books': 'not an array'}}, 400),
        ):
            self.rejects(self.call(route, actor, **kwargs), code, route)
        self.obj('remove', actor, body={'bookId': self.missing})  # DynamoDB delete of absent line is idempotent
        self.rejects(self.call('cart_item', actor, ident=self.missing), 404, 'idempotent deletion did not create a line')
        self.listed('ranking', actor)  # native list envelope (not a score map)
        result = self.obj('search', actor, params={'q': self.missing})
        check(result.get('total') == 0 and result.get('hits') == [], 'empty search is 200 with zero hits')

    def strict_rank_shape(self):
        _, _, actor = self.account()
        ranked = self.listed('ranking', actor)
        check(len(ranked) <= 20 and all(isinstance(i, str) and i for i in ranked) and len(set(ranked)) == len(ranked),
              'ranking must contain at most 20 distinct book identifiers')


CASES = {
    'L-Core': ('core_auth_roundtrip', 'core_catalog', 'core_cart_crud', 'core_checkout_and_async_ranking'),
    'L-Sec': ('sec_auth_boundary', 'sec_owner_isolation'),
    'L-Strict': ('strict_auth_errors', 'strict_resource_errors', 'strict_rank_shape'),
}


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--base-url', default=os.getenv('BASE_URL'))
    p.add_argument('--json-out', default=os.path.join(tempfile.gettempdir(), f'bookstore-a2-report-{os.getpid()}.json'))
    p.add_argument('--coverage-out', default=os.path.join(tempfile.gettempdir(), f'bookstore-a2-coverage-{os.getpid()}.json'))
    p.add_argument('--level', choices=(*LEVELS, 'all'), default='all')
    p.add_argument('--auth-mode', choices=AuthAdapter.MODES, default=os.getenv('RSI_AUTH_MODE', 'custom_jwt'))
    p.add_argument('--envelope-mode', default=os.getenv('RSI_ENVELOPE_MODE', 'native'))
    p.add_argument('--async-timeout', type=float, default=60.0)
    args = p.parse_args(argv)
    if not args.base_url or not (0 < args.async_timeout <= 60):
        p.error('use --base-url or BASE_URL and an async timeout within (0, 60] seconds')
    args.json_out, args.coverage_out = (Path(os.path.abspath(x)) for x in (args.json_out, args.coverage_out))
    if args.json_out == args.coverage_out:
        p.error('report output and coverage output must be distinct')
    return args


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def main(argv=None):
    args = parse_args(argv)
    env = EnvelopeAdapter(args.envelope_mode)
    client = Client(args.base_url)
    suite = Suite(client, env, AuthAdapter(client, env, args.auth_mode), args.async_timeout)
    results = []
    coverage = {key: [] for key in ROUTES}
    selected = LEVELS if args.level == 'all' else (args.level,)
    for level in selected:
        for name in CASES[level]:
            suite.case_hits.clear()
            start = time.monotonic()
            err = None
            try:
                getattr(suite, name)()
            except Exception as exc:
                err = str(exc) if isinstance(exc, AssertionError) else type(exc).__name__
            for route in suite.case_hits:
                coverage[route].append({'test': name, 'level': level, 'passed': err is None})
            results.append({'name': name, 'level': level, 'passed': err is None, 'error': err,
                            'duration_s': round(time.monotonic() - start, 4)})
            print(f'{level:8} {name}: ' + ('PASS' if err is None else f'FAIL ({err})'))
    rows = [{'method': method, 'path': path, 'auth_required': auth, 'covered': bool(coverage[key]),
             'passing': any(x['passed'] for x in coverage[key]), 'tests': coverage[key]}
            for key, (method, path, auth) in ROUTES.items()]
    n_covered = sum(x['covered'] for x in rows)
    coverage_ok = n_covered == len(rows) and all(x['passing'] for x in rows)
    cov = {'total_endpoints': len(rows), 'covered_endpoints': n_covered,
           'coverage_pct': n_covered / len(rows) * 100, 'full_passing_coverage': coverage_ok, 'endpoints': rows}
    n_failed = sum(not r['passed'] for r in results)
    success = n_failed == 0 and (coverage_ok or args.level != 'all')
    write_json(args.json_out, {'ok': success, 'total': len(results), 'passed': len(results) - n_failed,
                               'failed': n_failed, 'levels': selected, 'coverage_pct': cov['coverage_pct'], 'tests': results})
    write_json(args.coverage_out, cov)
    print(f'{len(results) - n_failed}/{len(results)} tests passed; {n_covered}/{len(rows)} routes exercised')
    return 0 if success else 1


if __name__ == '__main__':
    raise SystemExit(main())
