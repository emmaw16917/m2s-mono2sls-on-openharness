'use strict';
/**
 * A2 functional suite - thin response-envelope adapter (single place where the wire contract lives).
 *
 * The Bookstore monolith answers with bare JSON (arrays / objects, errors as {error}) and never with
 * a {code,data} wrapper. Every contract assertion about that shape is funnelled through this file, so
 * if a migrated variant needs an envelope translation (or C1 emits an API-Gateway-shaped body) only
 * this adapter changes - never a test case.
 */

const a = require('./assert.cjs');

/** C4 / functional gate: async effects are observed only through pre-existing public read APIs. */
const T_FUNC_MS = Number(process.env.T_FUNC_S || 60) * 1000;
const POLL_INTERVAL_MS = Number(process.env.POLL_INTERVAL_MS || 250);

const LEAK_KEYS = ['password', 'stack', 'errorMessage', 'trace', 'sql', 'secret'];

function expectJson(res, label) {
  a.ok(res.json !== null, `${label}: body is not valid JSON (${res.status}) ${res.raw.slice(0, 160)}`);
  a.ok(/application\/json/i.test(res.contentType), `${label}: content-type is ${res.contentType || 'missing'}, want application/json`);
}

function expectError(res, status, needle, label) {
  a.eq(res.status, status, `${label}: HTTP status`);
  expectJson(res, label);
  a.ok(typeof res.json.error === 'string' && res.json.error.length > 0,
    `${label}: error envelope must carry a non-empty "error" string, got ${res.raw.slice(0, 200)}`);
  if (needle) a.includesText(res.json.error, needle, `${label}: error message`);
  for (const key of LEAK_KEYS) {
    a.ok(!(key in res.json), `${label}: response must not leak "${key}"`);
  }
}

function expectNoLeak(json, label) {
  const blob = JSON.stringify(json || {});
  for (const key of LEAK_KEYS) {
    a.ok(!new RegExp(`"${key}"\\s*:`).test(blob), `${label}: response must not expose "${key}"`);
  }
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

/**
 * C4-compliant async observation: poll an existing public read API until the predicate holds.
 * Never invents a new endpoint, never reads the datastore directly, capped by T_FUNC_MS.
 * @returns {Promise<{met:boolean, elapsedMs:number, attempts:number, last:object}>}
 */
async function pollUntil(ctx, path, predicate, opts = {}) {
  const budget = opts.timeoutMs || T_FUNC_MS;
  const interval = opts.intervalMs || POLL_INTERVAL_MS;
  const t0 = Date.now();
  let attempts = 0;
  let last = null;
  while (Date.now() - t0 <= budget) {
    attempts += 1;
    last = await ctx.http(opts.method || 'GET', typeof path === 'function' ? path(attempts) : path, {
      token: opts.token,
      headers: opts.headers,
      body: opts.body,
      timeoutMs: opts.perCallTimeoutMs || 20000,
    });
    if (predicate(last, attempts)) {
      return { met: true, elapsedMs: Date.now() - t0, attempts, last };
    }
    await sleep(interval);
  }
  return { met: false, elapsedMs: Date.now() - t0, attempts, last };
}

module.exports = { T_FUNC_MS, POLL_INTERVAL_MS, expectJson, expectError, expectNoLeak, pollUntil, sleep };
