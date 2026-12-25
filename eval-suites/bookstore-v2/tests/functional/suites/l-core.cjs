'use strict';
/**
 * L-Core - business flow / functional equivalence tier.
 * Covers the full storefront funnel: account -> catalog -> category -> detail -> search ->
 * cart CRUD -> checkout -> order history -> asynchronous bestseller materialisation (C4).
 */

const a = require('../lib/assert.cjs');
const env = require('../lib/envelope.cjs');
const fixtures = require('../lib/fixtures.cjs');
const { test } = require('../lib/runner.cjs');

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

async function fx(ctx) {
  return fixtures.ensureFixtures(ctx);
}

test('L-Core', 'CORE-001 storefront funnel happy path (register -> login -> browse -> cart -> checkout -> orders)', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-shopper');
  const login = await ctx.http('POST', '/api/auth/login', { body: { email: shopper.email, password: shopper.password } });
  a.eq(login.status, 200, 'login after register');
  const token = login.json.accessToken;
  a.ok(token && token.split('.').length === 3, 'login must return a JWT access token');

  const list = await ctx.http('GET', '/api/books', { token });
  a.eq(list.status, 200, 'list books');
  a.ok(list.json.length >= f.catalog.length, 'catalog reachable by the new shopper');

  const pick = f.detailIds[1];
  const detail = await ctx.http('GET', `/api/books/${pick}`, { token });
  a.eq(detail.status, 200, `detail ${pick}`);
  a.eq(detail.json.id, pick, 'detail id');

  const add = await ctx.http('POST', '/api/cart', { token, body: { bookId: pick, quantity: 2, price: detail.json.price } });
  a.eq(add.status, 200, 'add to cart');
  const cart = await ctx.http('GET', '/api/cart', { token });
  a.eq(cart.status, 200, 'get cart');
  a.ok(cart.json.some((i) => i.bookId === pick), `cart must contain ${pick}`);

  const order = await ctx.http('POST', '/api/orders', { token, body: { books: [{ bookId: pick, price: detail.json.price, quantity: 2 }] } });
  a.eq(order.status, 200, 'checkout');
  a.ok(UUID_RE.test(order.json.orderId), `orderId must be a uuid, got ${order.json.orderId}`);

  const orders = await ctx.http('GET', '/api/orders', { token });
  a.eq(orders.status, 200, 'order history');
  a.ok(orders.json.some((o) => o.orderId === order.json.orderId), 'order visible in history');

  const cartAfter = await ctx.http('GET', `/api/cart/${pick}`, { token });
  a.eq(cartAfter.status, 404, 'checked-out line removed from cart');
  return `order=${order.json.orderId}`;
});

test('L-Core', 'CORE-002 session lifecycle: login -> refresh -> authenticated /auth/me identity match', async (ctx) => {
  const f = await fx(ctx);
  const alice = f.alice;
  const refresh = await ctx.http('POST', '/api/auth/refresh', { body: { refreshToken: alice.refreshToken } });
  a.eq(refresh.status, 200, 'refresh with a genuine refreshToken');
  a.ok(typeof refresh.json.accessToken === 'string' && refresh.json.accessToken.split('.').length === 3,
    'refresh must return a new access token');

  const me = await ctx.http('GET', '/api/auth/me', { token: refresh.json.accessToken });
  a.eq(me.status, 200, '/api/auth/me with refreshed token');
  a.eq(me.json.user.email, alice.email, 'identity is derived from the token subject');
  a.eq(me.json.user.userId, alice.userId, 'userId match');
  env.expectNoLeak(me.json.user, '/api/auth/me');
});

test('L-Core', 'CORE-003 catalog browse returns the seeded catalog with complete item schema', async (ctx) => {
  const f = await fx(ctx);
  const res = await ctx.http('GET', '/api/books', { token: f.alice.accessToken });
  a.eq(res.status, 200, 'GET /api/books');
  a.isArray(res.json, 'books payload');
  a.ok(res.json.length >= 10, `catalog size ${res.json.length}`);
  for (const b of res.json.slice(0, 12)) {
    for (const key of ['id', 'name', 'author', 'category', 'price']) {
      a.ok(b[key] !== undefined, `book row missing "${key}": ${JSON.stringify(b).slice(0, 120)}`);
    }
    a.ok(typeof b.price === 'number' && b.price > 0, `price must be a positive number, got ${b.price}`);
  }
  const ids = res.json.map((b) => b.id);
  a.eq(new Set(ids).size, ids.length, 'catalog ids must be unique');
  return `${res.json.length} books`;
});

test('L-Core', 'CORE-004 category browse (GSI query) is consistent with the full catalog scan', async (ctx) => {
  const f = await fx(ctx);
  const token = f.alice.accessToken;
  let union = [];
  for (const category of f.categories) {
    const res = await ctx.http('GET', `/api/books?category=${encodeURIComponent(category)}`, { token });
    a.eq(res.status, 200, `category=${category}`);
    a.isArray(res.json, `category=${category} payload`);
    a.ok(res.json.length > 0, `category=${category} must return seeded rows (got empty)`);
    for (const b of res.json) a.eq(b.category, category, `category filter leaked ${b.id}`);
    union = union.concat(res.json.map((b) => b.id));
  }
  a.eq(new Set(union).size, union.length, 'a book must appear in exactly one category bucket');
  const all = await ctx.http('GET', '/api/books', { token });
  a.eq(all.json.length, union.length, `sum(category buckets)=${union.length} must equal full scan ${all.json.length}`);
  return `${f.categories.length} categories, ${union.length} rows`;
});

test('L-Core', 'CORE-005 book detail point-get returns the stored document (long-tail id sample)', async (ctx) => {
  const f = await fx(ctx);
  const token = f.alice.accessToken;
  for (const id of f.detailIds.slice(0, 8)) {
    const res = await ctx.http('GET', `/api/books/${id}`, { token });
    a.eq(res.status, 200, `GET /api/books/${id}`);
    a.eq(res.json.id, id, 'echoed id');
    const listed = f.byId.get(id);
    a.eq(res.json.name, listed.name, `name must match catalog row for ${id}`);
    a.eq(res.json.price, listed.price, `price must match catalog row for ${id}`);
  }
  return `${Math.min(8, f.detailIds.length)} ids sampled`;
});

test('L-Core', 'CORE-006 keyword search returns total + hits[]._source and matches the scan filter semantics', async (ctx) => {
  const f = await fx(ctx);
  const token = f.alice.accessToken;
  let checked = 0;
  for (const q of f.keywords) {
    const res = await ctx.http('GET', `/api/search?q=${encodeURIComponent(q)}`, { token });
    a.eq(res.status, 200, `search q=${q}`);
    a.ok(typeof res.json.total === 'number', 'total is numeric');
    a.isArray(res.json.hits, 'hits is an array');
    a.eq(res.json.hits.length, res.json.total, 'total must equal hits.length');
    for (const hit of res.json.hits) {
      const s = hit._source || {};
      const blob = `${s.name || ''} ${s.author || ''} ${s.category || ''}`.toLowerCase();
      a.ok(blob.includes(q.toLowerCase()), `hit ${s.id} must contain "${q}"`);
    }
    checked += 1;
    if (checked >= 8) break;
  }
  return `${checked} keywords`;
});

test('L-Core', 'CORE-007 cart CRUD state transition: add -> inspect -> update quantity -> remove', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-cart');
  const token = shopper.accessToken;
  const idA = f.cartIds[0];
  const idB = f.cartIds[1];

  const add = await ctx.http('POST', '/api/cart', { token, body: { bookId: idA, quantity: 1, price: 10.5 } });
  a.eq(add.status, 200, 'add A');
  const addB = await ctx.http('POST', '/api/cart', { token, body: { bookId: idB, quantity: 3, price: 20.25 } });
  a.eq(addB.status, 200, 'add B');

  const cart = await ctx.http('GET', '/api/cart', { token });
  a.eq(cart.status, 200, 'list cart');
  a.eq(cart.json.length, 2, `cart should hold 2 lines, got ${cart.json.length}`);
  const rowA = cart.json.find((i) => i.bookId === idA);
  a.eq(rowA.quantity, 1, 'stored quantity');
  a.eq(rowA.price, 10.5, 'stored price');
  a.eq(rowA.customerId, shopper.userId, 'cart row is keyed by the JWT subject');

  const one = await ctx.http('GET', `/api/cart/${idB}`, { token });
  a.eq(one.status, 200, 'point-get cart line');
  a.eq(one.json.quantity, 3, 'point-get quantity');

  const upd = await ctx.http('PUT', '/api/cart', { token, body: { bookId: idA, quantity: 7 } });
  a.eq(upd.status, 200, 'update quantity');
  const afterUpd = await ctx.http('GET', `/api/cart/${idA}`, { token });
  a.eq(afterUpd.json.quantity, 7, 'quantity must be updated to 7');

  const del = await ctx.http('DELETE', '/api/cart', { token, body: { bookId: idA } });
  a.eq(del.status, 200, 'remove line');
  const gone = await ctx.http('GET', `/api/cart/${idA}`, { token });
  a.eq(gone.status, 404, 'removed line is gone');
  const cart2 = await ctx.http('GET', '/api/cart', { token });
  a.eq(cart2.json.length, 1, 'one line left after delete');
});

test('L-Core', 'CORE-008 checkout consumes the cart and writes an order document', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-checkout');
  const token = shopper.accessToken;
  const ids = f.cartIds.slice(10, 13);
  for (const id of ids) {
    const add = await ctx.http('POST', '/api/cart', { token, body: { bookId: id, quantity: 2, price: 11.11 } });
    a.eq(add.status, 200, `seed cart ${id}`);
  }
  const books = ids.map((id) => ({ bookId: id, price: 11.11, quantity: 2 }));
  const order = await ctx.http('POST', '/api/orders', { token, body: { books } });
  a.eq(order.status, 200, 'checkout');
  a.ok(UUID_RE.test(order.json.orderId), 'orderId uuid');

  const orders = await ctx.http('GET', '/api/orders', { token });
  a.eq(orders.status, 200, 'order list');
  const stored = orders.json.find((o) => o.orderId === order.json.orderId);
  a.ok(stored, 'order must be persisted and readable through the public API');
  a.eq(stored.customerId, shopper.userId, 'order tenant');
  a.eq(stored.books.length, 3, 'order line count persisted');
  a.ok(typeof stored.orderDate === 'number' && stored.orderDate > 1_500_000_000_000, 'orderDate epoch ms');

  for (const id of ids) {
    const left = await ctx.http('GET', `/api/cart/${id}`, { token });
    a.eq(left.status, 404, `checked-out cart line ${id} must be removed`);
  }
});

test('L-Core', 'CORE-009 order history is scoped per shopper and accumulates multiple orders', async (ctx) => {
  const f = await fx(ctx);
  const s1 = await ctx.register('rsi-hist1');
  const s2 = await ctx.register('rsi-hist2');
  const ids = f.checkoutIds.slice(20, 24);
  const o1 = await ctx.http('POST', '/api/orders', { token: s1.accessToken, body: { books: [lineOf(f, ids[0])] } });
  const o2 = await ctx.http('POST', '/api/orders', { token: s1.accessToken, body: { books: [lineOf(f, ids[1])] } });
  const o3 = await ctx.http('POST', '/api/orders', { token: s2.accessToken, body: { books: [lineOf(f, ids[2])] } });
  for (const o of [o1, o2, o3]) a.eq(o.status, 200, 'checkout');

  const h1 = await ctx.http('GET', '/api/orders', { token: s1.accessToken });
  const h2 = await ctx.http('GET', '/api/orders', { token: s2.accessToken });
  a.eq(h1.json.length, 2, `shopper1 history size ${h1.json.length}`);
  a.eq(h2.json.length, 1, `shopper2 history size ${h2.json.length}`);
  a.ok(new Set([o1.json.orderId, o2.json.orderId]).size === 2, 'orderIds must be unique per checkout');
});

test('L-Core', 'CORE-010 bestseller read model returns a Top-20 list of book ids', async (ctx) => {
  const f = await fx(ctx);
  const res = await ctx.http('GET', '/api/bestsellers', { token: f.alice.accessToken });
  a.eq(res.status, 200, 'GET /api/bestsellers');
  a.isArray(res.json, 'bestsellers payload');
  a.ok(res.json.length <= 20, `Top-20 contract violated: ${res.json.length} rows`);
  for (const id of res.json) a.ok(typeof id === 'string', `bestseller entry must be a bookId string, got ${JSON.stringify(id)}`);
  a.eq(new Set(res.json).size, res.json.length, 'bestseller ids unique');
  return `${res.json.length} ranked ids`;
});

test('L-Core', 'CORE-011 C4 async edge: checkout materialises bestseller salesCount, observed only via the public read API', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-async');
  const token = shopper.accessToken;
  const qty = fixtures.monotonicQty();
  const probe = fixtures.probeId(ctx, 'async');
  const before = await ctx.http('GET', '/api/bestsellers', { token });
  a.eq(before.status, 200, 'baseline bestseller read');
  a.ok(!before.json.includes(probe), 'probe id must be absent before the order');

  const order = await ctx.http('POST', '/api/orders', {
    token,
    body: { books: [{ bookId: probe, price: 12.34, quantity: qty }] },
  });
  a.eq(order.status, 200, 'checkout must answer synchronously');
  a.ok(order.json.orderId, 'order id returned before the async side effect completes');

  const seen = await env.pollUntil(ctx, '/api/bestsellers', (r) => r.status === 200 && Array.isArray(r.json) && r.json.includes(probe), {
    token,
    timeoutMs: env.T_FUNC_MS,
  });
  a.ok(seen.met,
    `async bestseller effect not visible within T_func=${env.T_FUNC_MS}ms (attempts=${seen.attempts}, ` +
    `last=${seen.last ? `${seen.last.status} ${seen.last.raw.slice(0, 120)}` : 'n/a'})`);
  ctx.report.async_effects = ctx.report.async_effects || [];
  ctx.report.async_effects.push({ probe, completion_ms: seen.elapsedMs, polls: seen.attempts });
  return `visible after ${seen.elapsedMs} ms / ${seen.attempts} polls`;
});

test('L-Core', 'CORE-012 C4 async fan-out: multi-line basket materialises every ordered book', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-fanout');
  const token = shopper.accessToken;
  const base = fixtures.monotonicQty();
  const probes = [fixtures.probeId(ctx, 'fan-a'), fixtures.probeId(ctx, 'fan-b'), fixtures.probeId(ctx, 'fan-c')];
  const order = await ctx.http('POST', '/api/orders', {
    token,
    body: { books: probes.map((id, i) => ({ bookId: id, price: 9.99 + i, quantity: base + i })) },
  });
  a.eq(order.status, 200, 'multi-line checkout');
  const seen = await env.pollUntil(ctx, '/api/bestsellers',
    (r) => r.status === 200 && Array.isArray(r.json) && probes.every((id) => r.json.includes(id)), { token, timeoutMs: env.T_FUNC_MS });
  a.ok(seen.met, `all 3 probe ids must reach the Top-20 within T_func, last=${seen.last ? seen.last.raw.slice(0, 160) : 'n/a'}`);
  return `fan-out 3 completed in ${seen.elapsedMs} ms`;
});

test('L-Core', 'CORE-013 repeat-run safety: two concurrent carts of the same shopper merge by bookId', async (ctx) => {
  const f = await fx(ctx);
  const shopper = await ctx.register('rsi-merge');
  const token = shopper.accessToken;
  const id = f.cartIds[30];
  const r1 = await ctx.http('POST', '/api/cart', { token, body: { bookId: id, quantity: 1, price: 5 } });
  const r2 = await ctx.http('POST', '/api/cart', { token, body: { bookId: id, quantity: 4, price: 5 } });
  a.eq(r1.status, 200, 'first add');
  a.eq(r2.status, 200, 'second add (same composite key -> overwrite, not duplicate)');
  const cart = await ctx.http('GET', '/api/cart', { token });
  const rows = cart.json.filter((i) => i.bookId === id);
  a.eq(rows.length, 1, `composite key (customerId,bookId) must collapse to one row, got ${rows.length}`);
  a.eq(rows[0].quantity, 4, 'last write wins (PUT semantics of PutItem)');
});

function lineOf(f, id) {
  const book = f.byId.get(id);
  return { bookId: id, price: book ? book.price : 7.5, quantity: 1 };
}
