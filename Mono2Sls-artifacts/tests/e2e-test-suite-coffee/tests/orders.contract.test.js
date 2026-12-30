const {
  contract,
  authProvider,
  prepareTarget,
  testEventId,
  request,
  expectStatus,
  getEndpointContract,
  extractObject,
  extractList,
  createOrder,
  getMyOrders,
  createUserSession,
} = require('./helpers');
const { getHostileAuthHeaders, assertNoSensitiveLeak } = require('./security-utils');

describe('Orders Contract And L-Sec', () => {
  let userSession;
  let otherUserSession;
  let orderId;

  beforeAll(async () => {
    await prepareTarget();
    userSession = await createUserSession('orders-user');
    otherUserSession = await createUserSession('orders-other');
  });

  afterAll(async () => {
    await authProvider.teardown();
  });

  test('SEC-01: all protected endpoints should reject unauthenticated access', async () => {
    const protectedRequests = [
      { method: 'post', path: '/orders', data: { orderId: 'unauth-order', eventId: testEventId } },
      { method: 'get', path: '/myOrders' },
      { method: 'get', path: '/qr-code', params: { eventId: testEventId } },
      { method: 'post', path: '/qr-code', params: { eventId: testEventId, token: 'FAKE' } },
      { method: 'get', path: '/orders', params: { state: 'CREATED', eventId: testEventId } },
      { method: 'get', path: '/orders/fake-order-id' },
      { method: 'put', path: '/orders/fake-order-id', params: { eventId: testEventId }, data: {} },
      { method: 'put', path: '/config', params: { eventId: testEventId }, data: { language: 'fr' } },
    ];

    for (const req of protectedRequests) {
      const res = await request(req.method, req.path, {
        headers: { 'Content-Type': 'application/json' },
        data: req.data,
        params: req.params,
      });
      expectStatus(res, contract.validationRules.unauthenticatedStatus);
      assertNoSensitiveLeak(res);
    }
  });

  test('SEC-02: hostile bearer tokens should be rejected on protected endpoints', async () => {
    for (const hostile of getHostileAuthHeaders()) {
      for (const req of [
        { method: 'get', path: '/myOrders' },
        { method: 'post', path: '/orders', data: { orderId: 'bad-tok', eventId: testEventId } },
      ]) {
        const res = await request(req.method, req.path, {
          headers: {
            'Content-Type': 'application/json',
            Authorization: hostile.Authorization,
          },
          data: req.data,
        });
        expectStatus(res, contract.validationRules.unauthenticatedStatus);
        assertNoSensitiveLeak(res);
      }
    }
  });

  test('TC-04b: should create an order for an authenticated user', async () => {
    const endpoint = getEndpointContract('TC-04');
    const res = await createOrder(userSession);

    expectStatus(res, endpoint.successStatus);
    const created = extractObject(res.data, endpoint);
    expect(typeof created.orderId).toBe('string');
    expect(created.message).toBeDefined();
    orderId = created.orderId;
  });

  test('TC-04c: should reject invalid create-order payloads', async () => {
    const res = await request('post', '/orders', {
      session: userSession,
      headers: { 'Content-Type': 'application/json' },
      data: { eventId: testEventId },
    });
    expectStatus(res, contract.validationRules.badRequestStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-05: should return the current user orders', async () => {
    const endpoint = getEndpointContract('TC-05');
    const res = await getMyOrders(userSession);

    expectStatus(res, endpoint.successStatus);
    const orders = extractList(res.data, endpoint);
    expect(orders.some((item) => item.SK === orderId || item.orderId === orderId)).toBe(true);
  });

  test('SEC-03: user B myOrders must not include user A orders', async () => {
    const endpoint = getEndpointContract('TC-05');
    const res = await getMyOrders(otherUserSession);

    expectStatus(res, endpoint.successStatus);
    const orders = extractList(res.data, endpoint);
    expect(orders.some((item) => item.SK === orderId || item.orderId === orderId)).toBe(false);
  });
});
