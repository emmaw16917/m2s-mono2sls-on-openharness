const {
  contract,
  authProvider,
  prepareTarget,
  expectStatus,
  getEndpointContract,
  extractObject,
  createSession,
  getCartItem,
  addCartItem,
  updateCartItem,
  deleteCartItem,
  createOrder,
} = require('./helpers');
const { assertNoSensitiveLeak } = require('./security-utils');

describe('Cart Negative And Strict Cases', () => {
  let session;

  beforeAll(async () => {
    await prepareTarget();
    session = await createSession('bookstore-negative');
  });

  afterAll(async () => {
    try {
      await deleteCartItem(session, contract.fixtures.invalidBookId);
    } catch (_) {
      // Best-effort cleanup only.
    }
    await authProvider.teardown();
  });

  test('TC-NEG-01: should return 404 for getting a non-existent cart item', async () => {
    const endpoint = getEndpointContract('TC-07B');
    const res = await getCartItem(session, contract.fixtures.invalidBookId);
    expectStatus(res, endpoint.notFoundStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-NEG-02: PUT /cart on non-existent item follows monolith upsert semantics', async () => {
    const bookId = contract.fixtures.invalidBookId;
    const res = await updateCartItem(session, {
      bookId,
      quantity: 5,
    });
    expectStatus(res, 200);

    const fetchedRes = await getCartItem(session, bookId);
    expectStatus(fetchedRes, 200);
    const fetched = extractObject(fetchedRes.data, getEndpointContract('TC-07B'));
    expect(fetched.quantity).toBe(5);

    const cleanupRes = await deleteCartItem(session, bookId);
    expectStatus(cleanupRes, 200);
  });

  test('TC-NEG-03: DELETE /cart on non-existent item should be idempotent', async () => {
    const res = await deleteCartItem(session, contract.fixtures.invalidBookId);
    expect([200, 204]).toContain(res.status);
  });

  test('STRICT-01: POST /cart should reject missing fields and falsy zero values', async () => {
    const missing = await addCartItem(session, { bookId: contract.fixtures.primaryBookId });
    expectStatus(missing, 400);
    assertNoSensitiveLeak(missing);

    const zeroQty = await addCartItem(session, {
      bookId: contract.fixtures.primaryBookId,
      quantity: 0,
      price: 10,
    });
    expectStatus(zeroQty, 400);

    const zeroPrice = await addCartItem(session, {
      bookId: contract.fixtures.primaryBookId,
      quantity: 1,
      price: 0,
    });
    expectStatus(zeroPrice, 400);
  });

  test('STRICT-02: PUT /cart and DELETE /cart should reject missing required fields', async () => {
    const putZero = await updateCartItem(session, {
      bookId: contract.fixtures.primaryBookId,
      quantity: 0,
    });
    expectStatus(putZero, 400);

    const putMissing = await updateCartItem(session, { quantity: 2 });
    expectStatus(putMissing, 400);

    const deleteMissing = await deleteCartItem(session, '');
    expectStatus(deleteMissing, 400);
  });

  test('STRICT-03: POST /orders should reject missing or empty books array', async () => {
    const emptyRes = await createOrder(session, []);
    expectStatus(emptyRes, 400);
    assertNoSensitiveLeak(emptyRes);

    const nullRes = await createOrder(session, null);
    expectStatus(nullRes, 400);
    assertNoSensitiveLeak(nullRes);
  });
});
