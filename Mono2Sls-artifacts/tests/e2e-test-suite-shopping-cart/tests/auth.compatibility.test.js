const {
  contract,
  authProvider,
  prepareTarget,
  getRuntimeState,
  expectStatus,
  request,
  extractList,
  findCartItem,
  getEndpointContract,
  createAnonymousSession,
  createSession,
  getCart,
  addToCart,
  migrateCart,
  checkoutCart,
} = require('./helpers');
const { getHostileAuthHeaders, assertNoSensitiveLeak } = require('./security-utils');

describe('L-Sec: Auth Compatibility And Cart Isolation', () => {
  let runtimeState;

  beforeAll(async () => {
    await prepareTarget();
    runtimeState = getRuntimeState();
  });

  afterAll(async () => {
    await authProvider.teardown();
  });

  test('SEC-01: should reject cart migration without authentication', async () => {
    const anonymous = createAnonymousSession('auth01');
    const res = await migrateCart(anonymous);
    expectStatus(res, contract.validationRules.unauthenticatedStatus);
    assertNoSensitiveLeak(res);
  });

  test('SEC-02: should reject checkout without authentication', async () => {
    const anonymous = createAnonymousSession('auth02');
    const res = await checkoutCart(anonymous);
    expectStatus(res, contract.validationRules.unauthenticatedStatus);
    assertNoSensitiveLeak(res);
  });

  test('SEC-03: hostile bearer tokens should be rejected on migrate and checkout', async () => {
    for (const hostile of getHostileAuthHeaders()) {
      for (const path of ['/cart/migrate', '/cart/checkout']) {
        const res = await request('post', path, {
          headers: { Authorization: hostile.Authorization },
        });
        expectStatus(res, contract.validationRules.unauthenticatedStatus);
        assertNoSensitiveLeak(res);
      }
    }
  });

  test('SEC-04: anonymous carts with distinct cartId cookies must be isolated', async () => {
    const anonA = createAnonymousSession('sec-anon-a');
    const anonB = createAnonymousSession('sec-anon-b');
    const productId = runtimeState.fixtures.primaryProductId;

    await getCart(anonA);
    await getCart(anonB);
    expect(anonA.cookieJar.cartId).not.toBe(anonB.cookieJar.cartId);

    const addRes = await addToCart(anonA, productId, 1);
    expectStatus(addRes, [200, 201]);

    const cartB = await getCart(anonB);
    expectStatus(cartB, 200);
    const itemsB = extractList(cartB.data, getEndpointContract('TC-04'));
    expect(findCartItem(itemsB, productId)).toBeUndefined();
  });

  test('SEC-05: authenticated user B cannot see user A cart even with user A cartId cookie', async () => {
    const userA = await createSession('sec-user-a');
    const userB = await createSession('sec-user-b');
    const productId = runtimeState.fixtures.secondaryProductId;

    await getCart(userA);
    const addRes = await addToCart(userA, productId, 2);
    expectStatus(addRes, [200, 201]);

    // Attach user A's cartId cookie onto user B's authenticated session.
    userB.cookieJar = { ...userA.cookieJar };
    const cartB = await getCart(userB);
    expectStatus(cartB, 200);
    const itemsB = extractList(cartB.data, getEndpointContract('TC-04'));
    expect(findCartItem(itemsB, productId)).toBeUndefined();
  });
});
