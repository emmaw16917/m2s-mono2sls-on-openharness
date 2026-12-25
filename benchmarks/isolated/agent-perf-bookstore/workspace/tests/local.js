'use strict';

const assert = require('node:assert/strict');
const { createHmac } = require('node:crypto');
const { existsSync } = require('node:fs');
const { join } = require('node:path');
const { createApi } = require('../app/api');
const { jwt, bcrypt } = require('../app/auth');
const { createStore, CART_CHUNK, RECOVERY_GRACE_MS } = require('../app/store');
const { commandFor, fromItem } = require('../app/dynamo');
const { processStream } = require('../app/index');
const { memory, names } = require('./memory');
const { runContract, parseBody, tokenHeader } = require('./contract');

const accessSecret = 'local-test-access-key';
const refreshSecret = 'local-test-refresh-key';
const passwords = {
  async hash(password) { return 'mock:' + password; },
  async verify(password, hash) { return 'mock:' + password === hash; }
};

function harness(options = {}) {
  const db = memory();
  let time = Date.now();
  const now = () => time;
  const tick = (amount = 2000) => { time += amount; };
  const store = createStore(db, names, { now, wait: async () => {} });
  const tokens = jwt({ accessSecret, refreshSecret, now });
  const app = createApi({ store, tokens, passwords: options.passwords || passwords, now, devMode: options.devMode });
  async function call(method, path, details = {}) {
    const [rawPath, rawQueryString] = path.split('?');
    const headers = { ...details.headers };
    if (details.body !== undefined) headers['content-type'] = 'application/json';
    const response = await app({
      rawPath, rawQueryString, requestContext: { http: { method } }, headers,
      body: details.raw ?? JSON.stringify(details.body)
    });
    return { status: response.statusCode, headers: response.headers, text: response.body, body: parseBody(response.body) };
  }
  return { db, store, call, tokens, tick };
}

async function testTransactions() {
  const { db, store, tick } = harness();
  const customer = 'owner';
  const books = Array.from({ length: CART_CHUNK * 4 + 1 }, (_, index) => ({ bookId: 'id-' + index, quantity: 1, price: 9 }));
  for (const { bookId } of books) await store.putCart(customer, bookId, { quantity: 1, price: 9 });

  db.faults.transactions.push('BeforeCommit');
  await assert.rejects(store.checkout(customer, [books[0]]), /pre-commit/);
  assert.equal(db.rows('jobs').length, 0);
  assert.equal(db.rows('orders').length, 0);
  assert.ok(await store.getCart(customer, books[0].bookId));

  let breakCart = true;
  db.beforeTransaction(actions => {
    if (breakCart && actions[0].match?.phase === 'cart' && actions[0].match.offset === CART_CHUNK) {
      breakCart = false;
      throw new Error('Interrupted large checkout');
    }
  });
  await assert.rejects(store.checkout(customer, books), /Interrupted large checkout/);
  const [{ orderId }] = db.rows('jobs');
  assert.equal(db.rows('jobs')[0].offset, CART_CHUNK);
  assert.deepEqual(await store.listOrders(customer), []);
  assert.equal((await store.listCart(customer)).length, books.length - CART_CHUNK);
  await store.putCart(customer, books[0].bookId, { quantity: 7, price: 9 });
  tick(RECOVERY_GRACE_MS + 1);
  await store.recover();
  assert.equal(db.rows('jobs')[0].phase, 'done');
  assert.ok(db.rows('jobs')[0].expiresAt);
  assert(!Object.hasOwn(db.rows('jobs')[0], 'dueAt'));
  assert.equal((await store.listOrders(customer))[0].orderId, orderId);
  assert.deepEqual(await store.listCart(customer), [{ customerId: customer, bookId: books[0].bookId, quantity: 7, price: 9 }]);
  assert.equal(db.rows('counters').length, books.length);
  assert.equal(db.rows('counters').reduce((sum, row) => sum + row.salesCount, 0), books.length);
  await Promise.all([store.processJob(orderId), store.processJob(orderId)]);
  assert.equal(db.rows('counters').reduce((sum, row) => sum + row.salesCount, 0), books.length);

  db.beforeTransaction(undefined);
  db.faults.transactions.push('Conflict');
  const valid = books[0];
  const second = await store.checkout(customer, [valid, valid, { bookId: 'invalid-quantity', quantity: '1' }]);
  db.faults.transactions.push('AfterCommit');
  await assert.rejects(store.processJob(second), /lost commit response/);
  await Promise.all([store.processJob(second), store.processJob(second), store.recover()]);
  assert.equal(db.rows('counters').reduce((sum, row) => sum + row.salesCount, 0), books.length + 2);
  assert(!db.rows('counters').some(row => row.bookId === 'invalid-quantity'));

  const third = await store.checkout(customer, [{ ...books[1], quantity: 4 }]);
  db.faults.transactions.push('Conflict');
  const fourth = await store.checkout(customer, [{ ...books[2], quantity: 3 }]);
  const ids = [third, third, fourth];
  const records = ids.map((id, index) => ({ dynamodb: { Keys: { orderId: { S: id } }, SequenceNumber: String(index) } }));
  db.faults.transactions.push('BeforeCommit');
  const firstBatch = await processStream({ Records: records }, store, () => 200000, { error() {} });
  assert.equal(firstBatch.batchItemFailures.length, 1);
  const secondBatch = await processStream({ Records: records }, store, () => 200000);
  assert.deepEqual(secondBatch.batchItemFailures, []);
  assert.equal(db.rows('counters').reduce((sum, row) => sum + row.salesCount, 0), books.length + 9);

  db.setScanPageSize(7);
  const ranks = await store.bestsellers();
  assert.deepEqual(ranks.slice(0, 3), [books[1].bookId, books[2].bookId, books[0].bookId]);
  assert.equal(ranks.length, 20);
  const scans = db.scans.length;
  await Promise.all([store.bestsellers(), store.bestsellers()]);
  assert.equal(db.scans.length, scans);
  tick();
  await Promise.all([store.bestsellers(), store.bestsellers()]);
  assert.equal(db.scans.length, scans * 2);
}

async function testAuthAndErrors() {
  const { call, tokens, db, tick } = harness();
  const ghost = tokens.access({ userId: 'nonexistent', email: 'missing@example.invalid' });
  const headers = tokenHeader(ghost);
  assert.equal((await call('GET', '/api/auth/me', { headers })).status, 404);
  const refresh = tokens.refresh({ userId: 'nonexistent' });
  assert.equal((await call('POST', '/api/auth/refresh', { body: { refreshToken: refresh } })).status, 401);
  db.faults.scan = true;
  const log = console.error;
  console.error = () => {};
  try {
    assert.deepEqual((await call('GET', '/api/bestsellers', { headers })).body, []);
  } finally {
    console.error = log;
  }
  assert.equal((await call('GET', '/api/books/%FF', { headers })).status, 400);
  assert.equal((await call('POST', '/api/auth/login', { raw: ' '.repeat(102401), headers: {
    'content-type': 'application/json'
  } })).status, 413);
  assert.equal((await call('POST', '/api/auth/login', { raw: '{}', headers: {
    'content-type': 'application/json; charset=iso-8859-1'
  } })).status, 415);

  function signed(algorithm, jwtAlgorithm, fields) {
    const header = Buffer.from(JSON.stringify({ alg: jwtAlgorithm })).toString('base64url');
    const payload = Buffer.from(JSON.stringify(fields)).toString('base64url');
    const parts = header + '.' + payload;
    return parts + '.' + createHmac(algorithm, accessSecret).update(parts).digest('base64url');
  }
  assert.equal(tokens.verifyAccess(signed('sha512', 'HS512', { iss: 'bookstore-api', userId: 'legacy' })).userId, 'legacy');
  assert.equal(tokens.verifyAccess(signed('sha384', 'HS384', { iss: 'foreign', userId: 'legacy' })), null);
  assert.equal(tokens.verifyAccess(signed('sha256', 'HS256', { iss: 'bookstore-api', nbf: 4000000000 })), null);
  assert.equal(tokens.verifyAccess(ghost.slice(0, -1) + '!'), null);
  tick(3600000);
  assert.equal((await call('GET', '/api/books', { headers })).status, 401);
  assert.ok(tokens.verifyRefresh(refresh));

  const dev = harness({ devMode: true });
  assert.deepEqual((await dev.call('GET', '/api/cart')).body, []);
  assert.equal((await dev.call('GET', '/api/auth/me')).body.error, 'Authentication required');
  const custom = { 'x-customer-id': 'dev', authorization: 'Bearer invalid' };
  assert.equal((await dev.call('POST', '/api/cart', { headers: custom, body: { bookId: 'any', price: 7, quantity: 3 } })).status, 200);
  assert.equal((await dev.call('GET', '/api/cart', { headers: custom })).body[0].customerId, 'dev');
  assert.equal((await dev.call('GET', '/api/cart', { headers: tokenHeader('invalid') })).status, 401);
}

async function main() {
  const realBcrypt = existsSync(join(__dirname, '../app/node_modules/bcryptjs/package.json'));
  const { call, store, tick } = harness({ passwords: realBcrypt ? bcrypt : passwords });
  const errorLog = console.error;
  console.error = () => {};
  let result;
  try {
    result = await runContract(call, { drain: store.processJob, pause: async () => tick() });
  } finally {
    console.error = errorLog;
  }
  console.log(JSON.stringify({ contractHttpChecks: result.checks, transport: 'in-process Lambda payload v2', password: realBcrypt ? 'bcryptjs' : 'test double' }));
  await testTransactions();
  await testAuthAndErrors();
  assert.deepEqual(fromItem({ name: { S: 'book' }, order: { L: [{ M: { qty: { N: '4' }, value: { NULL: true } } }] } }),
    { name: 'book', order: [{ qty: 4, value: null }] });
  const update = commandFor({ type: 'Update', table: 'jobs', key: { orderId: '1' },
    match: { phase: 'rank', offset: 0 }, set: { phase: 'done' }, remove: ['dueAt'] });
  assert.equal(update.ConditionExpression, '#n0 = :v0 AND #n1 = :v1');
  assert.equal(update.UpdateExpression, 'SET #n2 = :v2 REMOVE #n3');
  console.log('PASS: ownership, token timing, atomic checkout, replay, partial stream failure, recovery and ranking cache.');
}

main().then(() => process.exit(0), error => {
  console.error(error);
  process.exit(1);
});
