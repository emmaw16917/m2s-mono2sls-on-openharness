const {
  contract,
  authProvider,
  prepareTarget,
  request,
  expectStatus,
  getEndpointContract,
  createSession,
  addCartItem,
  getCart,
  getCartItem,
  updateCartItem,
  deleteCartItem,
  createOrder,
  listOrders,
  extractList,
  extractObject,
} = require('./helpers');
const { getHostileAuthHeaders, assertNoSensitiveLeak } = require('./security-utils');

describe('L-Sec: Auth Enforcement And Tenant Isolation', () => {
  beforeAll(async () => {
    await prepareTarget();
  });

  test('SEC-01: all 11 protected business endpoints should reject unauthenticated access', async () => {
    const protectedRequests = [
      { method: 'get', path: '/books' },
      { method: 'get', path: `/books/${contract.fixtures.primaryBookId}` },
      { method: 'get', path: '/search', params: { q: contract.fixtures.searchKeyword } },
      { method: 'get', path: '/bestsellers' },
      { method: 'get', path: '/cart' },
      { method: 'get', path: `/cart/${contract.fixtures.primaryBookId}` },
      {
        method: 'post',
        path: '/cart',
        headers: { 'Content-Type': 'application/json' },
        data: { bookId: contract.fixtures.primaryBookId, quantity: 1, price: 10 },
      },
      {
        method: 'put',
        path: '/cart',
        headers: { 'Content-Type': 'application/json' },
        data: { bookId: contract.fixtures.primaryBookId, quantity: 2 },
      },
      {
        method: 'delete',
        path: '/cart',
        headers: { 'Content-Type': 'application/json' },
        data: { bookId: contract.fixtures.primaryBookId },
      },
      {
        method: 'post',
        path: '/orders',
        headers: { 'Content-Type': 'application/json' },
        data: { books: [{ bookId: contract.fixtures.primaryBookId, quantity: 1, price: 10 }] },
      },
      { method: 'get', path: '/orders' },
    ];

    for (const req of protectedRequests) {
      const res = await request(req.method, req.path, {
        headers: req.headers,
        data: req.data,
        params: req.params,
      });
      expectStatus(res, contract.validationRules.unauthenticatedStatus);
      assertNoSensitiveLeak(res);
    }
  });

  test('SEC-02: hostile bearer tokens should be rejected on protected endpoints', async () => {
    const targets = [
      { method: 'get', path: '/cart' },
      { method: 'get', path: '/books' },
      { method: 'get', path: '/orders' },
    ];

    for (const hostile of getHostileAuthHeaders()) {
      for (const target of targets) {
        const res = await request(target.method, target.path, {
          headers: { Authorization: hostile.Authorization },
        });
        expectStatus(res, contract.validationRules.unauthenticatedStatus);
        assertNoSensitiveLeak(res);
      }
    }
  });

  test('SEC-03: x-customer-id dev-mode bypass header without JWT must be rejected', async () => {
    const res = await request('get', '/cart', {
      headers: { 'x-customer-id': 'spoofed-customer-id' },
    });
    expectStatus(res, contract.validationRules.unauthenticatedStatus);
    assertNoSensitiveLeak(res);
  });

  describe('Cross-tenant isolation', () => {
    let userA;
    let userB;
    let orderIdA;
    const bookId = contract.fixtures.secondaryBookId;

    beforeAll(async () => {
      userA = await createSession('bookstore-sec-a');
      userB = await createSession('bookstore-sec-b');

      const addRes = await addCartItem(userA, { bookId, quantity: 2, price: 89 });
      expectStatus(addRes, getEndpointContract('TC-07C').successStatus);

      const orderRes = await createOrder(userA, [{ bookId, quantity: 1, price: 89 }]);
      expectStatus(orderRes, getEndpointContract('TC-08').successStatus);
      orderIdA = extractObject(orderRes.data, getEndpointContract('TC-08')).orderId;

      // Re-add item to userA cart so write/delete isolation tests verify intact state.
      const reAddRes = await addCartItem(userA, { bookId, quantity: 2, price: 89 });
      expectStatus(reAddRes, getEndpointContract('TC-07C').successStatus);
    });

    afterAll(async () => {
      try {
        await deleteCartItem(userA, bookId);
      } catch (_) {
        // Best-effort cleanup only.
      }
      await authProvider.teardown();
    });

    test('SEC-04: user B cannot see user A cart items or orders', async () => {
      const cartB = await getCart(userB);
      expectStatus(cartB, 200);
      expect(extractList(cartB.data, getEndpointContract('TC-07')).some((item) => item.bookId === bookId)).toBe(false);

      const itemB = await getCartItem(userB, bookId);
      expectStatus(itemB, 404);

      const ordersB = await listOrders(userB);
      expectStatus(ordersB, 200);
      expect(extractList(ordersB.data, getEndpointContract('TC-09')).some((o) => o.orderId === orderIdA)).toBe(false);
    });

    test('SEC-05: user B PUT/DELETE cannot mutate user A cart item', async () => {
      await updateCartItem(userB, { bookId, quantity: 99 });
      await deleteCartItem(userB, bookId);

      const itemA = await getCartItem(userA, bookId);
      expectStatus(itemA, 200);
      const item = extractObject(itemA.data, getEndpointContract('TC-07B'));
      expect(item.quantity).toBe(2);
    });
  });
});
