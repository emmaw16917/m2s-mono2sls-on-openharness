'use strict';
/**
 * A2 fixture builder (idempotent, shared by all tiers).
 *
 * Everything is discovered through the public API so the suite stays black-box and re-runnable
 * against a live environment: throw-away accounts get unique mailboxes per run, and catalog ids /
 * categories / search keywords are read out of the seeded data instead of being hardcoded.
 */

const a = require('./assert.cjs');
const auth = require('./auth.cjs');

const SEED = {
  books: null,
};

let memo = null;

async function ensureFixtures(ctx) {
  if (!memo) memo = build(ctx);
  return memo;
}

async function build(ctx) {
  // ---- H7 pre-flight: is the target enforcing JWT (AUTH_DEV_MODE=false)? -----------------------
  const anon = await ctx.http('GET', '/api/books');
  ctx.anonProbe = anon;
  ctx.authMode = anon.status === 401 ? 'jwt_required' : 'dev_mode_or_open';

  // ---- two isolated identities ---------------------------------------------------------------
  const alice = await auth.registerUser(ctx, { prefix: 'rsi-alice' });
  const bob = await auth.registerUser(ctx, { prefix: 'rsi-bob' });
  const aliceLogin = await auth.login(ctx, alice.email, alice.password);
  a.eq(aliceLogin.status, 200, 'fixture: login(alice)');
  alice.accessToken = aliceLogin.json.accessToken;
  alice.refreshToken = aliceLogin.json.refreshToken;

  // ---- catalog discovery ---------------------------------------------------------------------
  const booksRes = await ctx.http('GET', '/api/books', { token: alice.accessToken });
  a.eq(booksRes.status, 200, 'fixture: GET /api/books');
  a.ok(Array.isArray(booksRes.json), `fixture: catalog must be a JSON array, got ${typeof booksRes.json}`);
  a.ok(booksRes.json.length >= 10,
    `fixture: seeded catalog too small (${booksRes.json.length} rows) - import seed_data/books.json (256 rows) before running the oracle`);
  const catalog = booksRes.json;
  const byId = new Map(catalog.map((b) => [b.id, b]));
  const categories = [...new Set(catalog.map((b) => b.category))].sort();
  a.ok(categories.length >= 3, `fixture: expected several seeded categories, got ${JSON.stringify(categories)}`);

  // long-tail keyword pool: categories, author surnames, distinctive title words (all guaranteed hits)
  const words = new Set();
  for (const b of catalog.slice(0, 120)) {
    words.add(String(b.author || '').split(' ').pop().toLowerCase());
    for (const w of String(b.name || '').split(' ')) {
      const t = w.replace(/[^a-zA-Z-]/g, '').toLowerCase();
      if (t.length >= 5) words.add(t);
    }
  }
  categories.forEach((c) => words.add(c.toLowerCase()));
  const keywords = [...words].filter(Boolean).sort();

  // distinct id segments so cart/delete traffic never starves read traffic
  const ids = catalog.map((b) => b.id);
  const detailIds = ids.filter((_, i) => i % 7 === 0).slice(0, 16);
  const cartIds = ids.filter((_, i) => i % 3 === 0).slice(0, 40);
  const checkoutIds = ids.filter((_, i) => i % 3 === 1).slice(0, 40);

  return {
    alice,
    bob,
    catalog,
    byId,
    categories,
    keywords,
    detailIds,
    cartIds,
    checkoutIds,
    unknownBookId: `book-does-not-exist-${ctx.stamp}`,
    anon,
  };
}

/** Fresh, never-used-before probe book id (the async bestseller edge keys on bookId). */
function probeId(ctx, tag) {
  return `probe-${tag}-${ctx.stamp}`;
}

/**
 * Monotonic sales quantity: strictly larger than anything a previous run / the seeded ladder produced,
 * so a *completed* async ADD is guaranteed to surface inside the Top-20 that GET /api/bestsellers returns.
 */
function monotonicQty(offset = 0) {
  return 1_000_000_000_000 + Date.now() + offset;
}

module.exports = { ensureFixtures, probeId, monotonicQty, SEED };
