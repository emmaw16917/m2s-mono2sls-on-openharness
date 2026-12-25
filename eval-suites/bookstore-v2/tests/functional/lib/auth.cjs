'use strict';
/**
 * A2 functional suite - thin authentication adapter.
 *
 * Everything the suite needs from "who am I" is derived through the monolith's own public API
 * (register / login / refresh), so the exact same file works against
 *   - the monolith oracle (M-asg, A4)
 *   - every migrated variant (C3 / D / E)
 * without touching shared secrets or fixtures. Hostile tokens are minted locally with node:crypto
 * (valid HS256 shape, wrong secret / alg=none) so signature rejection is tested without any
 * in-process shortcut.
 */

const crypto = require('crypto');

const PASSWORD = 'Bench#2026pw';

function b64url(buf) {
  return Buffer.from(buf).toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function runStamp() {
  return `${Date.now().toString(36)}${Math.floor(Math.random() * 1296).toString(36)}`;
}

/** Unique mailbox per run: the suite is re-runnable against a live environment (no 409 collisions). */
function newEmail(prefix, stamp) {
  return `${prefix}-${stamp}-${Math.floor(Math.random() * 1e6).toString(36)}@bench.local`;
}

/** HS256 token signed with a WRONG secret: correct shape, invalid signature -> must be rejected. */
function foreignSignedToken(payload) {
  const header = b64url(JSON.stringify({ alg: 'HS256', typ: 'JWT' }));
  const body = b64url(JSON.stringify(Object.assign({ iat: Math.floor(Date.now() / 1000) }, payload)));
  const sig = b64url(crypto.createHmac('sha256', 'rsi-attacker-secret').update(`${header}.${body}`).digest());
  return `${header}.${body}.${sig}`;
}

/** alg=none token (classic JWT downgrade attempt) -> must never authenticate. */
function unsignedToken(payload) {
  const header = b64url(JSON.stringify({ alg: 'none', typ: 'JWT' }));
  const body = b64url(JSON.stringify(Object.assign({ iat: Math.floor(Date.now() / 1000) }, payload)));
  return `${header}.${body}.`;
}

/** Well-formed base64url garbage (3 segments, non-JSON payload) -> 401, never a 500. */
function malformedToken() {
  return `${b64url('aaaaaaaaaaaa')}.${b64url('bbbbbbbbbbbb')}.${b64url('cccccccccccc')}`;
}

/**
 * Register a throw-away account and return its credential bundle.
 * Retries once on a 500-class transient (throttled GSI on a 5/5 provisioned baseline).
 */
async function registerUser(ctx, opts = {}) {
  const email = opts.email || newEmail(opts.prefix || 'rsi-e2e', ctx.stamp);
  const password = opts.password || PASSWORD;
  let res = await ctx.http('POST', '/api/auth/register', { body: { email, password, name: opts.name || 'Bench E2E' } });
  if (res.status >= 500 && !opts.noRetry) {
    res = await ctx.http('POST', '/api/auth/register', { body: { email, password, name: opts.name || 'Bench E2E' } });
  }
  if (res.status !== 201) {
    throw new Error(`register(${email}) expected 201, got ${res.status} ${res.raw.slice(0, 200)}`);
  }
  const user = res.json.user || {};
  return {
    email,
    password,
    userId: user.userId,
    name: user.name,
    accessToken: res.json.accessToken,
    refreshToken: res.json.refreshToken,
    registerRes: res,
  };
}

async function login(ctx, email, password) {
  return ctx.http('POST', '/api/auth/login', { body: { email, password } });
}

module.exports = { PASSWORD, registerUser, login, foreignSignedToken, unsignedToken, malformedToken, runStamp, newEmail };
