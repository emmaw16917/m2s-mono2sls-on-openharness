const {
  prepareTarget,
  getRuntimeState,
  expectStatus,
  getEndpointContract,
  extractList,
  extractObject,
  createAnonymousSession,
  findCartItem,
  listProducts,
  getProduct,
  getCart,
  addToCart,
  updateCart,
  getCartTotal,
  pollUntil,
} = require('./helpers');

describe('Robustness', () => {
  let runtimeState;

  beforeAll(async () => {
    await prepareTarget();
    runtimeState = getRuntimeState();
  });

  test('ROB-01: catalog responses should return valid JSON with correct Content-Type', async () => {
    const endpoint = getEndpointContract('TC-01');
    const res = await listProducts();

    expectStatus(res, endpoint.successStatus);
    expect(res.headers['content-type']).toMatch(/application\/json/);
    expect(typeof res.data).toBe('object');
  });

  test('ROB-02: should handle concurrent product detail requests', async () => {
    const endpoint = getEndpointContract('TC-02');
    const productId = runtimeState.fixtures.primaryProductId;
    const promises = Array.from({ length: 5 }, () => getProduct(productId));

    const results = await Promise.all(promises);
    for (const res of results) {
      expectStatus(res, endpoint.successStatus);
      const product = extractObject(res.data, endpoint);
      expect(product.id).toBe(productId);
    }
  });

  test('ROB-03: list and get should return consistent data for the same product', async () => {
    const listEndpoint = getEndpointContract('TC-01');
    const getEndpoint = getEndpointContract('TC-02');
    const productId = runtimeState.fixtures.primaryProductId;

    const listRes = await listProducts();
    expectStatus(listRes, listEndpoint.successStatus);
    const products = extractList(listRes.data, listEndpoint);
    const fromList = products.find((product) => product.id === productId);
    expect(fromList).toBeDefined();

    const getRes = await getProduct(productId);
    expectStatus(getRes, getEndpoint.successStatus);
    const fromGet = extractObject(getRes.data, getEndpoint);

    expect(fromGet.name).toBe(fromList.name);
    expect(fromGet.price).toBe(fromList.price);
  });

  test('ROB-04: concurrent cart additions should preserve exact quantity and global total', async () => {
    const n = 5;
    const productId = runtimeState.fixtures.quaternaryProductId;
    const anonymous = createAnonymousSession('rob04-concurrent');

    const initialTotalRes = await getCartTotal(productId);
    expectStatus(initialTotalRes, getEndpointContract('TC-10').successStatus);
    const baselineTotal = Number(initialTotalRes.data?.quantity || 0);

    await getCart(anonymous);
    try {
      const results = await Promise.all(
        Array.from({ length: n }, () => addToCart(anonymous, productId, 1))
      );
      for (const r of results) {
        expectStatus(r, getEndpointContract('TC-05').successStatus);
      }

      const cartRes = await pollUntil(
        () => getCart(anonymous),
        (res) => {
          if (res.status !== 200) return false;
          const items = extractList(res.data, getEndpointContract('TC-04'));
          const item = findCartItem(items, productId);
          return item && item.quantity === n;
        }
      );
      const item = findCartItem(extractList(cartRes.data, getEndpointContract('TC-04')), productId);
      expect(item.quantity).toBe(n);

      const totalRes = await pollUntil(
        () => getCartTotal(productId),
        (res) => res.status === 200 && res.data && Number(res.data.quantity) === baselineTotal + n
      );
      expect(Number(totalRes.data.quantity)).toBe(baselineTotal + n);
    } finally {
      try {
        await updateCart(anonymous, productId, 0);
      } catch (_) {
        // Best-effort cleanup only.
      }
    }
  });
});
