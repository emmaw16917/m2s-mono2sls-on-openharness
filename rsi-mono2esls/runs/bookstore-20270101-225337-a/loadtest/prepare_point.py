"""Reset a dedicated Bookstore target and render open-loop requests for one point."""
import argparse
import hashlib
import json
import math
import os
import random
import re
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

sys.dont_write_bytecode = True
WS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WS / 'tests' / 'functional'), str(WS / 'seed_data')]
from auth_adapter import AuthAdapter
from catalog import catalog
from client import Client, eventually, query, status
from envelope_adapter import EnvelopeAdapter
from reset import DynamoReset, exported_keys, reset_postgres_from_env

DEFAULT_OUT = WS / 'loadtest' / 'rendered'
PROFILE = WS / 'storage' / 'workload_profile.json'


def store(path, obj, *, private=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600 if private else 0o644)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(obj, fh, ensure_ascii=False, separators=(',', ':'))
            fh.write('\n')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def point_secrets(base_url, directory, keys_file):
    suffix = hashlib.sha256(base_url.encode()).hexdigest()[:12]
    path = Path(keys_file) if keys_file else directory / f'keys_{suffix}.json'
    keys = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    if not isinstance(keys, dict) or keys.get('target', base_url) != base_url:
        raise ValueError('keys_file belongs to a different BASE_URL; use a separate handoff file')
    keys.setdefault('target', base_url)
    keys.setdefault('fixture_tag', uuid.uuid4().hex[:16])
    keys.setdefault('fixture_password', os.getenv('RSI_FIXTURE_PASSWORD') or ('Fixture-a2-' + uuid.uuid4().hex))
    keys.update(exported_keys())
    supplied = os.getenv('RSI_FIXTURE_API_KEYS_JSON')
    if supplied:
        keys['fixture_api_keys'] = json.loads(supplied)
    store(path, keys, private=True)
    return keys


def line(book, quantity=1):
    return {'bookId': book['id'], 'price': book['price'], 'quantity': quantity}


def ring(values, count):
    return (values[i % len(values)] for i in range(count))


def planned_count(weight, target_rps, duration_s, pool_size):
    return max(1, pool_size, math.ceil(target_rps * weight * duration_s * 1.2))


def detail_ring(books, rng):
    # Uniform catalog coverage plus a separate interleaved popularity tail (not just hot IDs).
    rows = list(books)
    rng.shuffle(rows)
    head = rows[:max(1, len(rows) // 8)]
    if len(rows) == 1:
        return rows
    return [row for i, book in enumerate(rows) for row in ([book, head[(i // 2) % len(head)]] if i % 2 == 0 else [book])]


def search_ring(books, rng):
    titles = list(dict.fromkeys(b['name'].rsplit(' / ', 1)[-1] for b in books if b.get('name')))
    categories = list(dict.fromkeys(b['category'] for b in books if b.get('category')))
    authors = list(dict.fromkeys(b['author'] for b in books if b.get('author')))
    topics = list(dict.fromkeys(b['name'].split()[0] for b in books if b.get('name', '').split()))
    if not titles:
        raise RuntimeError('catalog has no searchable titles')
    rng.shuffle(titles)
    broad = categories + authors + topics
    rng.shuffle(broad)
    paths = []
    for i, title in enumerate(titles):
        paths.append(query('/api/search', q=title))
        # Mix broad and author searches in the long-tail sequence; all actual catalog terms.
        if broad and (i < len(broad) or i % 3 == 0):
            paths.append(query('/api/search', q=broad[i % len(broad)]))
    return paths


def render_for_point(base_url, label, target_rps, duration_s=None, pool_size=None, out_dir=None,
                     skip_reset=False, *, duration=None, auth_mode=None, envelope_mode=None,
                     keys_file=None, workers=None):
    """Return (scenarios, canary_specs) and atomically publish the two labeled JSON arrays."""
    duration_s = float(duration_s if duration_s is not None else duration)
    target_rps = float(target_rps)
    pool_size = 0 if pool_size is None else int(pool_size)
    if not (math.isfinite(target_rps) and target_rps >= 0 and math.isfinite(duration_s) and duration_s > 0 and pool_size >= 0):
        raise ValueError('target RPS must be nonnegative, duration positive and pool-size nonnegative')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', label):
        raise ValueError('invalid point label')
    workers = int(workers if workers is not None else os.environ.get('RSI_PREP_WORKERS', '12'))
    if workers <= 0:
        raise ValueError('workers must be positive')
    out_dir = Path(out_dir) if out_dir is not None else DEFAULT_OUT
    profile = json.loads(PROFILE.read_text(encoding='utf-8'))
    weights = {c['category_id']: c['weight'] for c in profile['categories']}
    env = EnvelopeAdapter(envelope_mode or os.environ.get('RSI_ENVELOPE_MODE', 'native'))
    auth_mode = auth_mode or os.environ.get('RSI_AUTH_MODE', 'custom_jwt')
    base_url = Client(base_url).base_url
    keys = point_secrets(base_url, out_dir, keys_file)
    point_nonce = uuid.uuid4().hex[:16]
    rng = random.Random('track-b-bookstore:' + label)
    force = os.environ.get('RSI_FORCE_RESET') == '1'
    if force and skip_reset:
        raise ValueError('RSI_FORCE_RESET=1 conflicts with --skip-reset')

    def api():
        return Client(base_url)

    def acquire(alias, *, point_scope=False):
        email_prefix = 'point' if point_scope else 'seed'
        nonce = point_nonce if point_scope else keys['fixture_tag']
        email = f'a2.{email_prefix}.{nonce}.{alias}@example.com'
        password = keys['fixture_password']
        adapter = AuthAdapter(api(), env, auth_mode)
        key = keys.get('fixture_api_keys', {}).get(alias)
        actor = adapter.acquire(email, password, create=True, existing_ok=True, name='Fixture ' + alias, api_key=key)
        return email, actor

    catalog_email, catalog_actor = acquire('catalog')
    client = api()
    remote_pg = os.getenv('RSI_SSM_INSTANCE_ID') or os.getenv('RSI_DATABASE_URL')
    native = None if remote_pg else DynamoReset.connect(base_url)
    if native:
        try:
            if not catalog_actor.user_id:
                raise AssertionError('missing native user id')
            eventually(lambda: native.owns_user(catalog_actor.user_id, catalog_email), bool,
                       'target identity in the mapped native Users table', timeout=4.0)
        except AssertionError:
            native = None
            print('DynamoDB map not bound to the serving target; not writing to it', flush=True)
    reset_done = False
    if not skip_reset:
        if native:
            print('resetting native mutable benchmark tables', flush=True)
            native.reset()
            reset_done = True
        elif remote_pg:
            reset_done = bool(reset_postgres_from_env())
        else:
            print('HTTP-only fixture path: fresh mutable tenants; Bookstore exposes no global reset API', flush=True)
    if force and not reset_done:
        raise RuntimeError('RSI_FORCE_RESET=1 requires the correct DynamoDB map or a configured PostgreSQL/SSM reset; HTTP cannot reset Bookstore history and ranking')
    if native:
        native.seed_catalog()

    def get(path, actor):
        return status(client.request('GET', path, headers=actor.headers), 200, path)

    desired = {book['id'] for book in catalog()} if native else set()

    def get_books():
        return env.listing(get('/api/books', catalog_actor))

    if native:
        rows = eventually(get_books, lambda xs: desired.issubset({x.get('id') for x in xs}),
                          'native catalog seed visibility; verify target URLs and table mapping', timeout=18.0)
    else:
        rows = get_books()
    books = sorted((b for b in rows if isinstance(b, dict) and isinstance(b.get('id'), str) and b.get('id')
                    and b.get('name') and b.get('category') and type(b.get('price')) in (int, float) and b['price'] > 0),
                   key=lambda b: b['id'])
    by_id = {b['id']: b for b in books}
    if len(books) != len(by_id) or len(books) < 2:
        raise RuntimeError('target must expose a nonempty, usable catalog; load catalog through the target-specific deployment seed')
    if not native and len(books) < len(list(catalog())):
        print(f'HTTP fallback uses the full existing catalog ({len(books)} titles); deploy the 384-title seed for comparable measurements', flush=True)

    def read_rank():
        result = env.listing(get('/api/bestsellers', catalog_actor))
        if any(not isinstance(i, str) for i in result):
            raise RuntimeError('bestseller ranking must be a list of IDs')
        return result

    def post_order(actor, payload, http=None):
        return env.obj(status((http or client).request('POST', '/api/orders', body={'books': payload}, headers=actor.headers),
                              200, '/api/orders/fixture'))

    canary_defs = profile['async_canary_specs']
    if len(canary_defs) != 1:
        raise RuntimeError('this renderer implements the one declared Bookstore C4 edge')
    spec = canary_defs[0]
    capacity = int(spec['bounded_view_capacity'])
    before = set(read_rank())
    if len(before) >= capacity or before - by_id.keys():
        raise RuntimeError('async ranking has no safe capacity or has off-catalog entries; reset the target ranking before this point')
    shuffled = books.copy()
    rng.shuffle(shuffled)
    # At most eight pre-ranked main checkout titles; never buy a fresh title in main load.
    main_rank_ids = before or {b['id'] for b in shuffled[:min(8, max(1, len(books) // 3))]}
    cold_books = [b for b in shuffled if b['id'] not in main_rank_ids]
    headroom = min(capacity - len(main_rank_ids), len(cold_books))
    if headroom < 1:
        raise RuntimeError('no cold title with observable ranking capacity; reset/migrate the rankings before this point')
    if before != main_rank_ids:
        _, prime_actor = acquire('rank-prime', point_scope=not reset_done)
        post_order(prime_actor, [line(by_id[i]) for i in sorted(main_rank_ids - before)])
        eventually(read_rank, lambda rank: main_rank_ids.issubset(rank), 'main title async ranking priming', timeout=60.0)
    if set(read_rank()) != main_rank_ids:
        raise RuntimeError('unexpected writes to the ranking during preparation; use an isolated benchmark target')
    hot_books = [b for b in shuffled if b['id'] in main_rank_ids]

    def n(category):
        return planned_count(weights[category], target_rps, duration_s, pool_size)

    canary_horizon = max(duration_s, 240.0) if label.upper() == 'BURST' else duration_s
    # Keep one slot for a post-point functional smoke when the topology allows it.
    probe_capacity = max(1, headroom - 1)
    n_canary = min(probe_capacity, max(1, math.ceil(canary_horizon * float(spec['canary_rps']) * 1.2)))
    if label.upper() == 'L0' or target_rps == 0:
        n_canary = min(n_canary, 3)
    if label.upper() == 'GOLDEN':
        # Golden independently checks a cold book; its slot is not consumed by rendering.
        n_canary = 1

    actor_jobs = []
    # Stable reader fixtures across labels, including HTTP-only points where their carts persist.
    reader_books = [books[i::8][:8] or books for i in range(8)]
    for i, entries in enumerate(reader_books):
        actor_jobs.append((f'reader-{i}', entries, False))
    for i in range(8):
        actor_jobs.append((f'checkout-{i}', [], False))
    for group in ('cart_add', 'cart_update', 'cart_remove'):
        remaining = n(group)
        for i in range(math.ceil(remaining / len(books))):
            size = min(remaining, len(books))
            actor_jobs.append((f'{group.replace("_", "-")}-{i}', shuffled[:size] if group != 'cart_add' else [], not reset_done))
            remaining -= size
    for i, b in enumerate(cold_books[:n_canary]):
        actor_jobs.append((f'canary-{i}', [b], True))

    def setup(job):
        alias, items, point_scope = job
        email, actor = acquire(alias, point_scope=point_scope)
        http = api()
        if alias.startswith('reader-'):
            # Do not let measured checkouts extend a measured history. Reuse the same small history
            # in HTTP-only mode. Use an already-ranked title outside this buyer's read-cart lines.
            history = env.listing(status(http.request('GET', '/api/orders', headers=actor.headers), 200, '/api/orders'))
            if not history:
                selected = hot_books[int(alias.rsplit('-', 1)[1]) % len(hot_books)]
                post_order(actor, [line(selected)], http)
        return alias, email, actor, items

    print(f'preparing {len(actor_jobs)} independent buyer roles with {workers} workers', flush=True)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        prepared = {row[0]: row[1:] for row in ex.map(setup, actor_jobs)}
    if native:
        def native_rows():
            for _, actor, items in prepared.values():
                if actor.user_id:
                    for b in items:
                        yield {'customerId': actor.user_id, **line({**b, 'price': Decimal(str(b['price']))})}
        native.write('Cart', native_rows(), workers=workers)

    # Prepare HTTP fallbacks across individual cart keys, not sequentially per tenant.
    http_items = [(actor, b) for _, actor, items in prepared.values()
                  if not (native and actor.user_id) for b in items]
    local = threading.local()

    def fill_cart(item):
        actor, book = item
        if not hasattr(local, 'http'):
            local.http = api()
        status(local.http.request('POST', '/api/cart', body=line(book), headers=actor.headers), 200, '/api/cart/fixture')

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for _ in ex.map(fill_cart, http_items):
            pass

    def verified_reader(idx):
        _, actor, items = prepared[f'reader-{idx}']
        http = api()
        wanted = {b['id'] for b in items}
        def cart_rows():
            return env.listing(status(http.request('GET', '/api/cart', headers=actor.headers), 200, '/api/cart'))
        eventually(cart_rows, lambda rows: wanted.issubset({x.get('bookId') for x in rows}),
                   'reader cart visibility', timeout=16.0)
        def order_rows():
            return env.listing(status(http.request('GET', '/api/orders', headers=actor.headers), 200, '/api/orders'))
        eventually(order_rows, bool, 'reader history visibility', timeout=16.0)
        return actor, items

    with ThreadPoolExecutor(max_workers=workers) as ex:
        readers = list(ex.map(verified_reader, range(8)))

    checkout_actors = [prepared[f'checkout-{i}'][1] for i in range(8)]
    scenarios = []

    def emit(category, requests, once=False):
        requests = list(requests)
        if not requests:
            raise RuntimeError(f'no scenarios for {category}')
        share = weights[category] / len(requests)
        for method, path, actor, body, code in requests:
            entry = {'category_id': category, 'weight': share, 'method': method, 'path': path,
                     'expected_min_status': code, 'expected_max_status': code}
            if actor is not None:
                entry['headers'] = actor.headers
            if body is not None:
                entry['body'] = body
            if once:
                entry['one_shot'] = True
            scenarios.append(entry)

    def read(path, actor):
        return 'GET', path, actor, None, 200

    login_rows = []
    refresh_rows = []
    for i in range(8):
        email, actor, _ = prepared[f'reader-{i}']
        login_rows.append(('POST', '/api/auth/login', None, {'email': email, 'password': keys['fixture_password']}, 200))
        refresh = actor.refresh_token
        if not refresh:
            auth = AuthAdapter(api(), env, auth_mode)
            tokens = env.obj(status(auth.login(email, keys['fixture_password']), 200, 'fixture refresh credential'))
            refresh = tokens.get('refreshToken') or tokens.get('RefreshToken') or tokens.get('refresh_token')
        if not refresh:
            raise RuntimeError('refresh mix requires an actual credential from the baseline')
        refresh_rows.append(('POST', '/api/auth/refresh', None, {'refreshToken': refresh}, 200))
    dynamic_email = f'a2.traffic.{point_nonce}.{{{{uuid}}}}.{{{{seq}}}}@example.com'
    emit('auth_signup', [('POST', '/api/auth/register', None,
                          {'email': dynamic_email, 'name': 'New reader', 'password': keys['fixture_password']}, 201)])
    emit('auth_login', login_rows)
    emit('auth_refresh', refresh_rows)
    emit('account_read', (read('/api/auth/me', actor) for actor, _ in readers))
    categories = sorted({b['category'] for b in books})
    emit('catalog_browse', (read(path, readers[i % 8][0]) for i, path in enumerate(
        p for c in categories for p in ('/api/books', query('/api/books', category=c)))))
    emit('catalog_detail', (read('/api/books/' + quote(b['id'], safe=''), readers[i % 8][0])
                            for i, b in enumerate(detail_ring(books, rng))))
    emit('catalog_search', (read(path, readers[i % 8][0]) for i, path in enumerate(search_ring(books, rng))))
    emit('bestseller_browse', (read('/api/bestsellers', actor) for actor, _ in readers))
    emit('cart_read', (read(p, actor) for actor, items in readers for b in items
                       for p in ('/api/cart', '/api/cart/' + quote(b['id'], safe=''))))
    emit('order_history', (read('/api/orders', actor) for actor, _ in readers))
    for category, method in (('cart_add', 'POST'), ('cart_update', 'PUT'), ('cart_remove', 'DELETE')):
        def mutable_requests():
            for i, b in enumerate(ring(shuffled, n(category))):
                actor = prepared[f'{category.replace("_", "-")}-{i // len(books)}'][1]
                body = line(b) if method == 'POST' else {'bookId': b['id']}
                if method == 'PUT':
                    body['quantity'] = 2 + i % 3
                yield method, '/api/cart', actor, body, 200
        emit(category, mutable_requests(), once=True)
    # Buy-now checkout creates a server-generated order every time; there is no pre-existing order
    # or cart line to consume in this pool. Never send these writes to a measured history tenant.
    emit('checkout', [('POST', '/api/orders', actor, {'books': [line(b, 1 + (i % 4 == 0))]}, 200)
                      for i, (actor, b) in enumerate((a, b) for a in checkout_actors for b in hot_books)])
    pool = []
    for i, b in enumerate(cold_books[:n_canary]):
        _, actor, _ = prepared[f'canary-{i}']
        pool.append({'canary_book_id': b['id'], 'trigger_body': {'books': [line(b)]},
                     'trigger_headers': actor.headers, 'poll_headers': catalog_actor.headers})
    seconds = float(spec['timeout_s'])
    if seconds * float(spec['canary_rps']) >= 1:
        raise RuntimeError('canary streams for a bounded numeric delta must not overlap')
    canaries = [{**spec, 'trigger_pool': pool, 'max_triggers': len(pool)}]
    if set(weights) != {row['category_id'] for row in scenarios} or not math.isclose(math.fsum(r['weight'] for r in scenarios), 1):
        raise RuntimeError('rendered scenarios do not implement the frozen mix')
    store(out_dir / f'scenarios_{label}.json', scenarios, private=True)
    store(out_dir / f'canary_specs_{label}.json', canaries, private=True)
    print(f'{label}: {len(scenarios)} scenario rows; {len(pool)} unique cold canaries; {len(books)} catalog titles', flush=True)
    return scenarios, canaries


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--base-url', default=os.getenv('BASE_URL'))
    p.add_argument('--label', required=True)
    p.add_argument('--target-rps', type=float, required=True)
    p.add_argument('--duration', '--duration-s', dest='duration_s', type=float, required=True)
    p.add_argument('--pool-size', type=int, help='optional lower bound per mutable cart category, not a cap')
    p.add_argument('--out-dir', type=Path, default=DEFAULT_OUT)
    p.add_argument('--skip-reset', action='store_true')
    p.add_argument('--auth-mode', choices=AuthAdapter.MODES)
    p.add_argument('--envelope-mode')
    p.add_argument('--keys-file', type=Path)
    p.add_argument('--workers', type=int)
    args = p.parse_args(argv)
    if not args.base_url:
        p.error('use --base-url or BASE_URL')
    render_for_point(**vars(args))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
