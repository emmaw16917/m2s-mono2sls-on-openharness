#!/usr/bin/env python3
"""Offline A2 preflight. No AWS calls, app deployment or external fixtures."""
import ast
import json
import math
import os
import tempfile
import sys
from collections import Counter, defaultdict
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from email.message import Message

sys.dont_write_bytecode = True
import prepare_point as prep
from auth_adapter import Identity
from cases import Cases
from envelope_adapter import EnvelopeAdapter
from fixtures import generate, static_bookings
from http_client import Reply
from reset import table_names


def source_routes(path):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    routes = {}
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for decorator in node.decorator_list:
            if not (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == 'route'):
                continue
            path = ast.literal_eval(decorator.args[0])
            methods = next(ast.literal_eval(k.value) for k in decorator.keywords if k.arg == 'methods')
            protected = any(isinstance(d, ast.Name) and d.id.endswith('_required') for d in node.decorator_list)
            for method in methods:
                routes[(method, path)] = protected
    return routes


class FakePreparation:
    """Stub only the renderer's provisioning effects, not its rotation/allocation logic."""
    last = None

    def __init__(self, base_url, keys, catalog, auth_mode, envelope_mode, workers, db, nonce):
        self.envelope = EnvelopeAdapter(envelope_mode)
        self.keys, self.catalog, self.nonce = keys, catalog, nonce
        self.inventory = {r['id']: r for r in generate()[0]}
        self.auth = prep.AuthAdapter(None, self.envelope, auth_mode)
        FakePreparation.last = self

    def validate_catalog(self):
        pass

    def obj(self, method, path):
        assert method == 'GET' and path.startswith('/flights/')
        return self.inventory[path.split('/')[-1]]

    def setup(self, count):
        def identify(sub):
            return Identity(sub, {'Authorization': 'Bearer offline-' + self.nonce + '-' + sub}, 200, {})
        self.buyers = [identify(r['sub']) for r in self.keys['buyers']]
        self.readers = [identify(r['sub']) for r in self.keys['readers']]
        self.admin = identify(self.keys['admin']['sub'])
        self.canaries = [identify(f'canary-{i}') for i in range(count)]

    def booking_pools(self, count):
        who = self.buyers[0]
        histories = [(b['id'], who) for b in static_bookings(self.catalog, self.keys)]
        def fixtures(verb):
            return [(f'{verb}-{i}', who, None, None) for i in range(count['booking_' + verb])]
        return fixtures('confirm'), fixtures('cancel'), histories

    def warm_payments(self, count):
        return ['offline-read-1', 'offline-read-2'], [f'offline-charge-{i}' for i in range(count)]


def check_redirect():
    class Wire:
        base_url = 'https://benchmark.example/stage'
        paths = []
        def __call__(self, method, path, body=None, headers=None):
            self.paths.append((method, path, body, headers))
            if not urlsplit(path).path.endswith('/'):
                location = Message()
                location['Location'] = '/stage/bookings/?probe=1'
                return Reply(308, location, None)
            return Reply(401, Message(), {'error': 'test'})

    wire = Wire()
    cases = Cases.__new__(Cases)
    cases.http, cases.env = wire, EnvelopeAdapter()
    cases.denied('POST', '/bookings?probe=1', {'value': 'fixture'})
    assert wire.paths == [('POST', '/bookings?probe=1', {'value': 'fixture'}, None),
                          ('POST', '/bookings/?probe=1', {'value': 'fixture'}, None)]
    for path in ['/admin/login/', '/accounts/login/', '/login']:
        cases.denied('GET', path, None)
    assert len(wire.paths) == 2


def main():
    from rsi_mono2esls.schemas import AsyncCanarySpec, WorkloadProfile
    from rsi_mono2esls.aws_ops.async_canary import _materialize_probe_params
    def read(path):
        return json.loads(path.read_text(encoding='utf-8'))

    profile = WorkloadProfile.model_validate(read(prep.WS / 'storage/workload_profile.json'))
    mono = prep.WS.parents[2] / 'Mono2Sls-artifacts' / 'mono_benchmark' / profile.app_id
    endpoints = read(prep.WS / 'storage/monolith_profile.json')['endpoints']
    routes = {(r['method'], r['path']): r['auth_required'] for r in endpoints}
    assert routes == source_routes(mono / 'app.py')
    assert {f'{m} {path}' for m, path in routes} == {p for c in profile.categories for p in c.endpoints}
    assert math.isclose(sum(c.weight for c in profile.categories), 1)
    assert table_names({f'Airline-{r}-eval': 'test-' + r for r in ('flight', 'booking', 'loyalty', 'users')})
    check_redirect()

    flights, catalog = generate()
    assert catalog == prep.read_catalog()
    assert len({r['id'] for r in flights}) == len(flights)
    assert len({tuple((k, tuple(v) if isinstance(v, list) else v) for k, v in term.items() if k != 'ids')
                for term in catalog['search']}) == len(catalog['search'])
    weights = {c.category_id: c.weight for c in profile.categories}
    with tempfile.TemporaryDirectory(prefix='airline-a2-check-') as tmp, patch.object(prep, 'Preparation', FakePreparation), \
            patch.object(prep, 'reset_for_point', return_value=('stubbed', object())), patch.dict(os.environ, {}):
        os.environ.pop('RSI_KEYS_FILE', None)
        os.environ.pop('RSI_CATALOG_FILE', None)
        for rps, duration in [(0, 45), (175, 74)]:
            paths = prep.render_for_point('http://localhost:5000', 'OFFLINE', rps, duration, out_dir=tmp)
            rows = read(paths[0]); state = read(paths[1])
            totals = defaultdict(float)
            counts = Counter()
            transitions = set()
            actual_ids = set()
            actual_terms = set()
            for row in rows:
                cid, path = row['category_id'], row['path']
                totals[cid] += row['weight']
                counts[cid] += 1
                assert row['expected_min_status'] == row['expected_max_status'] in (200, 201)
                if cid in ('booking_confirm', 'booking_cancel'):
                    bid = path.split('/')[2]
                    assert bid not in transitions and row['one_shot']
                    transitions.add(bid)
                if cid == 'flight_detail':
                    actual_ids.add(path.split('/')[-1])
                if cid == 'flight_search':
                    values = parse_qs(urlsplit(path).query)
                    actual_terms.add(tuple(values[k][0] for k in ('departureCode','arrivalCode','departureDate')))
            assert set(totals) == set(weights)
            assert all(math.isclose(w, totals[cid]) for cid, w in weights.items())
            assert all(counts[k] >= math.ceil(rps * weights[k] * duration * 1.2) for k in ('booking_confirm','booking_cancel'))
            assert actual_ids == {i for term in catalog['search'] for i in term['ids']}
            assert len(actual_terms) == len(catalog['search'])
            subjects, charges = set(), set()
            for raw in state:
                spec = AsyncCanarySpec.model_validate(raw)
                assert len(spec.trigger_pool) == spec.max_triggers >= 3
                assert spec.poll_method == 'GET' and not spec.requires_external_network
                for item in spec.trigger_pool:
                    assert item['buyer'] not in subjects and item['charge_id'] not in charges
                    subjects.add(item['buyer']); charges.add(item['charge_id'])
                    effective, _ = _materialize_probe_params(spec, item)
                    assert effective.trigger_body['chargeId'] == item['charge_id']
                    assert effective.trigger_headers == effective.poll_headers == item['trigger_headers']
                    if effective.expect_numeric_delta:
                        assert effective.poll_path_template.endswith('/' + item['buyer'])
                    else:
                        assert effective.extract_id_path == 'bookingId' and effective.poll_path_template == '/bookings/{id}'
    print(f'A2 offline preflight PASS: {len(routes)} routes, {len(profile.categories)} categories, {len(flights)} flight rows')


if __name__ == '__main__':
    main()
