'use strict';
/**
 * A2 functional suite - micro test runner (zero dependencies, deterministic order).
 *
 * Deliberately not jest/mocha/cypress: the frozen golden oracle must be executable on the bare
 * baseline host with `node tests/functional/run.cjs --base-url ...` and nothing else installed.
 * Tiers: L-Core (business flow) / L-Sec (authN + horizontal isolation, H7) / L-Strict (source-level
 * contract: error codes, falsy-guard semantics, envelope shape) + C4 async polling assertions.
 */

const fs = require('fs');
const path = require('path');
const { AssertionError } = require('./assert.cjs');

class SkipError extends Error {
  constructor(reason) {
    super(reason);
    this.name = 'SkipError';
    this.isSkip = true;
  }
}

const cases = [];
const TIERS = ['L-Core', 'L-Sec', 'L-Strict'];

function test(tier, name, fn) {
  if (!TIERS.includes(tier)) throw new Error(`unknown tier ${tier}`);
  cases.push({ tier, name, fn, order: cases.length });
}

function skip(reason) {
  throw new SkipError(reason);
}

/** Collapse a concrete request path onto the monolith_profile route template. */
function routeKey(method, urlPath) {
  let p = String(urlPath || '').split('?')[0].replace(/\/+$/, '') || '/';
  p = p.replace(/\/book-[^/]+$/, '/{id}');
  p = p.replace(/\/(uuid|probe|seed)-[^/]+$/, '/{id}');
  const segs = p.split('/');
  if (p.startsWith('/api/cart/') && segs.length === 4) p = '/api/cart/{bookId}';
  if (p.startsWith('/api/books/') && segs.length === 4) p = '/api/books/{id}';
  return `${String(method).toUpperCase()} ${p}`;
}

async function runAll(ctx, { only } = {}) {
  const results = [];
  const wanted = only && only !== 'all' ? TIERS.filter((t) => t.toLowerCase() === String(only).toLowerCase()) : TIERS;
  const started = Date.now();
  for (const c of cases) {
    if (!wanted.includes(c.tier)) {
      continue;
    }
    ctx.caseName = `${c.tier}/${c.name}`;
    ctx.trace = [];
    const t0 = Date.now();
    let status = 'pass';
    let error = '';
    let note = '';
    try {
      const out = await c.fn(ctx);
      if (typeof out === 'string') note = out;
    } catch (err) {
      if (err && err.isSkip) {
        status = 'skip';
        note = err.message;
      } else {
        status = 'fail';
        error = `${err && err.name === 'AssertionError' ? 'contract' : 'error'}: ${(err && err.message) || String(err)}`;
        if (err && err.name !== 'AssertionError' && err.stack) {
          error += `\n${String(err.stack).split('\n').slice(1, 3).join('\n')}`;
        }
      }
    }
    results.push({
      id: `A2-${String(c.order + 1).padStart(3, '0')}`,
      tier: c.tier,
      name: c.name,
      status,
      duration_ms: Date.now() - t0,
      note,
      error,
      requests: ctx.trace.map((t) => ({ route: routeKey(t.method, t.path), status: t.status })),
    });
    const mark = status === 'pass' ? 'PASS' : status === 'skip' ? 'SKIP' : 'FAIL';
    process.stdout.write(`  [${mark}] ${c.tier} ${c.name}${error ? `\n         ${error.split('\n')[0]}` : ''}\n`);
  }
  return {
    base_url: ctx.base,
    started_at: new Date(started).toISOString(),
    duration_ms: Date.now() - started,
    cases: results,
    summary: summarise(results),
    endpoint_coverage: coverage(ctx, results),
  };
}

function summarise(results) {
  const out = { total: results.length, pass: 0, fail: 0, skip: 0, by_tier: {} };
  for (const r of results) {
    out[r.status] += 1;
    const bt = (out.by_tier[r.tier] = out.by_tier[r.tier] || { total: 0, pass: 0, fail: 0, skip: 0 });
    bt.total += 1;
    bt[r.status] += 1;
  }
  out.pass_rate = out.total ? Number((out.pass / out.total).toFixed(4)) : 0;
  out.golden_oracle_ready = out.fail === 0 && out.total > 0;
  return out;
}

/** 100% endpoint coverage proof against the A1 profile (route -> exercised, with observed statuses). */
function coverage(ctx, results) {
  const seen = new Map();
  for (const r of results) {
    for (const q of r.requests) {
      const e = seen.get(q.route) || { route: q.route, hits: 0, statuses: {} };
      e.hits += 1;
      e.statuses[q.status] = (e.statuses[q.status] || 0) + 1;
      seen.set(q.route, e);
    }
  }
  const expected = ctx.profileRoutes || [];
  const exercised = [];
  const missing = [];
  for (const route of expected) {
    if (seen.has(route)) exercised.push(route);
    else missing.push(route);
  }
  return {
    expected_routes: expected.length,
    exercised_routes: exercised.length,
    coverage_pct: expected.length ? Number(((exercised.length / expected.length) * 100).toFixed(1)) : null,
    missing_routes: missing,
    observed: [...seen.values()].sort((x, y) => x.route.localeCompare(y.route)),
  };
}

function loadRoutesFromProfile(wsDir) {
  const p = path.join(wsDir, 'storage', 'monolith_profile.json');
  const prof = JSON.parse(fs.readFileSync(p, 'utf-8'));
  return prof.endpoints.map((e) => `${e.method} ${e.path}`);
}

module.exports = { test, skip, runAll, summarise, routeKey, loadRoutesFromProfile, SkipError, cases, TIERS };
