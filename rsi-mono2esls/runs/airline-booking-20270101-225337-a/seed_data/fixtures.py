"""Deterministic, synthetic fixtures for the isolated airline benchmark only."""
import json
import os
import secrets
from pathlib import Path

HERE = Path(__file__).resolve().parent
AIRPORTS = (
    ('JFK', 'John F Kennedy International', 'New York', 'America/New_York'),
    ('LAX', 'Los Angeles International', 'Los Angeles', 'America/Los_Angeles'),
    ('SFO', 'San Francisco International', 'San Francisco', 'America/Los_Angeles'),
    ('ORD', 'O Hare International', 'Chicago', 'America/Chicago'),
    ('SEA', 'Seattle Tacoma International', 'Seattle', 'America/Los_Angeles'),
    ('DEN', 'Denver International', 'Denver', 'America/Denver'),
    ('ATL', 'Hartsfield Jackson International', 'Atlanta', 'America/New_York'),
    ('BOS', 'Logan International', 'Boston', 'America/New_York'),
    ('MIA', 'Miami International', 'Miami', 'America/New_York'),
    ('IAD', 'Dulles International', 'Washington', 'America/New_York'),
    ('PHX', 'Phoenix Sky Harbor International', 'Phoenix', 'America/Phoenix'),
    ('DFW', 'Dallas Fort Worth International', 'Dallas', 'America/Chicago'),
)
STAMP = '2026-01-01T00:00:00'


def read_catalog(path=None):
    return json.loads(Path(path or os.getenv('RSI_CATALOG_FILE') or HERE / 'catalog.json').read_text(encoding='utf-8'))


def fixture_user(group, i):
    sub = f'a2-fixed-{group}-{i:03d}'
    return {'sub': sub, 'email': sub + '@example.com', 'password': os.environ['AIRLINE_BENCH_FIXTURE_PREFIX'] + str(i), 'groups': []}


def credentials():
    return {
        'admin': {'sub': os.environ['AIRLINE_BENCH_ADMIN_SUB'],
                  'email': os.environ['AIRLINE_BENCH_ADMIN_EMAIL'],
                  'password': os.environ['AIRLINE_BENCH_ADMIN_PASSWORD'], 'groups': ['Admin']},
        'buyers': [fixture_user('buyer', i) for i in range(64)],
        'readers': [fixture_user('reader', i) for i in range(64)],
        'auxiliary': [fixture_user('aux', i) for i in range(12)],
    }


def flight(fid, departure, arrival, date, number, seats=168, maximum=None):
    dc, dn, dcity, dlocale = departure
    ac, an, acity, alocale = arrival
    return dict(id=fid, departureDate=date, arrivalDate=date, departureAirportCode=dc,
                departureAirportName=dn, departureCity=dcity, departureLocale=dlocale,
                arrivalAirportCode=ac, arrivalAirportName=an, arrivalCity=acity, arrivalLocale=alocale,
                ticketPrice=105 + (number * 17) % 490, ticketCurrency='USD', flightNumber=number,
                seatCapacity=seats, maximumSeating=maximum if maximum is not None else seats)


def schedule(row):
    return {'id': row['id'], 'departureCode': row['departureAirportCode'],
            'arrivalCode': row['arrivalAirportCode'], 'departureDate': row['departureDate']}


def generate():
    flights, read = [], []
    # 144 distinct search terms; varying route sizes 1..10, not a sample-ID hot loop.
    for i in range(144):
        departure = AIRPORTS[i % 12]
        arrival = AIRPORTS[(i % 12 + 1 + (i // 12) % 11) % 12]
        day = f'2027-{3 + (i // 36):02d}-{1 + i % 28:02d}'
        group = []
        for j in range(1 + (i * 7) % 10):
            row = flight(f'A2-F-{i:03d}-{j:02d}', departure, arrival, day, 3000 + 10*i + j)
            flights.append(row)
            group.append(row['id'])
        read.append({'departureCode': departure[0], 'arrivalCode': arrival[0], 'departureDate': day, 'ids': group})

    def lane_row(role, i, offset, seats=2000, maximum=2000):
        dep = AIRPORTS[i % 12]
        arr = AIRPORTS[(i + 3) % 12]
        row = flight(f'A2-{role}-{i:03d}', dep, arr, f'2027-10-{1 + offset:02d}',
                     5300 + offset * 200 + i, seats, maximum)
        flights.append(row)
        return row

    lanes = {}
    for offset, (role, n, seats) in enumerate([
        ('checkout', 192, 2000), ('reserve', 48, 2000), ('release', 48, 0),
        ('aux', 48, 1000), ('canary', 24, 2000)
    ]):
        lanes[role] = [lane_row(role, i, offset, seats) for i in range(n)]
    functional = lane_row('functional', 0, 6, 180, 180)
    boundary = lane_row('sold-out', 0, 7, 0, 20)
    # Keep the source startup flights available for infrastructure smoke/health checks.
    bootstrap_1 = flight('FL001', AIRPORTS[1], AIRPORTS[2], '2025-11-10', 1001, 100)
    bootstrap_2 = flight('FL002', AIRPORTS[0], AIRPORTS[1], '2025-11-12', 2002, 150)
    flights.extend([dict(bootstrap_1, ticketPrice=150), dict(bootstrap_2, ticketPrice=300)])
    return flights, {'functional': schedule(functional), 'boundary': schedule(boundary),
                     'search': read, 'lanes': {role: [r['id'] for r in rows] for role, rows in lanes.items()}}


def booking(bid, customer, fid, status, charge):
    return dict(id=bid, bookingOutboundFlightId=fid, customer=customer, checkedIn=False,
                paymentToken=charge, status=status, createdAt=STAMP,
                bookingReference='A2-' + bid[-12:] if status == 'CONFIRMED' else None)


def point_user(prefix, i):
    sub = f'a2-point-{prefix}-{i}'
    return {'sub': sub, 'email': sub + '@example.com', 'password': 'Point!' + secrets.token_urlsafe(18), 'groups': []}


def static_bookings(catalog, keys):
    flight_ids = [fid for term in catalog['search'] for fid in term['ids']]
    return [booking(f'a2-fixed-booking-{i:03d}-{j:02d}', user['sub'], flight_ids[(13*i + j) % len(flight_ids)],
                    'CANCELLED' if j % 4 == 0 else 'CONFIRMED', f'a2-history-charge-{i:03d}-{j:02d}')
            for i, user in enumerate(keys['readers']) for j in range(4 + i % 5)]


def static_loyalty(keys):
    return [dict(id=f'a2-fixed-points-{i:03d}', customerId=row['sub'], points=3000 + 2261*i, flag='active', date=STAMP)
            for i, row in enumerate(keys['readers'])]
