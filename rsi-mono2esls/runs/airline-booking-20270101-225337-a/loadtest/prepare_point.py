#!/usr/bin/env python3
"""Reset and render V11 airline open-loop scenarios and C4 canary pools for one point."""
import argparse
import copy
import json
import math
import os
import random
import re
import secrets
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urlencode

sys.dont_write_bytecode = True
WS = Path(__file__).resolve().parents[1]
for directory in (WS / 'tests/functional', WS / 'seed_data'):
    sys.path.insert(0, str(directory))
from auth_adapter import AuthAdapter
from envelope_adapter import EnvelopeAdapter
from fixtures import booking, generate, point_user, read_catalog, static_bookings
from http_client import Client, expect
from reset import get_keys, reset_for_point, user_item, write_keys

DEFAULT_OUT = Path(__file__).resolve().parent / 'rendered'


def component(s):
    return quote(str(s), safe='')


def read_json(file):
    return json.loads(file.read_text(encoding='utf-8'))


def dump(file, obj):
    # Scenarios and canaries contain bearer headers. Use restricted creation on POSIX.
    temp = file.with_suffix('.tmp')
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(obj, stream, separators=(',', ':'), allow_nan=False)
            stream.write('\n')
        os.replace(temp, file)
    finally:
        temp.unlink(missing_ok=True)


def unique_workset(values, rng):
    rng.shuffle(values)
    # Full catalog coverage first; subsequent visits weight the head without dropping the long tail.
    hot = values[:max(1, len(values)//5)]
    result = values + hot * 3
    rng.shuffle(result)
    return result


class Preparation:
    def __init__(self, base_url, keys, catalog, auth_mode, envelope_mode, workers, db, nonce):
        self.client, self.envelope = Client(base_url), EnvelopeAdapter(envelope_mode)
        self.auth = AuthAdapter(self.call, self.envelope, auth_mode)
        self.keys, self.catalog, self.workers, self.db, self.nonce = keys, catalog, workers, db, nonce

    def call(self, method, path, body=None, headers=None, status=200):
        reply = self.client.send(method, path, body, headers, timeout=30)
        expect(reply, status)
        return reply

    def obj(self, method, path, body=None, headers=None, status=200):
        return self.envelope.object(self.call(method, path, body, headers, status).body)

    def setup(self, n_canary):
        buyer_creds = self.keys['buyers']
        reader_creds = self.keys['readers']
        aux_creds = self.keys['auxiliary']
        stable = [self.keys['admin'], *buyer_creds, *reader_creds, *aux_creds]
        if len({r['sub'] for r in stable}) != len(stable):
            raise ValueError('admin, buyer, history-reader and one-shot auxiliary identities must be distinct')
        if self.auth.mode in ('api_key', 'cognito') and self.keys.get('canary_users'):
            canary_creds = self.keys['canary_users'][:n_canary]
            if len(canary_creds) != n_canary:
                raise ValueError('Supply at least one distinct canary_users identity per planned trigger')
            if len({r['sub'] for r in canary_creds}) != n_canary or (
                {r['sub'] for r in canary_creds} & {r['sub'] for r in stable}
            ):
                raise ValueError('Canary identities must be distinct from one another and from the main mix')
            provision = []
        else:
            canary_creds = [point_user(self.nonce, i) for i in range(n_canary)]
            provision = canary_creds
        if self.db and provision and self.auth.mode == 'custom_jwt':
            self.db.put_many({'users': [user_item(u) for u in provision]})
        else:
            with ThreadPoolExecutor(max_workers=self.workers) as exe:
                list(exe.map(self.auth.register, provision))

        def acquire(row):
            if self.db or row['sub'] not in managed or self.auth.mode == 'api_key' or row.get('access_token'):
                return self.auth.acquire(row)
            # Reuse persistent static identities. A successful login already has the fresh token.
            issued = self.auth.login(row, status=(200, 401))
            if issued.status == 401:
                self.auth.register(row)
                issued = None
            return self.auth.acquire(row, response=issued)

        managed = {row['sub'] for row in buyer_creds + reader_creds + aux_creds}
        all_creds = stable + canary_creds
        with ThreadPoolExecutor(max_workers=self.workers) as exe:
            self.identities = dict(zip((r['sub'] for r in all_creds), exe.map(acquire, all_creds)))
        self.admin = self.identities[self.keys['admin']['sub']]
        self.buyers = [self.identities[r['sub']] for r in buyer_creds]
        self.readers = [self.identities[r['sub']] for r in reader_creds]
        self.aux = [self.identities[r['sub']] for r in aux_creds]
        self.canaries = [self.identities[r['sub']] for r in canary_creds]
        # Confirm the bearer works across requests; no placeholder refresh tokens.
        assert self.obj('GET', '/auth/me', headers=self.buyers[0].headers)['sub'] == self.buyers[0].sub

    def validate_catalog(self):
        terms = self.catalog['search']
        if not terms or any(not t.get('ids') for t in terms):
            raise ValueError('catalog_file needs nonempty search cohorts with all seed flight IDs')

        def check(t):
            query = urlencode({k: t[k] for k in ('departureCode', 'arrivalCode', 'departureDate')})
            response = self.call('GET', '/flights/search?' + query)
            found = {r.get('id') for r in self.envelope.items(response.body, 'flights')}
            if not set(t['ids']).issubset(found):
                raise RuntimeError('HTTP catalog does not match the isolated seed; install the seed or supply --catalog-file')

        with ThreadPoolExecutor(max_workers=self.workers) as exe:
            # HTTP-only schemas have unknown storage; validate the complete browse workset by API.
            list(exe.map(check, terms if not self.db else [terms[0], terms[len(terms)//2], terms[-1]]))
        self.obj('GET', '/flights/' + component(self.catalog['functional']['id']))

    def booking_pools(self, count):
        total = count['booking_confirm'] + count['booking_cancel']
        lane = self.catalog['lanes']['aux']
        if not lane:
            raise ValueError('missing aux flight lane')
        point = [(f'a2-transition-{self.nonce}-{i}', self.aux[i % len(self.aux)], lane[i % len(lane)],
                  f'a2-refund-{self.nonce}-{i}') for i in range(total)]
        if self.db:
            # Reserve inventory for all pre-existing transitions, including the cancellable holds.
            # The aux lane is isolated from both checkout and standalone seat traffic.
            held = Counter(fid for _, _, fid, _ in point)
            flights = []
            for original in generate()[0]:
                if original['id'] in held:
                    fid = original['id']
                    maximum = max(original['maximumSeating'], 2 * held[fid])
                    flights.append(dict(original, maximumSeating=maximum, seatCapacity=maximum - held[fid]))
            if len(flights) != len(held):
                raise ValueError('aux lane does not match the directly seeded DynamoDB catalog')
            states = ['UNCONFIRMED'] * count['booking_confirm'] + ['CONFIRMED'] * count['booking_cancel']
            self.db.put_many({'flight': flights, 'booking': [booking(bid, who.sub, fid, state, charge)
                             for (bid, who, fid, charge), state in zip(point, states)]})
            history = static_bookings(self.catalog, self.keys)
            rows = [(r['id'], self.identities[r['customer']]) for r in history]
        else:
            # Prepared via normal successful checkout. The same IDs are never used for both transitions.
            def create(task):
                _, who, fid, charge = task
                r = self.obj('POST', '/bookings', {'outboundFlightId': fid, 'chargeId': charge}, who.headers, 201)
                return r['bookingId'], who, fid, charge

            def reader_history(user):
                route = '/customers/' + component(user.sub) + '/bookings'
                existing = self.envelope.items(self.call('GET', route, headers=user.headers).body, 'bookings')
                if existing:
                    return [(row['id'], user) for row in existing]
                # One stable, isolated historical booking per user on a fresh HTTP-only deployment.
                index = reader_index[user.sub]
                flight_id = lane[index % len(lane)]
                bid, *_ = create((None, user, flight_id, 'a2-history-' + self.nonce + '-' + str(index)))
                return [(bid, user)]

            reader_index = {u.sub: i for i, u in enumerate(self.readers)}
            with ThreadPoolExecutor(max_workers=self.workers) as exe:
                history_groups = list(exe.map(reader_history, self.readers))
                rows = [item for group in history_groups for item in group]
                point = list(exe.map(create, point))
        return point[:count['booking_confirm']], point[count['booking_confirm']:], rows

    def warm_payments(self, n):
        refunds = [f'a2-payment-refund-{self.nonce}-{i}' for i in range(n)]
        reads = [f'a2-payment-read-{i:03d}' for i in range(len(self.readers) * 2)]
        # Deployment must use simulated payments. No external Stripe call belongs to this workload.
        def collect(charge):
            self.call('POST', '/payments/collect', {'chargeId': charge})
            return charge
        with ThreadPoolExecutor(max_workers=self.workers) as exe:
            list(exe.map(collect, reads + refunds))
            list(exe.map(lambda c: self.call('GET', '/payments/' + component(c)), reads))
        return reads, refunds


def render_for_point(base_url, label, target_rps, duration_s, pool_size=0, out_dir=None, skip_reset=False,
                     *, auth_mode='custom_jwt', envelope_mode='native', keys_file=None, catalog_file=None, workers=16):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', label):
        raise ValueError('label must use only alphanumeric characters, underscore and hyphen')
    if not math.isfinite(target_rps) or not math.isfinite(duration_s) or target_rps < 0 or duration_s <= 0:
        raise ValueError('target_rps must be finite and nonnegative and duration must be finite and positive')
    if workers < 1 or pool_size < 0:
        raise ValueError('workers must be positive and pool-size nonnegative')
    out = Path(out_dir) if out_dir is not None else DEFAULT_OUT
    out.mkdir(parents=True, exist_ok=True)
    paths = (out / f'scenarios_{label}.json', out / f'canary_specs_{label}.json')
    keys_out = out / f'keys_{label}.json'
    for path in (*paths, keys_out):
        path.unlink(missing_ok=True)  # fail closed rather than leave a stale JWT/pool from an old point
    keys = get_keys(keys_file)
    catalog = read_catalog(catalog_file)
    profile = read_json(WS / 'storage/workload_profile.json')
    weights = {c['category_id']: c['weight'] for c in profile['categories']}
    nonce = secrets.token_hex(6)
    rng = random.Random(label)
    specs = copy.deepcopy(profile['async_canary_specs'])
    sizes = [max(3, math.ceil(float(s['canary_rps']) * duration_s * 1.2)) for s in specs]
    # Shards use disjoint one-shot pools, with power-of-two/odd/short windows handled without tiny caps.
    shards = max(1, min(10, math.ceil(target_rps / 80)))
    count = {cid: max(shards, pool_size, math.ceil(target_rps * w * duration_s * 1.2)) for cid, w in weights.items()}
    # Small/short points still need enough one-shot rows to survive category-selection variance.
    for cid in ('booking_confirm', 'booking_cancel', 'payment_write'):
        expected = target_rps * weights[cid] * duration_s
        count[cid] = max(count[cid], math.ceil(expected + 4 * math.sqrt(expected) + shards))
    check_counts = {'checkout': count['booking_create'], 'reserve': max(shards, count['seat_inventory']//2),
                    'release': max(shards, math.ceil(count['seat_inventory']/2)), 'canary': sum(sizes)}
    capacity = {role: math.ceil(n / len(catalog['lanes'][role])) for role, n in check_counts.items()}
    mode, db = reset_for_point(base_url, keys, workers, skip_reset, capacity=capacity)
    if mode.startswith('http_only') and not skip_reset:
        remote = os.getenv('RSI_REMOTE_RESET_CMD')
        if remote:
            # Explicitly configured by the caller (not received from target responses).
            env = {**os.environ, 'BASE_URL': base_url, 'RSI_LOAD_POINT': label, 'RSI_FORCE_RESET': '1'}
            subprocess.run(remote if os.name == 'nt' else shlex.split(remote), env=env, check=True, timeout=540)
            mode = 'http_only_after_remote_reset'
        elif os.getenv('RSI_FORCE_RESET') == '1':
            raise RuntimeError('This API cannot delete bookings/users. Under RSI_FORCE_RESET supply a compatible '
                               'datastore reset or RSI_REMOTE_RESET_CMD; refusing to reuse dirty state')
        else:
            print('HTTP-only: no destructive reset available; use only with a fresh or externally restored benchmark target.', flush=True)
    prepare = Preparation(base_url, keys, catalog, auth_mode, envelope_mode, workers, db, nonce)
    prepare.validate_catalog()

    prepare.setup(sum(sizes))
    confirms, cancels, history = prepare.booking_pools(count)
    pay_count = 2 * math.ceil(max(2 * shards, count['payment_write']) / 2)
    pay_read, refunds = prepare.warm_payments(pay_count // 2)
    buyers, readers, admin = prepare.buyers, prepare.readers, prepare.admin
    lanes = catalog['lanes']
    scenarios = []

    def row(method, path, body=None, user=None, status=200, once=False):
        item = {'method': method, 'path': path, 'expected_min_status': status, 'expected_max_status': status}
        if body is not None:
            item['body'] = body
        if user is not None:
            item['headers'] = user.headers
        if once:
            item['one_shot'] = True
        return item

    def add(cid, *splits):
        for share, rows in splits:
            if not rows:
                raise RuntimeError(f'empty workset for {cid}')
            weight = weights[cid] * share / len(rows)
            scenarios.extend(dict(r, category_id=cid, weight=weight) for r in rows)

    terms = unique_workset(list(catalog['search']), rng)
    flights = unique_workset([fid for term in catalog['search'] for fid in term['ids']], rng)
    add('flight_search', (1, [row('GET', '/flights/search?' + urlencode({k: t[k] for k in ('departureCode', 'arrivalCode', 'departureDate')})) for t in terms]))
    add('flight_detail', (1, [row('GET', '/flights/' + component(fid)) for fid in flights]))

    seat_jobs = [(role, fid) for role in check_counts
                 for fid in (lanes[role][:1] if db and not skip_reset else lanes[role])]

    def seat_check(job):
        role, flight_id = job
        need = capacity[role]
        f = prepare.obj('GET', '/flights/' + component(flight_id))
        room = f['maximumSeating'] - f['seatCapacity'] if role == 'release' else f['seatCapacity']
        if room < need:
            raise RuntimeError(f'{role} inventory cannot support this point: need {need} seats per flight, have {room}')

    with ThreadPoolExecutor(max_workers=workers) as exe:
        list(exe.map(seat_check, seat_jobs))

    seats_by_method = [[row('POST', f'/flights/{component(lanes[role][i % len(lanes[role])])}/{role}')
                        for i in range(check_counts[role])] for role in ('reserve', 'release')]
    # Assign category splits explicitly; a mixed category's weights still sum to the declared weight.
    a, b = seats_by_method
    add('seat_inventory', (0.5, a), (0.5, b))
    # Checkout generates unique charge and booking IDs on every request. Keep all checkout
    # lanes and accounts in the pool; no pre-created booking fixture is needed for checkout.
    checkout_pool = max(len(lanes['checkout']), len(buyers), shards)
    add('booking_create', (1, [row('POST', '/bookings', {'outboundFlightId': lanes['checkout'][i % len(lanes['checkout'])],
                                'chargeId': 'a2-checkout-' + nonce + '-{{uuid}}'}, buyers[i % len(buyers)], 201)
                               for i in range(checkout_pool)]))
    add('booking_detail', (1, [row('GET', '/bookings/' + component(bid), user=who) for bid, who in unique_workset(history[:], rng)]))
    for transition, fixtures in [('confirm', confirms), ('cancel', cancels)]:
        add('booking_' + transition, (1, [row('POST', f'/bookings/{component(bid)}/{transition}', user=who, once=True) for bid, who, *_ in fixtures]))
    add('booking_history', (1, [row('GET', f'/customers/{component(who.sub)}/bookings' + suffix, user=who)
                                for who in readers for suffix in ('', '?status=CONFIRMED')]))
    add('loyalty_read', (1, [row('GET', '/loyalty/' + component(u.sub), user=u) for u in readers]))
    add('loyalty_award', (1, [row('POST', f'/loyalty/{component(readers[i % len(readers)].sub)}/points',
                               {'points': 10 + i % 91}, admin) for i in range(count['loyalty_award'])]))
    add('payment_write', (0.5, [row('POST', '/payments/collect', {'chargeId': 'a2-capture-' + nonce + '-{{uuid}}'}, once=True)
                                for _ in range(pay_count - len(refunds))]),
        (0.5, [row('POST', '/payments/refund', {'chargeId': charge}, once=True) for charge in refunds]))
    add('payment_detail', (1, [row('GET', '/payments/' + component(charge)) for charge in pay_read]))
    # The load driver samples categories by total weight but consumes their rows at equal frequency.
    # Materialize the 2:2:1 ratio in the row counts (not just their weights).
    n_reg = max(shards, math.ceil(count['auth_identity'] * 0.20), math.ceil(len(buyers) / 2))
    login_pool = [row('POST', prepare.auth.login_path, prepare.auth.password_body(keys['buyers'][i % len(buyers)]))
                  for i in range(n_reg * 2)]
    me_pool = [row('GET', '/auth/me', user=buyers[i % len(buyers)]) for i in range(n_reg * 2)]
    register_pool = [row('POST', prepare.auth.register_path, {'email': 'a2-reg-{{uuid}}@example.com',
                     'password': 'Isolated-run!{{uuid}}', 'userId': 'a2-reg-{{uuid}}'}, status=201, once=True)
                     for _ in range(n_reg)]
    add('auth_identity', (0.4, login_pool), (0.4, me_pool), (0.2, register_pool))
    add('admin_users', (1, [row('GET', '/auth/users', user=admin)]))
    # Avoid front-loading a sub-route or account when the measured window traverses only part of a pool.
    rng.shuffle(scenarios)

    canaries = iter(prepare.canaries)
    offset = 0
    obj_location = prepare.envelope.locations.get('objectLocation', '').removeprefix('$').strip('.')
    for spec, n in zip(specs, sizes):
        spec['max_triggers'] = n
        if obj_location:
            for k in ('extract_id_path', 'expect_json_path'):
                if spec.get(k):
                    spec[k] = obj_location + '.' + spec[k]
        spec['trigger_pool'] = []
        for i in range(n):
            who = next(canaries)
            spec['trigger_pool'].append({'buyer': component(who.sub),
                                         'flight_id': lanes['canary'][(offset + i) % len(lanes['canary'])],
                                         'charge_id': f'a2-canary-{nonce}-{offset+i}',
                                         'trigger_headers': who.headers, 'poll_headers': who.headers})
        offset += n
    try:
        write_keys(keys_out, keys)
        dump(paths[0], scenarios)
        dump(paths[1], specs)
    except Exception:
        for path in (*paths, keys_out):
            path.unlink(missing_ok=True)
        raise
    print(f'{label}: {len(scenarios)} scenarios / {sum(sizes)} distinct canary fixtures ({mode})', flush=True)
    return paths


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--base-url', default=os.getenv('BASE_URL'))
    cli.add_argument('--label', required=True)
    cli.add_argument('--target-rps', type=float, required=True)
    cli.add_argument('--duration', type=float, required=True)
    cli.add_argument('--pool-size', type=int, default=0, help='Optional floor, not a cap, for per-category fixture counts')
    cli.add_argument('--out-dir', type=Path, default=DEFAULT_OUT)
    cli.add_argument('--skip-reset', action='store_true')
    cli.add_argument('--workers', type=int, default=int(os.getenv('RSI_PREP_WORKERS', '16')))
    cli.add_argument('--auth-mode', choices=AuthAdapter.MODES, default=os.getenv('RSI_AUTH_MODE', 'custom_jwt'))
    cli.add_argument('--envelope-mode', default=os.getenv('RSI_ENVELOPE_MODE', 'native'))
    cli.add_argument('--keys-file', default=os.getenv('RSI_KEYS_FILE'))
    cli.add_argument('--catalog-file', default=os.getenv('RSI_CATALOG_FILE'))
    args = cli.parse_args()
    if not args.base_url:
        cli.error('set BASE_URL or --base-url')
    render_for_point(args.base_url, args.label, args.target_rps, args.duration, args.pool_size, args.out_dir, args.skip_reset,
                     auth_mode=args.auth_mode, envelope_mode=args.envelope_mode, workers=args.workers,
                     keys_file=args.keys_file, catalog_file=args.catalog_file)


if __name__ == '__main__':
    main()
