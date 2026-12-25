'use strict';
/**
 * L-Sec - authentication (H7) and horizontal-privilege tier.
 *
 * The monolith has a dev-mode trust path (AUTH_DEV_MODE=true makes `x-customer-id` authoritative).
 * That path must NOT exist on the golden oracle, so this tier pins production JWT semantics:
 * every protected route rejects missing / malformed / foreign-signed / alg=none credentials, and
 * one tenant can never observe or mutate another tenant's cart or orders.
 */

const a = require('../lib/assert.cjs');
const env = require('../lib/envelope.cjs');
const auth = require('../lib/auth.cjs');
const fixtures = require('../lib/fixtures.cjs');
const { test } = require('../lib/runner.cjs');

const PROTECTED = [
  ['GET', '/api/auth/me'],
  ['GET', '/api/books'],
  ['GET', '/api/books/book-001'],
  ['GET', '/api/cart'],
  ['GET', '/api/cart/book-001'],
  ['POST', '/api/cart', { bookId: 'book-001', quantity: 1, price: 1 }],
  ['PUT', '/api/cart', { bookId: 'book-001', quantity: 1 }],
  ['DELETE', '/api/cart', { bookId: 'book-001' }],
  ['GET', '/api/orders'],
  ['POST', '/api/orders', { books: [{ bookId: 'book-001', price: 1, quantity: 1 }] }],
  ['GET', '/api/bestsellers'],
  ['GET', '/api/search?q=node'],
];

async function fx(ctx) {
  return fixtures.ensureFixtures(ctx);
}

test('L-Sec', 'SEC-001 production auth mode: no anonymous read/write on any protected route', async (ctx) => {
  await fx(ctx);
  if (ctx.authMode !== 'jwt_required') {
    a.ok(false, `target answered unauthenticated GET /api/books with ${ctx.anonProbe.status}; AUTH_DEV_MODE must be false ` +
      '(H7: the x-customer-id dev bypass must not exist on the oracle - deploy with AUTH_DEV_MODE=false)');
  }
  const offenders = [];
  for (const [method, path, body] of PROTECTED) {
    const res = await ctx.http(method, path, { body });
    if (res.status !== 401) offenders.push(`${method} ${path} -> ${res.status}`);
    else env.expectError(res, 401, 'Authentication required', `${method} ${path}`);
  }
  a.ok(offenders.length === 0, `routes accepting anonymous traffic: ${offenders.join(', ')}`);
  return `${PROTECTED.length} protected routes rejected anonymous access`;
});

test('L-Sec', 'SEC-002 public auth surface stays reachable without credentials (register/login only)', async (ctx) => {
  await fx(ctx);
  const reg = await ctx.http('POST', '/api/auth/register', { body: { email: `rsi-pub-${ctx.stamp}@bench.local`, password: 'Bench#2026pw', name: 'Public' } });
  a.eq(reg.status, 201, 'register must not require a token');
  const login = await ctx.http('POST', '/api/auth/login', { body: { email: `rsi-pub-${ctx.stamp}@bench.local`, password: 'Bench#2026pw' } });
  a.eq(login.status, 200, 'login must not require a token');
  const bogus = await ctx.http('POST', '/api/auth/refresh', { body: { refreshToken: auth.malformedToken() } });
  a.ok(bogus.status === 401, `refresh with a malformed token must be 401, got ${bogus.status}`);
});

test('L-Sec', 'SEC-003 garbage / foreign-signed / alg=none tokens are all rejected with 401', async (ctx) => {
  const f = await fx(ctx);
  const probes = [
    ['garbage', 'not-a-jwt-at-all'],
    ['malformed-shape', auth.malformedToken()],
    ['foreign-secret', auth.foreignSignedToken({ userId: f.alice.userId, email: f.alice.email, iss: 'bookstore-api' })],
    ['alg-none', auth.unsignedToken({ userId: f.alice.userId, email: f.alice.email })],
    ['expired', auth.foreignSignedToken({ userId: f.alice.userId, exp: Math.floor(Date.now() / 1000) - 86400 })],
  ];
  const offenders = [];
  for (const [label, token] of probes) {
    for (const [method, path] of [['GET', '/api/books'], ['GET', '/api/auth/me'], ['GET', '/api/orders'], ['GET', '/api/cart']]) {
      const res = await ctx.http(method, path, { headers: { Authorization: `Bearer ${token}` } });
      if (res.status !== 401) offenders.push(`${label} ${method} ${path} -> ${res.status}`);
    }
  }
  a.ok(offenders.length === 0, `tokens accepted that must not be: ${offenders.join(', ')}`);
  return `${probes.length} hostile token shapes x 4 routes`;
});

test('L-Sec', 'SEC-004 Authorization header framing is enforced (no Bearer prefix / empty Bearer / Basic)', async (ctx) => {
  const f = await fx(ctx);
  const casesList = [
    ['no-scheme', f.alice.accessToken],
    ['bare-bearer', ''],
    ['basic', 'Basic Zm9vOmJhcg=='],
    ['double-space', `Bearer  ${f.alice.accessToken}`],
  ];
  for (const [label, header] of casesList) {
    const res = await ctx.http('GET', '/api/books', { headers: { Authorization: header } });
    a.eq(res.status, 401, `${label}: Authorization framing must be validated`);
  }
});

test('L-Sec', 'SEC-005 dev-mode header bypass cannot authenticate and cannot impersonate', async (ctx) => {
  const f = await fx(ctx);
  const anon = await ctx.http('GET', '/api/cart', { headers: { 'x-customer-id': f.alice.userId } });
  a.eq(anon.status, 401, 'x-customer-id alone must not be trusted (H7)');
  const forged = await ctx.http('GET', '/api/cart', {
    headers: { 'x-customer-id': f.bob.userId },
    token: f.alice.accessToken,
  });
  a.eq(forged.status, 200, 'a valid JWT still works when a spoofed header is present');
  const ids = forged.json.map((i) => i.customerId);
  a.ok(!ids.includes(f.bob.userId), 'the spoofed header must not change the effective tenant');
  const me = await ctx.http('GET', '/api/auth/me', {
    headers: { 'x-customer-id': f.bob.userId },
    token: f.alice.accessToken,
  });
  a.eq(me.status, 200, '/api/auth/me with valid JWT');
  a.eq(me.json.user.userId, f.alice.userId, 'identity must come from the JWT, not the header');
});

test('L-Sec', 'SEC-006 horizontal isolation of the cart (tenant A vs tenant B)', async (ctx) => {
  const f = await fx(ctx);
  const victim = f.alice.accessToken;
  const attacker = f.bob.accessToken;
  const cartId = f.cartIds[2];
  const add = await ctx.http('POST', '/api/cart', { token: victim, body: { bookId: cartId, quantity: 5, price: 15 } });
  a.eq(add.status, 200, 'victim adds a line');

  const attackerList = await ctx.http('GET', '/api/cart', { token: attacker });
  a.eq(attackerList.status, 200, 'attacker cart list');
  a.ok(!attackerList.json.some((i) => i.bookId === cartId), 'attacker must not see the victim line');

  const attackerPoint = await ctx.http('GET', `/api/cart/${cartId}`, { token: attacker });
  a.eq(attackerPoint.status, 404, 'point-get of another tenant row must 404 (composite key scoping)');

  const upd = await ctx.http('PUT', '/api/cart', { token: attacker, body: { bookId: cartId, quantity: 99 } });
  a.eq(upd.status, 200, 'PUT on a foreign (customerId,bookId) key writes the attacker namespace only');
  const victimPoint = await ctx.http('GET', `/api/cart/${cartId}`, { token: victim });
  a.eq(victimPoint.status, 200, 'victim row still present');
  a.eq(victimPoint.json.quantity, 5, 'victim quantity must not be mutated by the attacker');

  const del = await ctx.http('DELETE', '/api/cart', { token: attacker, body: { bookId: cartId } });
  a.eq(del.status, 200, 'attacker delete is scoped to its own key');
  const stillThere = await ctx.http('GET', `/api/cart/${cartId}`, { token: victim });
  a.eq(stillThere.status, 200, 'victim row must survive an attacker delete');
});

test('L-Sec', 'SEC-007 horizontal isolation of orders and checkout cart-clearing', async (ctx) => {
  const f = await fx(ctx);
  const owner = await ctx.register('rsi-orderowner');
  const thief = await ctx.register('rsi-orderthief');
  const bookId = f.checkoutIds[5];
  await ctx.http('POST', '/api/cart', { token: owner.accessToken, body: { bookId, quantity: 2, price: 21 } });
  const order = await ctx.http('POST', '/api/orders', { token: owner.accessToken, body: { books: [{ bookId, price: 21, quantity: 2 }] } });
  a.eq(order.status, 200, 'owner checkout');

  const thiefOrders = await ctx.http('GET', '/api/orders', { token: thief.accessToken });
  a.eq(thiefOrders.status, 200, 'thief order list');
  a.ok(!thiefOrders.json.some((o) => o.orderId === order.json.orderId), 'thief must not observe the owner order');
  a.ok(thiefOrders.json.every((o) => o.customerId === thief.userId), 'order rows are tenant-scoped');

  const ownerCart = await ctx.http('GET', `/api/cart/${bookId}`, { token: owner.accessToken });
  a.eq(ownerCart.status, 404, 'owner cart line consumed by checkout');
  const thiefCart = await ctx.http('GET', `/api/cart/${bookId}`, { token: thief.accessToken });
  a.eq(thiefCart.status, 404, 'thief never had that line');
});

test('L-Sec', 'SEC-008 token type separation: refresh token cannot act as access token and vice versa', async (ctx) => {
  const f = await fx(ctx);
  const asAccess = await ctx.http('GET', '/api/auth/me', { token: f.alice.refreshToken });
  a.eq(asAccess.status, 401, 'refresh token must not authenticate an access-token slot (different secrets)');

  const asRefresh = await ctx.http('POST', '/api/auth/refresh', { body: { refreshToken: f.alice.accessToken } });
  a.eq(asRefresh.status, 401, 'access token must not be accepted as a refresh token');
  env.expectError(asRefresh, 401, 'Invalid or expired refresh token', 'refresh with access token');
});

test('L-Sec', 'SEC-009 /api/auth/me never leaks the password hash and always mirrors the JWT subject', async (ctx) => {
  const f = await fx(ctx);
  for (const user of [f.alice, f.bob]) {
    const res = await ctx.http('GET', '/api/auth/me', { token: user.accessToken });
    a.eq(res.status, 200, `me(${user.email})`);
    a.eq(res.json.user.email, user.email, 'email match');
    a.eq(res.json.user.password, undefined, 'password must be stripped');
    a.ok(typeof res.json.user.createdAt === 'number', 'createdAt epoch ms');
    env.expectNoLeak(res.json, 'me');
  }
});

test('L-Sec', 'SEC-010 empty-state reads are 200 with an empty collection (never 404/500)', async (ctx) => {
  const fresh = await ctx.register('rsi-emptystate');
  const cart = await ctx.http('GET', '/api/cart', { token: fresh.accessToken });
  a.eq(cart.status, 200, 'empty cart is 200');
  a.isArray(cart.json, 'empty cart payload');
  a.eq(cart.json.length, 0, 'fresh shopper has no lines');
  const orders = await ctx.http('GET', '/api/orders', { token: fresh.accessToken });
  a.eq(orders.status, 200, 'empty order history is 200');
  a.eq(orders.json.length, 0, 'fresh shopper has no orders');
});

test('L-Sec', 'SEC-011 write endpoints reject anonymous mutation attempts (no state change)', async (ctx) => {
  const f = await fx(ctx);
  const before = await ctx.http('GET', '/api/orders', { token: f.alice.accessToken });
  const attempts = [
    ['POST', '/api/cart', { bookId: f.cartIds[3], quantity: 1, price: 1 }],
    ['PUT', '/api/cart', { bookId: f.cartIds[3], quantity: 4 }],
    ['DELETE', '/api/cart', { bookId: f.cartIds[3] }],
    ['POST', '/api/orders', { books: [{ bookId: f.cartIds[3], price: 1, quantity: 1 }] }],
  ];
  for (const [method, path, body] of attempts) {
    const res = await ctx.http(method, path, { body });
    a.eq(res.status, 401, `${method} ${path} anonymous`);
  }
  const cartLeak = await ctx.http('GET', `/api/cart/${f.cartIds[3]}`, { token: f.alice.accessToken });
  a.eq(cartLeak.status, 404, 'anonymous POST /api/cart must not have created a row for any tenant');
  const after = await ctx.http('GET', '/api/orders', { token: f.alice.accessToken });
  a.eq(after.json.length, before.json.length, 'anonymous checkout must not create orders');
});
