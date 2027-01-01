#!/usr/bin/env python3
"""Airline Track B oracle. Stdlib only; BASE_URL is the isolated test deployment."""
import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

sys.dont_write_bytecode = True
from auth_adapter import AuthAdapter
from cases import Cases, FRAMEWORK_PUBLIC, TIERS
from envelope_adapter import EnvelopeAdapter
from http_client import Client, expect

WS = Path(__file__).resolve().parents[2]


def read_json(file):
    return json.loads(Path(file).read_text(encoding='utf-8'))


def write_json(file, result):
    path = Path(os.path.abspath(file))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')


class Recorder:
    def __init__(self, client, routes, auth):
        self.client, self.auth = client, auth
        self.base_url = client.base_url
        self.matched, self.verified = {}, {}
        self.patterns = []
        # Match /flights/search before /flights/<flight_id>.
        for method, path in sorted(routes, key=lambda k: ('<' in k[1], k[1])):
            parts = re.split(r'(<[^>]+>)', path)
            pattern = ''.join('[^/]+' if i % 2 else re.escape(p) for i, p in enumerate(parts))
            self.patterns.append(((method, path), re.compile(pattern)))

    def __call__(self, method, path, body=None, headers=None, status=None, timeout=20):
        response = self.client.send(method, path, body, headers, timeout=timeout)
        matched_path = urlsplit(path).path
        canonical = {self.auth.login_path: '/auth/login', self.auth.register_path: '/auth/register'}
        if method == 'POST':
            matched_path = canonical.get(matched_path, matched_path)
        if status is not None:
            expect(response, status)
        for key, pattern in self.patterns:
            if method == key[0] and pattern.fullmatch(matched_path.rstrip('/') or '/'):
                row = self.matched.setdefault(key, [])
                row.append(response.status)
                if status is not None:
                    self.verified.setdefault(key, set()).add(response.status)
                break
        return response


def main(argv=None):
    invocation = uuid4().hex
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default=os.getenv('BASE_URL'))
    parser.add_argument('--json-out', default=str(Path(tempfile.gettempdir()) / f'airline-functional-{invocation}.json'))
    parser.add_argument('--coverage-out', default=str(Path(tempfile.gettempdir()) / f'airline-coverage-{invocation}.json'))
    parser.add_argument('--tier', action='append', choices=tuple(TIERS), help='Repeat to select tiers; default all')
    parser.add_argument('--auth-mode', choices=AuthAdapter.MODES, default=os.getenv('RSI_AUTH_MODE', 'custom_jwt'))
    parser.add_argument('--envelope-mode', default=os.getenv('RSI_ENVELOPE_MODE', 'native'))
    parser.add_argument('--keys-file', default=os.getenv('RSI_KEYS_FILE'))
    parser.add_argument('--catalog-file', default=os.getenv('RSI_CATALOG_FILE'))
    args = parser.parse_args(argv)
    if not args.base_url:
        parser.error('set BASE_URL or --base-url')
    if Path(os.path.abspath(args.json_out)).resolve() == Path(os.path.abspath(args.coverage_out)).resolve():
        parser.error('report and coverage must use separate paths')
    profiles = read_json(WS / 'storage/monolith_profile.json')['endpoints']
    routes = {(p['method'], p['path']): p['auth_required'] for p in profiles}
    keys = read_json(args.keys_file) if args.keys_file else {}
    catalog = read_json(args.catalog_file or WS / 'seed_data/catalog.json')
    envelope = EnvelopeAdapter(args.envelope_mode)
    recorder = Recorder(Client(args.base_url), routes, None)
    recorder.auth = auth = AuthAdapter(recorder, envelope, args.auth_mode)
    cases = Cases(recorder, auth, envelope, catalog, keys)

    results = []
    for tier in args.tier or TIERS:
        for name in TIERS[tier]:
            start = monotonic()
            result = {'tier': tier, 'name': name, 'ok': False}
            try:
                getattr(cases, name)()
                result['ok'] = True
            except Exception as exc:
                result['error'] = f'{type(exc).__name__}: {exc}'
            result['elapsed_s'] = round(monotonic() - start, 3)
            print(f"{tier} {'PASS' if result['ok'] else 'FAIL'} {name}" + (': ' + result['error'] if not result['ok'] else ''), flush=True)
            results.append(result)

    entries = []
    for (method, path), protected in sorted(routes.items()):
        key = (method, path)
        observed = recorder.matched.get(key, ())
        verified = recorder.verified.get(key, set())
        entries.append({'method': method, 'path': path, 'endpoint': f'{method} {path}',
                        'auth_required': protected, 'covered': any(200 <= s < 300 for s in verified),
                        'statuses': sorted(set(observed)), 'asserted_statuses': sorted(verified), 'requests': len(observed)})
    covered = sum(e['covered'] for e in entries)
    coverage = {'total': len(entries), 'covered': covered, 'coverage_pct': 100.0 * covered / len(entries),
                'endpoints': entries, 'framework_public_page_allowlist': sorted(FRAMEWORK_PUBLIC)}
    full_run = set(args.tier or TIERS) == set(TIERS)
    if full_run and covered != len(entries):
        results.append({'tier': 'coverage', 'name': 'all-endpoints-verified', 'ok': False,
                        'error': 'At least one route did not yield an asserted success response'})
    by_tier = {tier: {'passed': sum(r['ok'] for r in results if r['tier'] == tier),
                      'failed': sum(not r['ok'] for r in results if r['tier'] == tier)} for tier in args.tier or TIERS}
    failures = sum(not r['ok'] for r in results)
    report = {'ok': not failures, 'passed': len(results) - failures, 'failed': failures, 'total': len(results),
              'mode': 'track_b', 'tiers': by_tier, 'cases': results, 'coverage_pct': coverage['coverage_pct']}
    write_json(args.json_out, report)
    write_json(args.coverage_out, coverage)
    print(f"{report['passed']}/{report['total']} cases passed; {covered}/{len(entries)} routes verified")
    return int(bool(failures))


if __name__ == '__main__':
    if not __debug__:
        raise RuntimeError('Do not run the assertion-based suite with python -O')
    raise SystemExit(main())
