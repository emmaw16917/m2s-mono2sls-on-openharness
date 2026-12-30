const {
  authProvider,
  prepareTarget,
  testEventId,
  request,
  expectStatus,
  getEndpointContract,
  extractObject,
  extractList,
  getQrCode,
  verifyQrCode,
  getMyOrders,
  createUserSession,
  createAdminSession,
} = require('./helpers');
const { assertNoSensitiveLeak } = require('./security-utils');

describe('QR Flow Contract', () => {
  let userSession;
  let adminSession;

  beforeAll(async () => {
    await prepareTarget();
    userSession = await createUserSession('qr-user');
    adminSession = await createAdminSession('qr-admin');
  });

  afterAll(async () => {
    await authProvider.teardown();
  });

  test('TC-07a: should create an order through QR verification and decrement availableTokens', async () => {
    const qrRes = await getQrCode(adminSession);
    expectStatus(qrRes, getEndpointContract('TC-06').successStatus);
    const qrPayload = extractObject(qrRes.data, getEndpointContract('TC-06'));

    const verifyRes = await verifyQrCode(userSession, qrPayload.qrCode);
    expectStatus(verifyRes, getEndpointContract('TC-07').successStatus);
    const verifyPayload = extractObject(verifyRes.data, getEndpointContract('TC-07'));

    expect(typeof verifyPayload.orderId).toBe('string');
    expect(typeof verifyPayload.availableTokens).toBe('number');
    expect(verifyPayload.availableTokens).toBe(2);

    const myOrdersRes = await getMyOrders(userSession);
    expectStatus(myOrdersRes, getEndpointContract('TC-05').successStatus);
    const myOrders = extractList(myOrdersRes.data, getEndpointContract('TC-05'));
    expect(myOrders.some((item) => item.SK === verifyPayload.orderId || item.orderId === verifyPayload.orderId)).toBe(true);

    const secondRes = await verifyQrCode(userSession, qrPayload.qrCode);
    expectStatus(secondRes, getEndpointContract('TC-07').successStatus);
    const secondPayload = extractObject(secondRes.data, getEndpointContract('TC-07'));
    expect(secondPayload.availableTokens).toBe(verifyPayload.availableTokens - 1);
  });

  test('TC-07b: should reject invalid QR token with 400', async () => {
    const res = await verifyQrCode(userSession, 'INVALID_QR_TOKEN_000');
    expectStatus(res, 400);
    assertNoSensitiveLeak(res);
  });

  test('TC-07c: should reject QR verification missing eventId or token', async () => {
    const missingToken = await request('post', '/qr-code', {
      session: userSession,
      params: { eventId: testEventId },
    });
    expectStatus(missingToken, 400);

    const missingEvent = await request('post', '/qr-code', {
      session: userSession,
      params: { token: 'SOME_TOKEN' },
    });
    expectStatus(missingEvent, 400);
  });
});
