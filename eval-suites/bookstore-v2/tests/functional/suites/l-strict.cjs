'use strict';
/**
 * L-Strict - fine-grained source contract tier.
 *
 * Derived line-by-line from MONOLITH routes/*.js so a migrated variant cannot silently "improve"
 * behaviour: exact 400/401/404/409 codes, the exact error strings, the falsy-guard quirks
 * (quantity=0 is rejected because `!quantity` is true), PutItem last-write-wins on the cart,
 * the unvalidated POST /api/orders payload, and the Top-20 slice of the ranking read model.
 */

const a = require('../lib/assert.cjs');
const env = require('../lib/envelope.cjs');
const authLib = require('../lib/auth.cjs');
const fixtures = require('../lib/fixtures.cjs');
const { test } = require('../lib/runner.cjs');

async function fx(ctx) {
  return fixtures.ensureFixtures(ctx);
}

test('L-Strict', 'STRICT-001 register: missing email / missing password -> 400 exact message', async (ctx) => {
  await fx(ctx);
  const noEmail = await ctx.http('POST', '/api/auth/register', { body: { password: 'Bench#2026pw' } });
  env.expectError(noEmail, 400, 'Email and password are required', 'register without email');
  const noPass = await ctx.http('POST', '/api/auth/register', { body: { email: `rsi-np-${ctx.stamp}@bench.local` } });
  env.expectError(noPass, 400, 'Email and password are required', 'register without password');
  const empty = await ctx.http('POST', '/api/auth/register', { body: {} });
  a.eq(empty.status, 400, 'register with an empty body');
});

test('L-Strict', 'STRICT-002 register: malformed email -> 400 "Invalid email format" (validation order pinned)', async (ctx) => {
  await fx(ctx);
  for (const email of ['plainstring', 'a@b', 'no-at-sign.example.com', 'spaces in@example.com', '@missing.local']) {
    const res = await ctx.http('POST', '/api/auth/register', { body: { email, password: 'Bench#2026pw' } });
    env.expectError(res, 400, 'Invalid email format', `register email="${email}"`);
  }
  // email is validated before password strength: short password + bad email must report the email error
  const both = await ctx.http('POST', '/api/auth/register', { body: { email: 'bad', password: '123' } });
  env.expectError(both, 400, 'Invalid email format', 'email check precedes password check');
});

test('L-Strict', 'STRICT-003 register: password shorter than 6 chars -> 400 exact message; 6 chars accepted', async (ctx) => {
  await fx(ctx);
  const short = await ctx.http('POST', '/api/auth/register', { body: { email: `rsi-short-${ctx.stamp}@bench.local`, password: '12345' } });
  env.expectError(short, 400, 'Password must be at least 6 characters long', '5-char password');
  const exact = await ctx.http('POST', '/api/auth/register', { body: { email: `rsi-exact-${ctx.stamp}@bench.local`, password: '123456' } });
  a.eq(exact.status, 201, '6-char password is the documented minimum');
  a.eq(exact.json.user.name, `rsi-exact-${ctx.stamp}`, 'name defaults to the email local part when omitted');
});

test('L-Strict', 'STRICT-004 register: duplicate email -> 409 and no second account', async (ctx) => {
  await fx(ctx);
  const email = `rsi-dup-${ctx.stamp}@bench.local`;
  const first = await ctx.http('POST', '/api/auth/register', { body: { email, password: 'Bench#2026pw', name: 'Dup One' } });
  a.eq(first.status, 201, 'first register');
  const second = await ctx.http('POST', '/api/auth/register', { body: { email, password: 'Bench#2026pw', name: 'Dup Two' } });
  env.expectError(second, 409, 'User with this email already exists', 'duplicate register');
  const login = await ctx.http('POST', '/api/auth/login', { body: { email, password: 'Bench#2026pw' } });
  a.eq(login.status, 200, 'still exactly one account');
  a.eq(login.json.user.name, 'Dup One', 'the original document must not be overwritten');
  a.eq(login.json.user.userId, first.json.user.userId, 'userId stable across duplicate attempts');
});

test('L-Strict', 'STRICT-005 register/login 2xx contract: message + user projection + two distinct JWTs', async (ctx) => {
  await fx(ctx);
  const email = `rsi-proj-${ctx.stamp}@bench.local`;
  const reg = await ctx.http('POST', '/api/auth/register', { body: { email, password: 'Bench#2026pw', name: 'Projection' } });
  a.eq(reg.status, 201, 'register status');
  a.eq(reg.json.message, 'User registered successfully', 'register message');
  a.eq(Object.keys(reg.json).sort().join(','), 'accessToken,message,refreshToken,user', 'register payload keys');
  a.eq(reg.json.user.password, undefined, 'register must not echo the password');
  for (const k of ['accessToken', 'refreshToken']) {
    const parts = String(reg.json[k] || '').split('.');
    a.eq(parts.length, 3, `${k} must be a compact JWS`);
    const header = JSON.parse(Buffer.from(parts[0], 'base64url').toString('utf-8'));
    const payload = JSON.parse(Buffer.from(parts[1], 'base64url').toString('utf-8'));
    a.ok(['HS256'].includes(header.alg), `${k} alg ${header.alg}`);
    a.eq(payload.iss, 'bookstore-api', `${k} issuer`);
    a.ok(payload.userId === reg.json.user.userId, `${k} carries userId`);
    a.ok(typeof payload.exp === 'number' && payload.exp > payload.iat, `${k} has a future expiry`);
  }
  a.ok(reg.json.accessToken !== reg.json.refreshToken, 'access and refresh tokens must differ');
  const login = await ctx.http('POST', '/api/auth/login', { body: { email, password: 'Bench#2026pw' } });
  a.eq(login.status, 200, 'login status');
  a.eq(login.json.message, 'Login successful', 'login message');
  a.eq(Object.keys(login.json).sort().join(','), 'accessToken,message,refreshToken,user', 'login payload keys');
});

test('L-Strict', 'STRICT-006 login: missing fields -> 400; unknown email and wrong password -> identical 401 (no enumeration)', async (ctx) => {
  await fx(ctx);
  const missing = await ctx.http('POST', '/api/auth/login', { body: { email: 'nobody@bench.local' } });
  env.expectError(missing, 400, 'Email and password are required', 'login without password');
  const unknown = await ctx.http('POST', '/api/auth/login', { body: { email: `rsi-ghost-${ctx.stamp}@bench.local`, password: 'Bench#2026pw' } });
  env.expectError(unknown, 401, 'Invalid email or password', 'unknown email');
  const f = await fx(ctx);
  const wrong = await ctx.http('POST', '/api/auth/login', { body: { email: f.alice.email, password: 'WrongPass#1' } });
  env.expectError(wrong, 401, 'Invalid email or password', 'wrong password');
  a.eq(wrong.json.error, unknown.json.error, '401 bodies must be indistinguishable');
});

test('L-Strict', 'STRICT-007 refresh: missing body -> 400, tampered token -> 401, valid token -> usable access token', async (ctx) => {
  const f = await fx(ctx);
  const noBody = await ctx.http('POST', '/api/auth/refresh', { body: {} });
  env.expectError(noBody, 400, 'Refresh token is required', 'refresh without a token');
  const tampered = await ctx.http('POST', '/api/auth/refresh', { body: { refreshToken: `${f.alice.refreshToken}x` } });
  env.expectError(tampered, 401, 'Invalid or expired refresh token', 'tampered refresh token');
  const good = await ctx.http('POST', '/api/auth/refresh', { body: { refreshToken: f.alice.refreshToken } });
  a.eq(good.status, 200, 'valid refresh');
  a.eq(Object.keys(good.json).join(','), 'accessToken', 'refresh response body is exactly {accessToken}');
  const me = await ctx.http('GET', '/api/auth/me', { token: good.json.accessToken });
  a.eq(me.status, 200, 'the refreshed token authenticates');
});

test('L-Strict', 'STRICT-008 /api/auth/me document shape: user object with epoch timestamps and no password', async (ctx) => {
  const f = await fx(ctx);
  const res = await ctx.http('GET', '/api/auth/me', { token: f.alice.accessToken });
  a.eq(res.status, 200, 'me status');
  a.eq(Object.keys(res.json).join(','), 'user', 'me payload is exactly {user}');
  const keys = Object.keys(res.json.user).sort().join(',');
  a.eq(keys, 'createdAt,email,name,updatedAt,userId', 'stored user projection');
  a.ok(Math.abs(res.json.user.updatedAt - Date.now()) < 15 * 60 * 1000, 'updatedAt is a recent epoch-ms number');
});

test('L-Strict', 'STRICT-009 book detail: unknown id -> 404 "Book not found"; existing id -> 200 with full document', async (ctx) => {
  const f = await fx(ctx);
  const miss = await ctx.http('GET', `/api/books/${f.unknownBookId}`, { token: f.alice.accessToken });
  env.expectError(miss, 404, 'Book not found', 'unknown book id');
  const id = f.detailIds[0];
  const hit = await ctx.http('GET', `/api/books/${id}`, { token: f.alice.accessToken });
  a.eq(hit.status, 200, 'known book id');
  const want = f.byId.get(id);
  for (const k of ['id', 'name', 'author', 'category', 'price', 'rating', 'cover']) {
    a.eq(hit.json[k], want[k], `detail field "${k}"`);
  }
});

test('L-Strict', 'STRICT-010 category filter: unknown category -> 200 [] (GSI miss is an empty result, not a 404)', async (ctx) => {
  const f = await fx(ctx);
  const res = await ctx.http('GET', `/api/books?category=no-such-category-${ctx.stamp}`, { token: f.alice.accessToken });
  a.eq(res.status, 200, 'unknown category status');
  a.isArray(res.json, 'unknown category payload');
  a.eq(res.json.length, 0, 'unknown category must yield an empty array');
});

test('L-Strict', 'STRICT-011 search: missing q -> 400 exact message; empty/whitespace q -> 400; no-match -> 200 total=0', async (ctx) => {
  const f = await fx(ctx);
  const token = f.alice.accessToken;
  const noQ = await ctx.http('GET', '/api/search', { token });
  env.expectError(noQ, 400, 'Missing required query parameter: q', 'search without q');
  const emptyQ = await ctx.http('GET', '/api/search?q=', { token });
  env.expectError(emptyQ, 400, 'Missing required query parameter: q', 'search with empty q');
  const miss = await ctx.http('GET', `/api/search?q=${encodeURIComponent(`zz-${ctx.stamp}-nothing`)}`, { token });
  a.eq(miss.status, 200, 'no-match search is 200');
  a.eq(miss.json.total, 0, 'no-match total');
  a.deepEq(miss.json.hits, [], 'no-match hits');
});

test('L-Strict', 'STRICT-012 search semantics: case-insensitive substring across name/author/category with hits[]._source shape', async (ctx) => {
  const f = await fx(ctx);
  const token = f.alice.accessToken;
  const cat = f.categories[0];
  const lower = await ctx.http('GET', `/api/search?q=${cat}`, { token });
  const upper = await ctx.http('GET', `/api/search?q=${cat.toUpperCase()}`, { token });
  a.eq(lower.status, 200, 'lowercase query');
  a.eq(upper.status, 200, 'uppercase query');
  a.eq(upper.json.total, lower.json.total, 'case must not change the result count');
  const ids = lower.json.hits.map((h) => h._source.id).sort();
  const expected = f.catalog.filter((b) => `${b.name} ${b.author} ${b.category}`.toLowerCase().includes(cat.toLowerCase())).map((b) => b.id).sort();
  a.deepEq(ids, expected, 'filter set must equal the documented substring rule');
  a.ok(ids.length > 0, 'the seeded category must produce hits');
});

test('L-Strict', 'STRICT-013 cart add: every required field is enforced and falsy values are rejected (400 exact message)', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-cartstrict');
  const token = shopper.accessToken;
  const msg = 'Missing required fields: bookId, quantity, price';
  const variants = [
    { quantity: 1, price: 1 },
    { bookId: f.cartIds[4], price: 1 },
    { bookId: f.cartIds[4], quantity: 1 },
    { bookId: f.cartIds[4], quantity: 0, price: 1 },
    { bookId: f.cartIds[4], quantity: 1, price: 0 },
    {},
  ];
  for (const body of variants) {
    const res = await ctx.http('POST', '/api/cart', { token, body });
    env.expectError(res, 400, msg, `POST /api/cart ${JSON.stringify(body)}`);
  }
  const leak = await ctx.http('GET', `/api/cart/${f.cartIds[4]}`, { token });
  a.eq(leak.status, 404, 'rejected adds must not persist a row');
});

test('L-Strict', 'STRICT-014 cart update: quantity falsy -> 400; missing bookId -> 400; update on an absent key creates it (UpdateExpression has no condition)', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-cartput');
  const token = shopper.accessToken;
  const noBook = await ctx.http('PUT', '/api/cart', { token, body: { quantity: 2 } });
  env.expectError(noBook, 400, 'Missing required fields: bookId, quantity', 'PUT without bookId');
  const zero = await ctx.http('PUT', '/api/cart', { token, body: { bookId: f.cartIds[5], quantity: 0 } });
  env.expectError(zero, 400, 'Missing required fields: bookId, quantity', 'PUT quantity=0');
  const ghost = await ctx.http('PUT', '/api/cart', { token, body: { bookId: `book-ghost-${ctx.stamp}`, quantity: 3 } });
  a.eq(ghost.status, 200, 'PUT on a missing composite key answers 200 (upsert semantics)');
  const back = await ctx.http('GET', `/api/cart/${`book-ghost-${ctx.stamp}`}`, { token });
  a.eq(back.status, 200, 'the upserted row is readable');
  a.eq(back.json.quantity, 3, 'upserted quantity');
  a.eq(back.json.customerId, shopper.userId, 'upsert row is tenant-scoped');
});

test('L-Strict', 'STRICT-015 cart remove: missing bookId -> 400 exact message; deleting an absent row is idempotent 200', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-cartdel');
  const token = shopper.accessToken;
  const bad = await ctx.http('DELETE', '/api/cart', { token, body: {} });
  env.expectError(bad, 400, 'Missing required field: bookId', 'DELETE without bookId');
  const ghost = await ctx.http('DELETE', '/api/cart', { token, body: { bookId: `book-ghost-${ctx.stamp}` } });
  a.eq(ghost.status, 200, 'DeleteItem on a missing key is idempotent');
  a.eq(ghost.json.message, 'Item removed from cart successfully', 'delete message');
});

test('L-Strict', 'STRICT-016 cart point-get: unknown line -> 404 "Item not found in cart"', async (ctx) => {
  const f = await fx(ctx);
  const res = await ctx.http('GET', `/api/cart/book-never-in-cart-${ctx.stamp}`, { token: f.alice.accessToken });
  env.expectError(res, 404, 'Item not found in cart', 'unknown cart line');
});

test('L-Strict', 'STRICT-017 checkout payload validation: missing / non-array / empty books -> 400 exact message', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-orderstrict');
  const token = shopper.accessToken;
  const casesList = [{}, { books: null }, { books: [] }, { books: { bookId: 'x' } }, { books: 'book-001' }];
  for (const body of casesList) {
    const res = await ctx.http('POST', '/api/orders', { token, body });
    env.expectError(res, 400, 'Missing or invalid books array', `POST /api/orders ${JSON.stringify(body)}`);
  }
  const history = await ctx.http('GET', '/api/orders', { token });
  a.eq(history.json.length, 0, 'rejected checkouts must not persist orders');
});

test('L-Strict', 'STRICT-018 checkout is intentionally unvalidated beyond the array check: sparse lines are accepted and stored verbatim', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-ordersparse');
  const token = shopper.accessToken;
  const sparse = { books: [{ bookId: f.checkoutIds[0] }, { bookId: f.checkoutIds[1], price: 3.5 }] };
  const res = await ctx.http('POST', '/api/orders', { token, body: sparse });
  a.eq(res.status, 200, 'source performs no per-line validation');
  a.eq(res.json.message, 'Order created successfully', 'checkout message');
  const history = await ctx.http('GET', '/api/orders', { token });
  const stored = history.json.find((o) => o.orderId === res.json.orderId);
  a.ok(stored, 'order persisted');
  a.eq(stored.books.length, 2, 'books array stored verbatim');
  a.eq(stored.books[0].bookId, f.checkoutIds[0], 'first line id');
  a.eq(stored.books[0].price, undefined, 'absent fields stay absent (no defaulting)');
});

test('L-Strict', 'STRICT-019 checkout clears only the checked-out cart lines of that tenant', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-orderscope');
  const token = shopper.accessToken;
  const keep = f.cartIds[6];
  const gone = f.cartIds[7];
  for (const id of [keep, gone]) {
    await ctx.http('POST', '/api/cart', { token, body: { bookId: id, quantity: 1, price: 4 } });
  }
  const order = await ctx.http('POST', '/api/orders', { token, body: { books: [{ bookId: gone, price: 4, quantity: 1 }] } });
  a.eq(order.status, 200, 'checkout');
  const keptRow = await ctx.http('GET', `/api/cart/${keep}`, { token });
  a.eq(keptRow.status, 200, 'untouched line survives checkout');
  const removed = await ctx.http('GET', `/api/cart/${gone}`, { token });
  a.eq(removed.status, 404, 'checked-out line is deleted');
});

test('L-Strict', 'STRICT-020 bestseller read model: descending salesCount order, Top-20 slice, no error envelope', async (ctx) => {
  const f = await fx(ctx);
  const token = f.alice.accessToken;
  const first = await ctx.http('GET', '/api/bestsellers', { token });
  a.eq(first.status, 200, 'bestsellers status');
  a.isArray(first.json, 'bestsellers array');
  a.ok(first.json.length <= 20, 'Top-20 slice honoured');

  // seed three books with strictly decreasing monotonic quantities, then verify the returned order
  const base = fixtures.monotonicQty(0);
  const q = [base + 300, base + 200, base + 100];
  const ids = [fixtures.probeId(ctx, 'rank-a'), fixtures.probeId(ctx, 'rank-b'), fixtures.probeId(ctx, 'rank-c')];
  const order = await ctx.http('POST', '/api/orders', {
    token,
    body: { books: ids.map((bookId, i) => ({ bookId, price: 5, quantity: q[i] })) },
  });
  a.eq(order.status, 200, 'rank seeding checkout');
  const seen = await env.pollUntil(ctx, '/api/bestsellers',
    (r) => r.status === 200 && Array.isArray(r.json) && ids.every((id) => r.json.includes(id)), { token, timeoutMs: env.T_FUNC_MS });
  a.ok(seen.met, 'all three probe ids must appear in the Top-20 within T_func');
  const ranks = ids.map((id) => seen.last.json.indexOf(id));
  a.deepEq(ranks, [...ranks].sort((x, y) => x - y), 'ranking must follow descending salesCount');
  a.eq(seen.last.json.length, new Set(seen.last.json).size, 'no duplicated bookId in the ranking');
});

test('L-Strict', 'STRICT-021 unmapped routes must not be served (no 200, no 5xx)', async (ctx) => {
  const f = await fx(ctx);
  for (const p of ['/recommendations', '/api/unknown', '/api/orders/123/items', '/']) {
    const res = await ctx.http('GET', p, { token: f.alice.accessToken });
    a.ok(res.status === 404 || res.status === 401 || res.status === 403,
      `${p} must not be routable, got ${res.status}`);
  }
});

test('L-Strict', 'STRICT-022 transport contract: JSON content-type on success and error bodies; malformed JSON body is rejected, not crash-looped', async (ctx) => {
  const f = await fx(ctx);
  const okRes = await ctx.http('GET', '/api/books', { token: f.alice.accessToken });
  env.expectJson(okRes, 'GET /api/books');
  const errRes = await ctx.http('GET', `/api/books/${f.unknownBookId}`, { token: f.alice.accessToken });
  env.expectJson(errRes, '404 body');
  const malformed = await ctx.http('POST', '/api/auth/login', { headers: { 'Content-Type': 'application/json' }, body: '{"email":' });
  a.eq(malformed.status, 400, `body-parser must reject truncated JSON with 400, got ${malformed.status}`);
  a.ok(malformed.status < 500, 'no 5xx for a malformed request body');
});
