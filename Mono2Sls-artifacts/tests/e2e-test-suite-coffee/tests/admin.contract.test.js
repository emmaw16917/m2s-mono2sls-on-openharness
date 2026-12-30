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
  getConfig,
  getQrCode,
  getOrders,
  getOrder,
  updateOrder,
  updateConfig,
  createUserSession,
  createAdminSession,
} = require('./helpers');
const { assertNoSensitiveLeak } = require('./security-utils');

describe('Admin Contract', () => {
  let userSession;
  let adminSession;
  let orderId;
  let originalLanguage;

  beforeAll(async () => {
    await prepareTarget();
    userSession = await createUserSession('admin-user');
    adminSession = await createAdminSession('admin-user');

    const cfgRes = await getConfig();
    if (cfgRes.status === 200) {
      const cfg = extractObject(cfgRes.data, getEndpointContract('TC-01'));
      originalLanguage = cfg.language;
    }

    const created = await createOrder(userSession);
    orderId = extractObject(created.data, getEndpointContract('TC-04')).orderId;
  });

  afterAll(async () => {
    if (originalLanguage !== undefined && adminSession) {
      try {
        await updateConfig(adminSession, { language: originalLanguage });
      } catch (_) {
        // Best-effort restore only.
      }
    }
    await authProvider.teardown();
  });

  test('TC-06a: should reject QR generation for a non-admin user', async () => {
    const res = await getQrCode(userSession);
    expectStatus(res, contract.validationRules.forbiddenStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-06b: should generate QR code for an admin user', async () => {
    const endpoint = getEndpointContract('TC-06');
    const res = await getQrCode(adminSession);

    expectStatus(res, endpoint.successStatus);
    const qrPayload = extractObject(res.data, endpoint);
    expect(typeof qrPayload.qrCode).toBe('string');
  });

  test('TC-08a: should reject order listing for a non-admin user', async () => {
    const res = await request('get', '/orders', {
      session: userSession,
      params: { state: 'CREATED', eventId: testEventId },
    });
    expectStatus(res, contract.validationRules.forbiddenStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-09b: should reject order detail access for a non-admin user', async () => {
    const res = await getOrder(userSession, orderId);
    expectStatus(res, contract.validationRules.forbiddenStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-09c: should return 404 for unknown order id', async () => {
    const res = await getOrder(adminSession, `missing-order-${Date.now()}`);
    expectStatus(res, 404);
    assertNoSensitiveLeak(res);
  });

  test('TC-10a: should reject order updates for a non-admin user', async () => {
    const res = await updateOrder(userSession, orderId, null, {
      userId: userSession.sub,
      drink: contract.fixtures.validDrink,
      modifiers: contract.fixtures.validModifiers,
    });
    expectStatus(res, contract.validationRules.forbiddenStatus);
    assertNoSensitiveLeak(res);
  });

  test('STRICT-02: should reject submit when userId does not match order owner', async () => {
    const res = await updateOrder(adminSession, orderId, null, {
      userId: 'spoofed-other-user-id',
      drink: contract.fixtures.validDrink,
      modifiers: contract.fixtures.validModifiers,
    });
    expectStatus(res, 403);
    assertNoSensitiveLeak(res);
  });

  test('TC-10b: should allow admin submit action with a valid drink order', async () => {
    const endpoint = getEndpointContract('TC-10');
    const res = await updateOrder(adminSession, orderId, null, {
      userId: userSession.sub,
      drink: contract.fixtures.validDrink,
      modifiers: contract.fixtures.validModifiers,
    });

    expectStatus(res, endpoint.successStatus);
    const updated = extractObject(res.data, endpoint);
    expect(updated.orderId).toBe(orderId);
  });

  test('TC-10c: should reject invalid drink submissions', async () => {
    const created = await createOrder(userSession, { orderId: `invalid-${Date.now()}` });
    const invalidOrderId = extractObject(created.data, getEndpointContract('TC-04')).orderId;

    const res = await updateOrder(adminSession, invalidOrderId, null, {
      userId: userSession.sub,
      drink: contract.fixtures.invalidDrink,
      modifiers: [],
    });
    expectStatus(res, contract.validationRules.badRequestStatus);
    assertNoSensitiveLeak(res);
  });

  test('STRICT-03: should reject PUT /orders/{id} with missing eventId, unknown order, or invalid action', async () => {
    const missingEvent = await request('put', `/orders/${orderId}`, {
      session: adminSession,
      headers: { 'Content-Type': 'application/json' },
      data: {},
    });
    expectStatus(missingEvent, 400);

    const unknownOrder = await updateOrder(adminSession, `missing-order-${Date.now()}`, 'make');
    expectStatus(unknownOrder, 404);

    const invalidAction = await updateOrder(adminSession, orderId, 'nonexistent_action');
    expectStatus(invalidAction, 400);
  });

  test('TC-08b: should allow admin list access after submit', async () => {
    const endpoint = getEndpointContract('TC-08');
    const res = await getOrders(adminSession, 'SUBMITTED');

    expectStatus(res, endpoint.successStatus);
    const orders = extractList(res.data, endpoint);
    expect(orders.some((item) => item.SK === orderId || item.orderId === orderId)).toBe(true);
  });

  test('TC-09: should allow admin order detail access', async () => {
    const endpoint = getEndpointContract('TC-09');
    const res = await getOrder(adminSession, orderId);

    expectStatus(res, endpoint.successStatus);
    const order = extractObject(res.data, endpoint);
    expect(order.orderId).toBe(orderId);
    expect(typeof order.orderState).toBe('string');
    expect(order.orderState).toContain(`${testEventId}-`);
  });

  test('TC-10d: should support make, unmake, and complete transitions for admin', async () => {
    const makeRes = await updateOrder(adminSession, orderId, 'make');
    expectStatus(makeRes, 200);

    const unmakeRes = await updateOrder(adminSession, orderId, 'unmake');
    expectStatus(unmakeRes, 200);
    const afterUnmake = extractObject((await getOrder(adminSession, orderId)).data, getEndpointContract('TC-09'));
    expect(afterUnmake.orderState).toBe(`${testEventId}-SUBMITTED`);

    const makeAgainRes = await updateOrder(adminSession, orderId, 'make');
    expectStatus(makeAgainRes, 200);

    const completeRes = await updateOrder(adminSession, orderId, 'complete');
    expectStatus(completeRes, 200);

    const finalOrderRes = await getOrder(adminSession, orderId);
    expectStatus(finalOrderRes, 200);
    const finalOrder = extractObject(finalOrderRes.data, getEndpointContract('TC-09'));
    expect(finalOrder.orderState).toBe(`${testEventId}-COMPLETED`);
  });

  test('TC-11a: should reject config updates for a non-admin user', async () => {
    const res = await updateConfig(userSession, { language: 'fr' });
    expectStatus(res, contract.validationRules.forbiddenStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-11b: should allow config updates for an admin user and persist language', async () => {
    const endpoint = getEndpointContract('TC-11');
    const res = await updateConfig(adminSession, { language: 'fr' });

    expectStatus(res, endpoint.successStatus);
    const payload = extractObject(res.data, endpoint);
    const updatedLanguage = payload.language !== undefined
      ? payload.language
      : (payload.config && payload.config.language);
    expect(updatedLanguage).toBe('fr');

    const getRes = await getConfig();
    expectStatus(getRes, 200);
    const persisted = extractObject(getRes.data, getEndpointContract('TC-01'));
    expect(persisted.language).toBe('fr');
  });
});
