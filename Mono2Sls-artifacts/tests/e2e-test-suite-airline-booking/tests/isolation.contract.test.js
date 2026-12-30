const { authProvider } = require('./setup');
const {
  contract,
  request,
  expectStatus,
  extractObject,
  getEndpointContract,
  createBooking,
  getBooking,
  confirmBooking,
  cancelBooking,
  listCustomerBookings,
  getLoyalty,
  addLoyaltyPoints,
  getCustomerId,
} = require('./helpers');
const { getHostileAuthHeaders, assertNoSensitiveLeak } = require('./security-utils');

let userA;
let userB;
let bookingId;
let cleanedUp = false;

beforeAll(async () => {
  await authProvider.setup();
  userA = await authProvider.createSession('isolation-a');
  userB = await authProvider.createSession('isolation-b');

  const createRes = await createBooking(userA, { name: 'Isolation booking' });
  expectStatus(createRes, 201);
  bookingId = createRes.data.bookingId || createRes.data.data?.bookingId;
});

afterAll(async () => {
  if (userA && bookingId && !cleanedUp) {
    try {
      await cancelBooking(userA, bookingId);
      cleanedUp = true;
    } catch (_) {
      // Best-effort cleanup only.
    }
  }
  await authProvider.teardown();
});

describe('L-Sec: Auth Enforcement And Isolation Contract', () => {
  test('SEC-01: all protected endpoints should reject unauthenticated access', async () => {
    const protectedRequests = [
      { method: 'post', path: '/bookings', data: { outboundFlightId: contract.fixtures.primaryFlightId, chargeId: 'unauth' } },
      { method: 'get', path: `/bookings/${bookingId}` },
      { method: 'post', path: `/bookings/${bookingId}/confirm`, data: {} },
      { method: 'post', path: `/bookings/${bookingId}/cancel`, data: {} },
      { method: 'get', path: `/customers/${getCustomerId(userA)}/bookings` },
      { method: 'get', path: `/loyalty/${getCustomerId(userA)}` },
      { method: 'post', path: `/loyalty/${getCustomerId(userA)}/points`, data: { points: 100 } },
    ];

    for (const req of protectedRequests) {
      const res = await request(req.method, req.path, {
        headers: { 'Content-Type': 'application/json' },
        data: req.data,
      });
      expectStatus(res, contract.validationRules.unauthenticatedStatus);
      assertNoSensitiveLeak(res);
    }
  });

  test('SEC-02: hostile bearer tokens should be rejected on protected endpoints', async () => {
    for (const hostile of getHostileAuthHeaders()) {
      for (const req of [
        { method: 'get', path: `/bookings/${bookingId}` },
        { method: 'get', path: `/loyalty/${getCustomerId(userA)}` },
      ]) {
        const res = await request(req.method, req.path, {
          headers: { Authorization: hostile.Authorization },
        });
        expectStatus(res, contract.validationRules.unauthenticatedStatus);
        assertNoSensitiveLeak(res);
      }
    }
  });

  test('TC-13a: user B should not fetch user A booking by id', async () => {
    const res = await getBooking(userB, bookingId);
    expectStatus(res, contract.validationRules.forbiddenOrNotFoundStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-13b: user B should not cancel user A booking', async () => {
    const res = await cancelBooking(userB, bookingId);
    expectStatus(res, contract.validationRules.forbiddenOrNotFoundStatus);
    assertNoSensitiveLeak(res);

    const checkRes = await getBooking(userA, bookingId);
    expectStatus(checkRes, 200);
    const booking = extractObject(checkRes.data, getEndpointContract('TC-08'));
    expect(booking.status).toBe('CONFIRMED');
  });

  test('TC-13c: user B should not confirm user A booking', async () => {
    const res = await confirmBooking(userB, bookingId);
    expectStatus(res, contract.validationRules.forbiddenOrNotFoundStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-14a: user B should not list bookings for user A', async () => {
    const res = await listCustomerBookings(userB, getCustomerId(userA));
    expectStatus(res, contract.validationRules.forbiddenOrNotFoundStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-15a: user B should not read user A loyalty state', async () => {
    const res = await getLoyalty(userB, getCustomerId(userA));
    expectStatus(res, contract.validationRules.forbiddenOrNotFoundStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-22a: non-admin user should be denied POST /loyalty/{customer_id}/points', async () => {
    const res = await addLoyaltyPoints(userA, getCustomerId(userA), 500);
    expectStatus(res, [403]);
    assertNoSensitiveLeak(res);
  });
});
