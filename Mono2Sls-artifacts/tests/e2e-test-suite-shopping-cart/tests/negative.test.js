const {
  contract,
  authProvider,
  prepareTarget,
  getRuntimeState,
  expectStatus,
  request,
  extractList,
  getEndpointContract,
  createAnonymousSession,
  createSession,
  addToCart,
  getCart,
  updateCart,
  checkoutCart,
} = require('./helpers');
const { assertNoSensitiveLeak } = require('./security-utils');

describe('Negative And Strict Cases', () => {
  let runtimeState;

  beforeAll(async () => {
    await prepareTarget();
    runtimeState = getRuntimeState();
  });

  afterAll(async () => {
    await authProvider.teardown();
  });

  test('TC-NEG-01: should return 400/404 (never 500) when adding an invalid product to cart', async () => {
    const anonymous = createAnonymousSession('neg01');
    await getCart(anonymous);

    const res = await addToCart(anonymous, contract.fixtures.invalidProductId, 1);
    expect([400, 404]).toContain(res.status);
    assertNoSensitiveLeak(res);
  });

  test('TC-NEG-02: should return 400/404 (never 500) when updating a non-existent product', async () => {
    const anonymous = createAnonymousSession('neg02');
    await getCart(anonymous);

    const res = await updateCart(anonymous, contract.fixtures.invalidProductId, 5);
    expect([400, 404]).toContain(res.status);
    assertNoSensitiveLeak(res);
  });

  test('TC-NEG-03: checkout on an empty authenticated cart should succeed with empty products', async () => {
    const session = await createSession('neg03-user');
    const res = await checkoutCart(session);
    expectStatus(res, 200);
    const products = extractList(res.data, getEndpointContract('TC-09'));
    expect(products).toEqual([]);
  });

  test('STRICT-01: PUT /cart/{product_id} should reject negative quantity with 400', async () => {
    const anonymous = createAnonymousSession('strict01');
    await getCart(anonymous);

    const res = await updateCart(anonymous, runtimeState.fixtures.primaryProductId, -1);
    expectStatus(res, 400);
    assertNoSensitiveLeak(res);
  });

  test('STRICT-02: POST /cart and PUT /cart/{product_id} should reject empty/missing payloads with 400', async () => {
    const anonymous = createAnonymousSession('strict02');
    await getCart(anonymous);

    const postMissing = await request('post', '/cart', {
      session: anonymous,
      headers: { 'Content-Type': 'application/json' },
      data: { quantity: 1 },
    });
    expectStatus(postMissing, 400);
    assertNoSensitiveLeak(postMissing);

    const postEmpty = await request('post', '/cart', {
      session: anonymous,
      headers: { 'Content-Type': 'application/json' },
      data: {},
    });
    expectStatus(postEmpty, 400);

    const putEmpty = await request('put', `/cart/${runtimeState.fixtures.primaryProductId}`, {
      session: anonymous,
      headers: { 'Content-Type': 'application/json' },
      data: {},
    });
    expectStatus(putEmpty, 400);
    assertNoSensitiveLeak(putEmpty);
  });
});
