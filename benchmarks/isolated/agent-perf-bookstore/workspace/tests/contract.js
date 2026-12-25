'use strict';

const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const { performance } = require('node:perf_hooks');
const { setTimeout: sleep } = require('node:timers/promises');
const catalog = require('../app/catalog.json');

const tokenHeader = access => ({ authorization: 'Bearer ' + access });
const noToken = 'Authentication required. Please provide a valid Bearer token.';
const badToken = 'Invalid or expired token';
const sortBooks = books => [...books].sort((a, b) => a.id.localeCompare(b.id));

async function runContract(call, { drain = async () => {}, pause = sleep } = {}) {
  let checks = 0;
  const prefix = randomUUID();
  const aliceEmail = prefix + '@example.invalid';
  const bobEmail = 'b-' + aliceEmail;
  const pw = 'contract-password';
  const bookId = 'book-001';
  const marker = 'contract-' + prefix;
  const expect = async (method, path, status, options, payload) => {
    const result = await call(method, path, options);
    assert.equal(result.status, status, method + ' ' + path + ' ' + result.text);
    if (payload !== undefined) assert.deepEqual(result.body, payload, method + ' ' + path);
    checks++;
    return result;
  };
  const err = message => ({ error: message });

  const preflight = await expect('OPTIONS', '/missing', 204, { headers: {
    'access-control-request-method': 'POST', 'access-control-request-headers': 'authorization,content-type'
  } });
  assert.equal(preflight.headers['access-control-allow-origin'], '*');
  assert.equal(preflight.headers['access-control-allow-credentials'], 'true');
  assert.equal(preflight.headers['access-control-allow-headers'], 'authorization,content-type');
  assert.match((await expect('GET', '/missing?x=y', 404)).text, /Cannot GET \/missing<\/pre>/);
  assert.match((await expect('GET', '/api/auth/no-such-route', 404)).text, /Cannot GET/);
  await expect('GET', '/api/books/unknown/page', 401, undefined, err(noToken));
  const protectedPaths = ['/api/books', '/api/cart', '/api/orders', '/api/bestsellers', '/api/search', '/api/auth/me'];
  for (const path of protectedPaths) {
    await expect('GET', path, 401, undefined, err(noToken));
    await expect('GET', path, 401, { headers: tokenHeader('garbage') }, err(badToken));
  }
  await expect('GET', '/api/books', 401, { headers: { 'x-customer-id': 'forged' } }, err(noToken));
  await expect('GET', '/api/books', 401, { headers: { authorization: 'bearer xyz' } }, err(noToken));
  await expect('POST', '/api/cart', 400, { raw: '{"bookId":', headers: { 'content-type': 'application/json' } });
  await expect('POST', '/api/auth/register', 400, { body: {} }, err('Email and password are required'));
  await expect('POST', '/api/auth/register', 400, { body: { email: 'bad', password: pw } }, err('Invalid email format'));
  await expect('POST', '/api/auth/register', 400, { body: { email: aliceEmail, password: '12345' } },
    err('Password must be at least 6 characters long'));
  await expect('POST', '/api/auth/login', 400, { body: {} }, err('Email and password are required'));
  await expect('POST', '/api/auth/login', 401, { body: { email: aliceEmail, password: pw } }, err('Invalid email or password'));
  const alice = (await expect('POST', '/api/auth/register', 201, { body: { email: aliceEmail, password: pw } })).body;
  assert.equal(alice.message, 'User registered successfully');
  assert.match(alice.user.userId, /^[0-9a-f-]{36}$/);
  assert.deepEqual(alice.user, { userId: alice.user.userId, email: aliceEmail, name: prefix });
  assert.equal(Object.keys(alice).sort().join(','), 'accessToken,message,refreshToken,user');
  const a = { headers: tokenHeader(alice.accessToken) };
  const bob = (await expect('POST', '/api/auth/register', 201, {
    raw: new URLSearchParams({ email: bobEmail, password: pw, name: 'Second user' }).toString(),
    headers: { 'content-type': 'application/x-www-form-urlencoded' }
  })).body;
  const b = { headers: tokenHeader(bob.accessToken) };
  assert.equal(bob.user.name, 'Second user');
  const duplicate = await Promise.all([
    call('POST', '/api/auth/register', { body: { email: 'race-' + aliceEmail, password: pw } }),
    call('POST', '/api/auth/register', { body: { email: 'race-' + aliceEmail, password: pw } })
  ]);
  assert.deepEqual(duplicate.map(response => response.status).sort(), [201, 409]);
  checks += 2;
  await expect('POST', '/api/auth/register', 409, { body: { email: aliceEmail, password: pw } },
    err('User with this email already exists'));
  await expect('POST', '/api/auth/login', 401, { body: { email: aliceEmail, password: 'wrong' } }, err('Invalid email or password'));
  const login = (await expect('POST', '/api/auth/login', 200, { body: { email: aliceEmail, password: pw } })).body;
  assert.deepEqual(login.user, alice.user);
  assert.equal(login.message, 'Login successful');
  await expect('POST', '/api/auth/refresh', 400, { body: {} }, err('Refresh token is required'));
  await expect('POST', '/api/auth/refresh', 401, { body: { refreshToken: alice.accessToken } }, err('Invalid or expired refresh token'));
  const fresh = (await expect('POST', '/api/auth/refresh', 200, { body: { refreshToken: login.refreshToken } })).body;
  assert.deepEqual(Object.keys(fresh), ['accessToken']);
  await expect('GET', '/api/auth/me', 401, { headers: tokenHeader(alice.refreshToken) }, err(badToken));
  const { user: profile } = (await expect('GET', '/api/auth/me?userId=' + bob.user.userId, 200, {
    headers: { ...tokenHeader(fresh.accessToken), 'x-customer-id': bob.user.userId }
  })).body;
  const { createdAt, updatedAt, ...profilePublic } = profile;
  assert.deepEqual(profilePublic, alice.user);
  assert.equal(typeof createdAt, 'number');
  assert.equal(typeof updatedAt, 'number');

  const list = await expect('GET', '/api/books', 200, a);
  assert.deepEqual(sortBooks(list.body), sortBooks(catalog));
  assert.deepEqual(sortBooks((await expect('GET', '/API/Books/?category=programming', 200, a)).body),
    sortBooks(catalog.filter(book => book.category === 'programming')));
  await expect('GET', '/api/books?category=unknown', 200, a, []);
  await expect('GET', '/api/books/' + bookId, 200, a, catalog.find(book => book.id === bookId));
  await expect('GET', '/api/books/missing', 404, a, err('Book not found'));
  assert.equal((await expect('HEAD', '/api/books', 200, a)).text, '');
  if (list.headers.etag) await expect('GET', '/api/books', 304, { headers: { ...a.headers, 'if-none-match': list.headers.etag } });
  await expect('GET', '/api/search', 400, a, err('Missing required query parameter: q'));
  await expect('GET', '/api/search?q=a&q=b', 500, a, err('query.toLowerCase is not a function'));
  for (const keyword of ['jAvAsCrIpT', 'bRyAnT', 'computer-science', 'nonexistent']) {
    const hits = catalog.filter(book => [book.name, book.author, book.category]
      .some(field => field.toLowerCase().includes(keyword.toLowerCase())));
    const result = (await expect('GET', '/api/search?q=' + keyword, 200, a)).body;
    assert.equal(result.total, hits.length);
    assert.deepEqual(sortBooks(result.hits.map(hit => hit._source)), sortBooks(hits));
  }

  await expect('GET', '/api/cart', 200, a, []);
  await expect('GET', '/api/cart/' + bookId, 404, a, err('Item not found in cart'));
  await expect('POST', '/api/cart', 400, { ...a, body: { bookId, quantity: 0, price: 9 } },
    err('Missing required fields: bookId, quantity, price'));
  await expect('PUT', '/api/cart', 400, { ...a, body: { bookId } }, err('Missing required fields: bookId, quantity'));
  await expect('DELETE', '/api/cart', 400, { ...a, body: {} }, err('Missing required field: bookId'));
  await expect('PUT', '/api/cart', 200, { ...a, body: { bookId, quantity: 4 } }, { message: 'Cart updated successfully' });
  await expect('GET', '/api/cart/' + bookId, 200, a, { customerId: alice.user.userId, bookId, quantity: 4 });
  await expect('POST', '/api/cart', 200, { ...a, body: { bookId, quantity: 1, price: 99, customerId: bob.user.userId } },
    { message: 'Item added to cart successfully' });
  await expect('GET', '/api/cart', 200, a, [{ customerId: alice.user.userId, bookId, quantity: 1, price: 99 }]);
  await expect('GET', '/api/cart', 200, b, []);
  await expect('GET', '/api/cart/' + bookId, 404, b, err('Item not found in cart'));
  await expect('POST', '/api/cart', 200, { ...b, body: { bookId, quantity: 3, price: 99 } });
  await expect('DELETE', '/api/cart', 200, { ...a, body: { bookId } }, { message: 'Item removed from cart successfully' });
  await expect('DELETE', '/api/cart', 200, { ...a, body: { bookId } }, { message: 'Item removed from cart successfully' });
  await expect('GET', '/api/cart/' + bookId, 200, b, { customerId: bob.user.userId, bookId, quantity: 3, price: 99 });
  await expect('POST', '/api/cart', 200, { ...a, body: { bookId, quantity: 2, price: 99 } });
  await expect('GET', '/api/orders', 200, a, []);
  await expect('POST', '/api/orders', 400, { ...a, body: { books: [] } }, err('Missing or invalid books array'));
  await expect('POST', '/api/orders', 400, { ...a, body: { books: {} } }, err('Missing or invalid books array'));
  const ranksBefore = (await expect('GET', '/api/bestsellers', 200, a)).body;
  assert.ok(Array.isArray(ranksBefore) && !ranksBefore.includes(marker));
  const books = [{ bookId, quantity: 2, price: 99 }, { bookId: marker, quantity: Date.now(), price: 1 }];
  const submitted = performance.now();
  const checkout = (await expect('POST', '/api/orders', 200, { ...a, body: { books, customerId: bob.user.userId } })).body;
  assert.equal(checkout.message, 'Order created successfully');
  assert.match(checkout.orderId, /^[0-9a-f-]{36}$/);
  await expect('GET', '/api/cart', 200, a, []);
  await expect('GET', '/api/cart/' + bookId, 200, b, { customerId: bob.user.userId, bookId, quantity: 3, price: 99 });
  await expect('GET', '/api/orders', 200, b, []);
  const [order, ...other] = (await expect('GET', '/api/orders', 200, a)).body;
  const { orderDate, ...fields } = order;
  assert.equal(typeof orderDate, 'number');
  assert.deepEqual(fields, { customerId: alice.user.userId, orderId: checkout.orderId, books });
  assert.deepEqual(other, []);
  await drain(checkout.orderId);
  let delay;
  for (let attempt = 0; attempt < 60; attempt++) {
    const result = await expect('GET', '/api/bestsellers', 200, a);
    assert.equal(new Set(result.body).size, result.body.length);
    assert.ok(result.body.length <= 20);
    if (result.body.includes(marker)) {
      delay = performance.now() - submitted;
      break;
    }
    await pause(1000);
  }
  assert.ok(delay !== undefined, 'Checkout was not visible in the leaderboard within 60 polls');
  return { checks, checkoutOrderId: checkout.orderId, rankingVisibilityMs: Math.round(delay) };
}

function parseBody(text) {
  try { return JSON.parse(text); } catch { return undefined; }
}

module.exports = { runContract, parseBody, tokenHeader };
