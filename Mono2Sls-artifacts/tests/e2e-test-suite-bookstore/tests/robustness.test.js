const {
  contract,
  authProvider,
  prepareTarget,
  expectStatus,
  getEndpointContract,
  extractList,
  extractObject,
  createSession,
  listBooks,
  getBook,
  searchBooks,
  addCartItem,
  getCart,
  deleteCartItem,
} = require('./helpers');
const { assertNoSensitiveLeak } = require('./security-utils');

describe('Robustness', () => {
  let session;

  beforeAll(async () => {
    await prepareTarget();
    session = await createSession('bookstore-robustness');
  });

  afterAll(async () => {
    await authProvider.teardown();
  });

  test('ROB-01: catalog responses should return valid JSON with correct Content-Type', async () => {
    const endpoint = getEndpointContract('TC-01');
    const res = await listBooks(undefined, session);

    expectStatus(res, endpoint.successStatus);
    expect(res.headers['content-type']).toMatch(/application\/json/);
    expect(typeof res.data).toBe('object');
  });

  test('ROB-02: should handle concurrent book detail requests', async () => {
    const endpoint = getEndpointContract('TC-03');
    const promises = Array.from({ length: 5 }, () =>
      getBook(contract.fixtures.primaryBookId, session)
    );

    const results = await Promise.all(promises);
    for (const res of results) {
      expectStatus(res, endpoint.successStatus);
      const product = extractObject(res.data, endpoint);
      expect(product.id).toBe(contract.fixtures.primaryBookId);
    }
  });

  test('ROB-03: list and get should return consistent data for the same book', async () => {
    const listEndpoint = getEndpointContract('TC-01');
    const getEndpoint = getEndpointContract('TC-03');

    const listRes = await listBooks(undefined, session);
    expectStatus(listRes, listEndpoint.successStatus);
    const books = extractList(listRes.data, listEndpoint);
    const fromList = books.find((book) => book.id === contract.fixtures.primaryBookId);
    expect(fromList).toBeDefined();

    const getRes = await getBook(contract.fixtures.primaryBookId, session);
    expectStatus(getRes, getEndpoint.successStatus);
    const fromGet = extractObject(getRes.data, getEndpoint);

    expect(fromGet.name).toBe(fromList.name);
    expect(fromGet.author).toBe(fromList.author);
    expect(fromGet.price).toBe(fromList.price);
  });

  test('ROB-04: search should handle special characters gracefully', async () => {
    const res = await searchBooks('test<script>alert(1)</script>', session);
    expectStatus(res, 200);
    assertNoSensitiveLeak(res);
  });

  test('ROB-05: concurrent cart additions of distinct books should not drop items', async () => {
    const bookIds = Array.from({ length: 5 }, (_, i) => `rob05-concurrent-${Date.now()}-${i}`);
    try {
      const results = await Promise.all(
        bookIds.map((bookId, idx) => addCartItem(session, {
          bookId,
          quantity: idx + 1,
          price: 10 + idx,
        }))
      );
      for (const r of results) {
        expectStatus(r, getEndpointContract('TC-07C').successStatus);
      }

      const cartRes = await getCart(session);
      expectStatus(cartRes, 200);
      const items = extractList(cartRes.data, getEndpointContract('TC-07'));
      for (let i = 0; i < bookIds.length; i += 1) {
        const found = items.find((item) => item.bookId === bookIds[i]);
        expect(found).toBeDefined();
        expect(found.quantity).toBe(i + 1);
      }
    } finally {
      await Promise.all(
        bookIds.map((bookId) => deleteCartItem(session, bookId).catch(() => {}))
      );
    }
  });
});
