"""Source-derived business contracts; all operations here use HTTP only."""
from urllib.parse import quote, urlencode, urljoin, urlsplit
from uuid import uuid4

from http_client import expect, poll


FRAMEWORK_PUBLIC = frozenset({
    '/login', '/register', '/reset', '/reset-password', '/forgot-password',
    '/admin/login/', '/accounts/login/', '/accounts/register/', '/accounts/signup/',
    '/accounts/password_reset/', '/accounts/password_reset/done/', '/accounts/reset/done/',
})


def suffix():
    return uuid4().hex


def pathpart(value):
    return quote(str(value), safe='')


def is_object_with(obj, **values):
    return isinstance(obj, dict) and all(obj.get(k) == v for k, v in values.items())


class Cases:
    def __init__(self, run, auth, envelope, catalog, keys):
        self.http, self.auth, self.env = run, auth, envelope
        self.catalog, self.keys = catalog, keys
        # A3 can smoke-test the stock bootstrap before A4 runs the first dedicated reset.
        self.functional = None
        self.boundary = None

    def catalog_fixture(self):
        if self.functional is None:
            candidate = self.catalog['functional']
            boundary = self.catalog.get('boundary')
            reply = self.http('GET', '/flights/' + pathpart(candidate['id']))
            if reply.status in (400, 404) and candidate['id'] == 'A2-functional-000':
                candidate = {'id': 'FL001', 'departureCode': 'LAX', 'arrivalCode': 'SFO',
                             'departureDate': '2025-11-10'}
                boundary = None
            else:
                expect(reply, 200)
            self.functional, self.boundary = candidate, boundary
        return self.functional

    def user(self):
        if self.auth.mode in ('api_key', 'cognito') and self.keys.get('functional_users'):
            creds = self.keys['functional_users'].pop(0)
        else:
            uid = 'a2-test-' + suffix()
            creds = {'sub': uid, 'email': uid + '@example.com', 'password': 'Test-only!' + suffix()}
            obj = self.env.object(self.auth.register(creds).body)
            assert is_object_with(obj, sub=uid, email=creds['email']), 'registration identity mismatch'
            assert 'password' not in obj and 'password_hash' not in obj
        return creds, self.auth.acquire(creds)

    def admin(self):
        import os
        admin = self.keys.get('admin') or {
            'sub': os.environ['AIRLINE_BENCH_ADMIN_SUB'],
            'email': os.environ['AIRLINE_BENCH_ADMIN_EMAIL'],
            'password': os.environ['AIRLINE_BENCH_ADMIN_PASSWORD'],
        }
        return self.auth.acquire(admin)

    def obj(self, method, path, status=200, body=None, user=None):
        return self.env.object(self.http(method, path, body, headers=user.headers if user else None, status=status).body)

    def items(self, path, field, user=None):
        return self.env.items(self.http('GET', path, headers=user.headers if user else None, status=200).body, field)

    def err(self, method, path, status, body=None, headers=None):
        self.env.error(self.http(method, path, body, headers=headers, status=status).body)

    def observed(self, path, predicate, user=None):
        return poll(lambda t: self.http('GET', path, headers=user.headers if user else None, timeout=t),
                    lambda value: predicate(self.env.object(value)))

    def soon_in_list(self, path, field, predicate, user=None):
        return poll(lambda t: self.http('GET', path, headers=user.headers if user else None, timeout=t),
                    lambda value: predicate(self.env.items(value, field)))

    def flight_id(self):
        return pathpart(self.catalog_fixture()['id'])

    def make_booking(self, user, **fields):
        return self.obj('POST', '/bookings', 201, {'outboundFlightId': self.flight_id(),
                                                 'chargeId': 'a2-charge-' + suffix(), **fields}, user)

    def core_catalog(self):
        flight = self.catalog_fixture()
        fid = self.flight_id()
        query = urlencode({k: flight[k] for k in ('departureCode', 'arrivalCode', 'departureDate')})
        flights = self.items('/flights/search?' + query, 'flights')
        assert any(f.get('id') == fid for f in flights), 'seed schedule is absent'
        for found in flights:
            assert is_object_with(found, departureAirportCode=flight['departureCode'],
                                  arrivalAirportCode=flight['arrivalCode'], departureDate=flight['departureDate'])
        detail = self.obj('GET', '/flights/' + fid)
        assert detail['id'] == fid and detail['ticketCurrency'] == 'USD'
        seats = detail['seatCapacity']
        assert isinstance(seats, int) and 0 < seats <= detail['maximumSeating']
        assert self.obj('POST', f'/flights/{fid}/reserve')['status'] == 'SUCCESS'
        try:
            self.observed(f'/flights/{fid}', lambda o: o.get('seatCapacity') == seats - 1)
        finally:
            assert self.obj('POST', f'/flights/{fid}/release')['status'] == 'SUCCESS'
        self.observed(f'/flights/{fid}', lambda o: o.get('seatCapacity') == seats)

    def core_booking(self):
        _, buyer = self.user()
        _, other = self.user()
        fid = self.flight_id()
        seats = self.obj('GET', f'/flights/{fid}')['seatCapacity']
        loyalty = '/loyalty/' + pathpart(buyer.sub)
        before = self.obj('GET', loyalty, user=buyer)['points']
        result = self.make_booking(buyer, customerId=other.sub)
        bid = result['bookingId']
        booking = '/bookings/' + pathpart(bid)
        confirmed = '/customers/' + pathpart(buyer.sub) + '/bookings?status=CONFIRMED'
        cancelled = confirmed.replace('=CONFIRMED', '=CANCELLED')
        try:
            assert result['status'] == 'CONFIRMED' and result['bookingReference'], 'missing confirmation'
            paid = result['payment']
            assert paid['price'] == 150 and paid['receiptUrl'], 'simulation payment details missing'
            assert is_object_with(result['notification'], status='confirmed', customerId=buyer.sub)
            self.observed(booking, lambda o: is_object_with(o, id=bid, status='CONFIRMED', customer=buyer.sub,
                          bookingOutboundFlightId=fid, bookingReference=result['bookingReference'], checkedIn=False), buyer)
            self.observed(loyalty, lambda o: o.get('points') == before + int(paid['price']), buyer)
            self.observed(f'/flights/{fid}', lambda o: o.get('seatCapacity') == seats - 1)
            self.soon_in_list(confirmed, 'bookings', lambda rows: any(r.get('id') == bid for r in rows), buyer)
            assert all(r['id'] != bid for r in self.items(cancelled, 'bookings', buyer))
            updated = self.obj('POST', booking + '/confirm', user=buyer)
            assert is_object_with(updated, bookingId=bid, status='CONFIRMED') and updated['bookingReference']
            self.observed(booking, lambda o: o.get('bookingReference') == updated['bookingReference'], buyer)
        finally:
            result = self.obj('POST', booking + '/cancel', user=buyer)
        assert is_object_with(result, bookingId=bid, status='CANCELLED')
        assert result['refund']['refundId'] and result['refund']['refundId'] != 'N/A'
        assert is_object_with(result['notification'], status='cancelled', customerId=buyer.sub)
        self.observed(booking, lambda o: o.get('status') == 'CANCELLED', buyer)
        self.observed(f'/flights/{fid}', lambda o: o.get('seatCapacity') == seats)
        self.soon_in_list(cancelled, 'bookings', lambda rows: any(r.get('id') == bid for r in rows), buyer)
        self.soon_in_list(confirmed, 'bookings', lambda rows: all(r.get('id') != bid for r in rows), buyer)

    def core_payment(self):
        charge = 'a2-charge-' + suffix()
        route = '/payments/' + pathpart(charge)
        data = {'chargeId': charge}
        captured = self.obj('POST', '/payments/collect', body=data)
        assert captured['price'] == 150 and captured['receiptUrl']
        visible = self.obj('GET', route)
        assert is_object_with(visible, chargeId=charge, status='captured', price=150,
                              receiptUrl=captured['receiptUrl'])
        assert self.obj('POST', '/payments/refund', body=data)['refundId']
        assert is_object_with(self.obj('GET', route), chargeId=charge, status='refunded')

    def core_identity(self):
        creds, buyer = self.user()
        assert is_object_with(self.obj('GET', '/auth/me', user=buyer), sub=buyer.sub, email=creds['email'], groups=[])
        admin = self.admin()
        rows = self.items('/auth/users', 'users', admin)
        assert any(is_object_with(r, sub=buyer.sub, email=creds['email'], groups=[]) for r in rows)
        assert any(r.get('sub') == admin.sub and 'Admin' in r.get('groups', []) for r in rows)
        assert all(not {'password', 'password_hash', 'access_token'}.intersection(r) for r in rows)

    def core_loyalty(self):
        _, buyer = self.user()
        admin = self.admin()
        path = '/loyalty/' + pathpart(buyer.sub)
        assert is_object_with(self.obj('GET', path, user=buyer), points=0, level='bronze', remainingPoints=50000)
        for remaining, award, level, total in [(1, 49999, 'bronze', 49999), (50000, 1, 'silver', 50000),
                                                (0, 50000, 'gold', 100000)]:
            result = self.obj('POST', path + '/points', body={'points': award}, user=admin)
            assert is_object_with(result, customerId=buyer.sub, pointsAdded=award)
            self.observed(path, lambda o: is_object_with(o, points=total, level=level, remainingPoints=remaining), buyer)

    def denied(self, method, path, body, headers=None):
        if urlsplit(path).path.rstrip('/') in {p.rstrip('/') for p in FRAMEWORK_PUBLIC}:
            return  # Framework login/registration/reset pages are intentionally public.
        reply = self.http(method, path, body, headers=headers)
        if reply.status in (301, 308):
            base = self.http.base_url
            original = urlsplit(base + path)
            dest = urlsplit(urljoin(base + path, reply.headers.get('Location', '')))
            assert ((dest.scheme, dest.netloc) == (original.scheme, original.netloc)
                    and dest.path.rstrip('/') == original.path.rstrip('/') and dest.path != original.path
                    and dest.query == original.query and not dest.fragment), 'unexpected redirect on protected API'
            reply = self.http(method, urlsplit(path).path.rstrip('/') + ('/' if dest.path.endswith('/') else '')
                              + (('?' + dest.query) if dest.query else ''), body, headers=headers)
        self.env.error(expect(reply, 401))

    def sec_routes(self):
        _, buyer = self.user()
        fid = self.flight_id()
        booked = self.make_booking(buyer)
        path = '/bookings/' + pathpart(booked['bookingId'])
        loyalty = '/loyalty/' + pathpart(buyer.sub)
        protected = [
            ('POST', '/bookings', {'outboundFlightId': fid, 'chargeId': 'a2-auth-' + suffix()}),
            ('GET', path, None), ('POST', path + '/confirm', None), ('POST', path + '/cancel', None),
            ('GET', '/customers/' + pathpart(buyer.sub) + '/bookings', None),
            ('GET', loyalty, None), ('POST', loyalty + '/points', {'points': 9}),
            ('GET', '/auth/me', None), ('GET', '/auth/users', None),
        ]
        try:
            self.observed(path, lambda o: o.get('status') == 'CONFIRMED', buyer)
            for method, endpoint, body in protected:
                self.denied(method, endpoint, body)
                if self.auth.mode in ('custom_jwt', 'cognito'):
                    self.denied(method, endpoint, body, {'Authorization': 'Bearer not-a-token'})
            user = self.obj('GET', '/auth/me', user=buyer)
            assert user['sub'] == buyer.sub
            assert self.obj('GET', path, user=buyer)['status'] == 'CONFIRMED'
        finally:
            self.obj('POST', path + '/cancel', user=buyer)

    def sec_roles(self):
        _, buyer = self.user()
        creds, other = self.user()
        admin = self.admin()
        if self.auth.mode != 'api_key' and 'password' in creds:
            self.env.error(self.auth.login({**creds, 'password': 'different-test-password-' + suffix()}, status=401).body)
        result = self.make_booking(buyer)
        path = '/bookings/' + pathpart(result['bookingId'])
        loyalty = '/loyalty/' + pathpart(buyer.sub)
        history = '/customers/' + pathpart(buyer.sub) + '/bookings'
        try:
            baseline = self.observed(loyalty, lambda o: o['points'] >= int(result['payment']['price']), buyer)
            baseline_points = self.env.object(baseline)['points']
            for method, p in [('GET', path), ('POST', path + '/confirm'), ('POST', path + '/cancel'),
                              ('GET', history), ('GET', loyalty), ('GET', '/auth/users')]:
                self.err(method, p, 403, headers=other.headers)
            for identity in (other, buyer):
                self.err('POST', loyalty + '/points', 403, {'points': 9}, identity.headers)
            first = self.env.object(poll(lambda t: self.http('GET', path, headers=buyer.headers, timeout=t),
                                         lambda v: self.env.object(v).get('status') == 'CONFIRMED'))
            assert first['bookingReference'] == result['bookingReference'], 'denied transition changed booking'
            assert self.obj('GET', path, user=admin)['customer'] == buyer.sub
            assert self.obj('POST', path + '/confirm', user=admin)['status'] == 'CONFIRMED'
            owner_loyalty = self.obj('GET', loyalty, user=buyer)
            assert owner_loyalty['points'] == baseline_points, 'denied write changed loyalty'
            assert self.obj('GET', loyalty, user=admin) == owner_loyalty
            self.soon_in_list(history, 'bookings', lambda rows: any(r['id'] == first['id'] for r in rows), admin)
        finally:
            assert self.obj('POST', path + '/cancel', user=admin)['status'] == 'CANCELLED'

    def strict_validation(self):
        fid = self.flight_id()
        _, buyer = self.user()
        admin = self.admin()
        missing = 'a2-missing-' + suffix()
        for m, p, body in [('GET', '/flights/search?departureCode=LAX', None),
                           ('GET', '/flights/' + missing, None), ('POST', '/flights/' + missing + '/reserve', None),
                           ('POST', '/flights/' + missing + '/release', None),
                           ('POST', '/payments/collect', {}), ('POST', '/payments/collect', {'chargeId': ''}),
                           ('POST', '/payments/refund', {}), ('POST', '/payments/refund', {'chargeId': ''}),
                           ('GET', '/payments/' + missing, None), ('POST', self.auth.register_path, {}),
                           ('POST', self.auth.login_path, {})]:
            self.err(m, p, 400, body)
        assert self.items('/flights/search?departureCode=ZZZ&arrivalCode=YYY&departureDate=2099-12-31', 'flights') == []
        self.err('POST', '/bookings', 400, {}, buyer.headers)
        self.err('POST', '/bookings', 400, {'outboundFlightId': missing, 'chargeId': 'test'}, buyer.headers)
        for method, suffix_part in [('GET', ''), ('POST', '/confirm'), ('POST', '/cancel')]:
            self.err(method, '/bookings/' + missing + suffix_part, 404, headers=buyer.headers)
        loyalty = '/loyalty/' + pathpart(buyer.sub)
        for body in ({}, {'points': 0}, {'points': -5}, {'points': '5'}):
            self.err('POST', loyalty + '/points', 400, body, admin.headers)
        assert self.obj('GET', loyalty, user=buyer)['points'] == 0
        seats = self.obj('GET', f'/flights/{fid}')['seatCapacity']
        failed = self.http('POST', '/bookings', {'outboundFlightId': fid, 'chargeId': ''},
                           headers=buyer.headers, status=400).body
        self.env.error(failed)
        self.observed(f'/flights/{fid}', lambda o: o.get('seatCapacity') == seats)
        self.observed('/bookings/' + pathpart(self.env.object(failed)['bookingId']),
                      lambda o: o.get('status') == 'CANCELLED', buyer)
        assert self.obj('GET', loyalty, user=buyer)['points'] == 0

    def strict_conflicts(self):
        # The source maps rule conflicts / duplicates to 400; it defines no 409 response.
        creds, _ = self.user()
        self.env.error(self.auth.register(creds, status=400).body)
        self.env.error(self.auth.register({**creds, 'email': suffix() + '@example.com'}, status=400).body)
        fid = self.flight_id()
        before = self.obj('GET', f'/flights/{fid}')
        assert before['seatCapacity'] == before['maximumSeating'], 'functional flight must start at full capacity'
        self.err('POST', f'/flights/{fid}/release', 400)
        assert self.obj('GET', f'/flights/{fid}')['seatCapacity'] == before['seatCapacity']
        if self.boundary:
            empty = '/flights/' + pathpart(self.boundary['id'])
            assert self.obj('GET', empty)['seatCapacity'] == 0, 'boundary fixture must start sold out'
            self.err('POST', empty + '/reserve', 400)
            assert self.obj('GET', empty)['seatCapacity'] == 0


TIERS = {
    'L-Core': ('core_catalog', 'core_identity', 'core_booking', 'core_payment', 'core_loyalty'),
    'L-Sec': ('sec_routes', 'sec_roles'),
    'L-Strict': ('strict_validation', 'strict_conflicts'),
}
