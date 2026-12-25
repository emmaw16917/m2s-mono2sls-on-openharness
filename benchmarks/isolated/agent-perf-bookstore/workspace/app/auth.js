'use strict';

const { createHmac, timingSafeEqual } = require('node:crypto');

const algorithms = { HS256: 'sha256', HS384: 'sha384', HS512: 'sha512' };
const issuer = 'bookstore-api';
const units = {
  ms: 1, millisecond: 1, msec: 1, s: 1000, second: 1000, sec: 1000,
  m: 60000, minute: 60000, min: 60000, h: 3600000, hour: 3600000, hr: 3600000,
  d: 86400000, day: 86400000, w: 604800000, week: 604800000, y: 31557600000, year: 31557600000, yr: 31557600000
};

function expiration(value) {
  const match = /^(-?(?:\d+)?\.?\d+) *(\w+)?$/i.exec(value);
  if (!match) throw new Error('Invalid JWT lifetime');
  const unit = (match[2] || 'ms').toLowerCase();
  const multiplier = units[unit] || units[unit.replace(/s$/, '')];
  if (!multiplier) throw new Error('Invalid JWT lifetime');
  return Math.floor(Number(match[1]) * multiplier / 1000);
}

function jwt({ accessSecret, refreshSecret, accessExpiry = '1h', refreshExpiry = '7d', now = Date.now }) {
  if (!accessSecret || !refreshSecret) throw new Error('JWT signing keys are required');
  const encode = object => Buffer.from(JSON.stringify(object)).toString('base64url');
  const header = encode({ alg: 'HS256', typ: 'JWT' });
  const seconds = () => Math.floor(now() / 1000);
  const accessLifetime = expiration(accessExpiry);
  const refreshLifetime = expiration(refreshExpiry);

  function sign(secret, lifetime, payload) {
    const iat = seconds();
    const content = header + '.' + encode({ ...payload, iat, exp: iat + lifetime, iss: issuer });
    return content + '.' + createHmac('sha256', secret).update(content).digest('base64url');
  }

  function verify(secret, token) {
    if (typeof token !== 'string' || !/^[\w-]+\.[\w-]+\.[\w-]+$/.test(token)) return null;
    try {
      const [head, body, signature] = token.split('.');
      const { alg } = JSON.parse(Buffer.from(head, 'base64url').toString('utf8'));
      if (!Object.hasOwn(algorithms, alg)) return null;
      const expected = createHmac(algorithms[alg], secret).update(head + '.' + body).digest();
      const supplied = Buffer.from(signature, 'base64url');
      if (supplied.toString('base64url') !== signature ||
          supplied.length !== expected.length || !timingSafeEqual(expected, supplied)) return null;
      const payload = JSON.parse(Buffer.from(body, 'base64url').toString('utf8'));
      if (!payload || payload.iss !== issuer) return null;
      const time = seconds();
      if (payload.exp !== undefined && (typeof payload.exp !== 'number' || time >= payload.exp)) return null;
      if (payload.nbf !== undefined && (typeof payload.nbf !== 'number' || time < payload.nbf)) return null;
      return payload;
    } catch {
      return null;
    }
  }

  return {
    access: payload => sign(accessSecret, accessLifetime, payload),
    refresh: payload => sign(refreshSecret, refreshLifetime, payload),
    verifyAccess: token => verify(accessSecret, token),
    verifyRefresh: token => verify(refreshSecret, token)
  };
}

function fromEnvironment(env) {
  const derived = format => env.SIGNING_ROOT && createHmac('sha256', env.SIGNING_ROOT)
    .update('bookstore-api/' + format).digest();
  return jwt({
    accessSecret: env.JWT_SECRET || derived('access'),
    refreshSecret: env.JWT_REFRESH_SECRET || derived('refresh'),
    accessExpiry: env.JWT_ACCESS_TOKEN_EXPIRY || undefined,
    refreshExpiry: env.JWT_REFRESH_TOKEN_EXPIRY || undefined
  });
}

function authenticate(headers, tokens, devMode) {
  const customerId = headers['x-customer-id'];
  if (devMode && customerId) return { customerId };
  const [scheme, token, extra] = (headers.authorization || '').split(' ');
  if (scheme !== 'Bearer' || !token || extra !== undefined) {
    if (devMode) return { customerId: 'default-customer-id' };
    return { error: 'Authentication required. Please provide a valid Bearer token.' };
  }
  const payload = tokens.verifyAccess(token);
  return payload ? { customerId: payload.userId } : { error: 'Invalid or expired token' };
}

const bcrypt = {
  hash(password) { return require('bcryptjs').hash(password, 10); },
  verify(password, hash) { return require('bcryptjs').compare(password, hash); }
};

module.exports = { jwt, fromEnvironment, authenticate, bcrypt };
