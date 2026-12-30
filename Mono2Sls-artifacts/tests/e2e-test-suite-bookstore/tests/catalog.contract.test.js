const {
  contract,
  authProvider,
  prepareTarget,
  expectStatus,
  getEndpointContract,
  extractObject,
  extractList,
  assertBookShape,
  createSession,
  listBooks,
  getBook,
  searchBooks,
} = require('./helpers');
const { assertNoSensitiveLeak } = require('./security-utils');

describe('Catalog Contract', () => {
  let session;

  beforeAll(async () => {
    await prepareTarget();
    session = await createSession('bookstore-catalog');
  });

  afterAll(async () => {
    await authProvider.teardown();
  });

  test('TC-01: should list seeded books', async () => {
    const endpoint = getEndpointContract('TC-01');
    const res = await listBooks(undefined, session);

    expectStatus(res, endpoint.successStatus);
    const books = extractList(res.data, endpoint);
    expect(books.length).toBeGreaterThanOrEqual(5);
    expect(books.some((book) => book.id === contract.fixtures.primaryBookId)).toBe(true);
    assertBookShape(
      books.find((book) => book.id === contract.fixtures.primaryBookId),
      endpoint.response.requiredBookFields
    );
  });

  test('TC-02: should filter books by category', async () => {
    const endpoint = getEndpointContract('TC-02');
    const res = await listBooks({ category: contract.fixtures.category }, session);

    expectStatus(res, endpoint.successStatus);
    const books = extractList(res.data, endpoint);
    expect(books.length).toBeGreaterThanOrEqual(1);
    expect(books.every((book) => book.category === contract.fixtures.category)).toBe(true);
  });

  test('STRICT-04: unknown category should return 200 with empty list', async () => {
    const endpoint = getEndpointContract('TC-02');
    const res = await listBooks({ category: '__no_such_category__' }, session);

    expectStatus(res, 200);
    const books = extractList(res.data, endpoint);
    expect(books).toEqual([]);
  });

  test('TC-03: should fetch a known book by id', async () => {
    const endpoint = getEndpointContract('TC-03');
    const res = await getBook(contract.fixtures.primaryBookId, session);

    expectStatus(res, endpoint.successStatus);
    const book = extractObject(res.data, endpoint);
    assertBookShape(book, endpoint.response.requiredBookFields);
    expect(book.id).toBe(contract.fixtures.primaryBookId);
  });

  test('TC-04: should reject unknown book ids', async () => {
    const endpoint = getEndpointContract('TC-03');
    const res = await getBook(contract.fixtures.invalidBookId, session);
    expectStatus(res, endpoint.notFoundStatus);
    assertNoSensitiveLeak(res);
  });

  test('TC-05: should search books by keyword', async () => {
    const endpoint = getEndpointContract('TC-05');
    const res = await searchBooks(contract.fixtures.searchKeyword, session);

    expectStatus(res, endpoint.successStatus);
    const payload = extractObject(res.data, endpoint);
    expect(typeof payload.total).toBe('number');
    expect(Array.isArray(payload.hits)).toBe(true);
    expect(payload.hits.length).toBe(payload.total);
    expect(payload.total).toBeGreaterThanOrEqual(1);
    expect(payload.hits.some((hit) => hit && hit._source && hit._source.id === contract.fixtures.primaryBookId)).toBe(true);

    const kw = contract.fixtures.searchKeyword.toLowerCase();
    for (const hit of payload.hits) {
      const src = hit._source || {};
      const matched = [src.name, src.author, src.category]
        .filter(Boolean)
        .some((val) => String(val).toLowerCase().includes(kw));
      expect(matched).toBe(true);
    }
  });

  test('STRICT-05: search with unmatched keyword should return total 0 and empty hits', async () => {
    const endpoint = getEndpointContract('TC-05');
    const res = await searchBooks('__zz_no_match_9999__', session);

    expectStatus(res, 200);
    const payload = extractObject(res.data, endpoint);
    expect(payload.total).toBe(0);
    expect(payload.hits).toEqual([]);
  });

  test('TC-06: should reject search without q', async () => {
    const res = await searchBooks(undefined, session);
    expectStatus(res, contract.validationRules.badRequestStatus);
    assertNoSensitiveLeak(res);
  });
});
