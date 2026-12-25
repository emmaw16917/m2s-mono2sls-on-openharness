'use strict';

const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const { writeFile } = require('node:fs/promises');
const { Agent, request } = require('node:https');
const { resolve, relative, isAbsolute } = require('node:path');
const { performance } = require('node:perf_hooks');
const { setTimeout: sleep } = require('node:timers/promises');
const { parseArgs } = require('node:util');

const operations = [
  ['catalog', 23], ['category', 8], ['detail', 17], ['search', 10], ['bestsellers', 7],
  ['cart-list', 7], ['cart-detail', 3], ['cart-add', 5], ['cart-update', 3], ['cart-delete', 2],
  ['orders', 6], ['checkout', 6], ['me', 1], ['login', 1], ['refresh', 1]
];
const mix = operations.flatMap(([name, weight]) => Array(weight).fill(name));
const defaultPhases = 'idle:30@0,low:60@10,medium:60@100,high:60@500,burst:15@1000,postburst:30@10';

function parsePhases(input) {
  const used = new Set();
  const phases = input.split(',').map(part => {
    const match = /^([a-z][\w-]*):(\d+(?:\.\d+)?)@(\d+(?:\.\d+)?)$/i.exec(part);
    if (!match || used.has(match[1])) throw new Error('Expected unique phases such as idle:30@0,high:60@500.');
    const [, name, duration, rate] = match;
    used.add(name);
    return { name, seconds: Number(duration), rate: Number(rate) };
  });
  const total = phases.reduce((sum, phase) => sum + phase.seconds, 0);
  if (phases.some(phase => !phase.seconds || phase.rate > 100000) || total > 14400) {
    throw new Error('Require positive phase lengths, at most 100000 arrivals/s and at most four hours total.');
  }
  return phases;
}

function randomFrom(seed) {
  let value = seed | 0 || 1;
  return bound => {
    value ^= value << 13;
    value ^= value >>> 17;
    value ^= value << 5;
    return (value >>> 0) % bound;
  };
}

function percentiles(values) {
  if (!values.length) return { p50: null, p95: null, p99: null, max: null };
  const sorted = values.sort((a, b) => a - b);
  const quantile = q => Number(sorted[Math.ceil(sorted.length * q) - 1].toFixed(2));
  return { p50: quantile(0.5), p95: quantile(0.95), p99: quantile(0.99), max: quantile(1) };
}

function summaries(records, seconds, phaseEnd) {
  const dispatched = records.filter(record => record.dispatch !== null);
  const clean = dispatched.filter(record => record.ok);
  const counts = Object.create(null);
  for (const record of records) counts[record.status] = (counts[record.status] || 0) + 1;
  return {
    offered: records.length, dispatched: dispatched.length, completed: dispatched.filter(record => record.done !== null).length,
    successful: clean.length, errors: records.length - clean.length,
    achievedSuccessfulPerSecond: Number((clean.length / seconds).toFixed(2)),
    completedWithinPhase: clean.filter(record => record.done < phaseEnd).length,
    statusCounts: counts, scheduleLagMs: percentiles(dispatched.map(record => record.dispatch - record.scheduled)),
    arrivalToSuccessMs: percentiles(clean.map(record => record.done - record.scheduled)),
    httpSuccessMs: percentiles(clean.map(record => record.done - record.dispatch))
  };
}

async function runOpenLoop(phases, send, { maxInflight, seed }) {
  const random = randomFrom(seed);
  const active = new Set();
  const timeline = [];
  const successes = [];
  const startedAt = new Date().toISOString();
  let phaseStart = performance.now();
  for (const phase of phases) {
    const end = phaseStart + phase.seconds * 1000;
    const records = [];
    const arrivals = Math.floor(phase.rate * phase.seconds);
    for (let number = 0; number < arrivals; number++) {
      const scheduled = phaseStart + number * (1000 / phase.rate);
      const wait = scheduled - performance.now();
      if (wait > 0.5) await sleep(wait);
      const operation = mix[random(mix.length)];
      const choice = random(0x7fffffff);
      const record = { operation, scheduled, dispatch: null, done: null, status: 'client_inflight_limit', ok: false };
      records.push(record);
      if (active.size >= maxInflight) continue;
      record.dispatch = performance.now();
      const handle = Promise.resolve().then(() => send(operation, choice)).then(result => {
        record.status = String(result.status);
        record.ok = result.status === 200 && result.valid;
        if (result.status === 200 && !record.ok) record.status = 'invalid_200_body';
        if (record.ok && result.orderId) successes.push({ phase: phase.name, orderId: result.orderId, submittedAt: result.submittedAt });
      }, error => {
        record.status = 'client_' + (error.code || error.name);
      }).finally(() => {
        record.done = performance.now();
        active.delete(handle);
      });
      active.add(handle);
    }
    timeline.push({ phase, records, end });
    if (end > performance.now()) await sleep(end - performance.now());
    phaseStart = end;
  }
  const arrivalWindowEndedAt = new Date().toISOString();
  await Promise.all(active);
  return {
    startedAt, arrivalWindowEndedAt, drainedAt: new Date().toISOString(), seed, maxInflight,
    phases: timeline.map(({ phase, records, end }) => ({
      ...phase, ...summaries(records, phase.seconds, end),
      perOperation: Object.fromEntries(operations.map(([operation]) => [
        operation, summaries(records.filter(record => record.operation === operation), phase.seconds, end)
      ]))
    })),
    checkoutOrderIds: successes
  };
}

function client(url, maxInflight) {
  const agent = new Agent({ keepAlive: true, maxSockets: maxInflight, maxFreeSockets: Math.min(maxInflight, 128) });
  return {
    close: () => agent.destroy(),
    send: (method, path, token, payload) => new Promise((resolveResponse, reject) => {
      const headers = {};
      const body = payload === undefined ? undefined : JSON.stringify(payload);
      if (token) headers.authorization = 'Bearer ' + token;
      if (body) {
        headers['content-type'] = 'application/json';
        headers['content-length'] = Buffer.byteLength(body);
      }
      const req = request(new URL(path, url), { method, headers, agent, signal: AbortSignal.timeout(30000) }, response => {
        const chunks = [];
        response.on('data', chunk => chunks.push(chunk));
        response.on('error', reject);
        response.on('end', () => {
          let data;
          try { data = JSON.parse(Buffer.concat(chunks)); } catch {}
          resolveResponse({ status: response.statusCode, data });
        });
      });
      req.on('error', reject);
      req.end(body);
    })
  };
}

async function prepare(client, count) {
  const run = randomUUID();
  let next = 0;
  const users = [];
  await Promise.all(Array.from({ length: Math.min(6, count) }, async () => {
    while (next < count) {
      const index = next++;
      const email = 'load-' + run + '-' + index + '@example.invalid';
      const password = randomUUID();
      const registration = await client.send('POST', '/api/auth/register', undefined, { email, password });
      if (registration.status !== 201 || !registration.data?.accessToken) throw new Error('Fixture registration failed with ' + registration.status);
      const { accessToken, refreshToken, user } = registration.data;
      const cart = await client.send('POST', '/api/cart', accessToken, { bookId: 'book-005', quantity: 1, price: 109 });
      if (cart.status !== 200) throw new Error('Fixture cart creation failed with ' + cart.status);
      users[index] = { email, password, accessToken, refreshToken, userId: user.userId };
    }
  }));
  return users;
}

function workload(client, users) {
  const catalogIds = ['book-001', 'book-002', 'book-003', 'book-004'];
  const prices = [99, 69, 139, 89];
  const searches = ['code', 'programming', 'Bryant', 'not-on-shelf'];
  return async (operation, choice) => {
    const user = users[choice % users.length];
    const index = Math.floor(choice / users.length) % catalogIds.length;
    const bookId = catalogIds[index];
    const price = prices[index];
    const mappings = {
      catalog: ['GET', '/api/books', undefined, Array.isArray],
      category: ['GET', '/api/books?category=programming', undefined, Array.isArray],
      detail: ['GET', '/api/books/' + bookId, undefined, data => data?.id === bookId],
      search: ['GET', '/api/search?q=' + searches[index], undefined, data => data?.total === data?.hits?.length && Array.isArray(data?.hits)],
      bestsellers: ['GET', '/api/bestsellers', undefined, data => Array.isArray(data) && data.length <= 20],
      'cart-list': ['GET', '/api/cart', undefined, data => Array.isArray(data) && data.every(item => item.customerId === user.userId)],
      'cart-detail': ['GET', '/api/cart/book-005', undefined, data => data?.bookId === 'book-005' && data.customerId === user.userId],
      'cart-add': ['POST', '/api/cart', { bookId, quantity: 1, price }, data => data?.message === 'Item added to cart successfully'],
      'cart-update': ['PUT', '/api/cart', { bookId, quantity: 2 }, data => data?.message === 'Cart updated successfully'],
      'cart-delete': ['DELETE', '/api/cart', { bookId }, data => data?.message === 'Item removed from cart successfully'],
      orders: ['GET', '/api/orders', undefined, data => Array.isArray(data) && data.every(order => order.customerId === user.userId)],
      checkout: ['POST', '/api/orders', { books: [{ bookId, quantity: 1, price }] }, data =>
        typeof data?.orderId === 'string' && data.message === 'Order created successfully'],
      me: ['GET', '/api/auth/me', undefined, data => data?.user?.userId === user.userId],
      login: ['POST', '/api/auth/login', { email: user.email, password: user.password },
        data => typeof data?.accessToken === 'string' && data?.user?.userId === user.userId],
      refresh: ['POST', '/api/auth/refresh', { refreshToken: user.refreshToken }, data => typeof data?.accessToken === 'string']
    };
    const [method, path, payload, valid] = mappings[operation];
    const submittedAt = operation === 'checkout' ? Date.now() : undefined;
    const result = await client.send(method, path, user.accessToken, payload);
    return { status: result.status, valid: valid(result.data), submittedAt, orderId: operation === 'checkout' ? result.data?.orderId : undefined };
  };
}

async function selfTest() {
  assert.equal(mix.length, 100);
  assert.throws(() => parsePhases('a:1@0,a:2@10'));
  const result = await runOpenLoop(parsePhases('idle:0.02@0,steady:0.1@100,burst:0.04@1000'),
    async () => { await sleep(8); return { status: 200, valid: true }; }, { maxInflight: 2, seed: 99 });
  assert.deepEqual(result.phases.map(phase => phase.offered), [0, 10, 40]);
  assert.ok(result.phases[1].successful > 0 && result.phases[2].statusCounts.client_inflight_limit > 0);
  assert.equal(result.phases[2].offered, result.phases[2].successful + result.phases[2].errors);
  assert.equal(result.phases[2].dispatched, result.phases[2].completed);
  console.log('PASS: offline open-loop scheduling, overload accounting and drain.');
}

async function main() {
  const { values } = parseArgs({ options: {
    url: { type: 'string' }, phases: { type: 'string', default: defaultPhases }, users: { type: 'string', default: '128' },
    seed: { type: 'string', default: '20261225' }, 'max-inflight': { type: 'string', default: '2048' },
    output: { type: 'string', default: 'benchmark.json' }, 'allow-network': { type: 'boolean' }, 'self-test': { type: 'boolean' }
  } });
  if (values['self-test']) return selfTest();
  if (!values['allow-network'] || !values.url) throw new Error('Supply --allow-network and --url after AWS access is approved.');
  const url = new URL(values.url);
  if (url.protocol !== 'https:' || url.pathname !== '/' || url.search || url.hash) throw new Error('Expected the deployed HTTPS API origin.');
  const phases = parsePhases(values.phases);
  const users = Number(values.users);
  const maxInflight = Number(values['max-inflight']);
  const seed = Number(values.seed);
  if (![users, maxInflight, seed].every(Number.isSafeInteger) || users < 1 || maxInflight < 1) throw new Error('Invalid fixture, inflight or seed value.');
  const root = resolve(__dirname, '..');
  const output = resolve(root, values.output);
  const fromRoot = relative(root, output);
  if (!fromRoot || fromRoot.startsWith('..') || isAbsolute(fromRoot)) throw new Error('Output must stay within workspace.');
  const api = client(url, maxInflight);
  try {
    const fixtures = await prepare(api, users);
    const result = await runOpenLoop(phases, workload(api, fixtures), { maxInflight, seed });
    await writeFile(output, JSON.stringify({ baseUrl: url.origin, users, ...result }, null, 2) + '\n', { flag: 'wx' });
    console.log(JSON.stringify(result.phases.map(({ perOperation, ...phase }) => phase), null, 2));
    if (result.phases.some(phase => phase.errors)) process.exitCode = 2;
  } finally {
    api.close();
  }
}

if (require.main === module) main().then(() => process.exit(process.exitCode || 0), error => {
  console.error(error);
  process.exit(1);
});

module.exports = { runOpenLoop, parsePhases, percentiles, workload };
