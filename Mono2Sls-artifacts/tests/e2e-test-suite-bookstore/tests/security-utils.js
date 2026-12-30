const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

function b64url(input) {
  const buf = Buffer.isBuffer(input) ? input : Buffer.from(String(input), 'utf8');
  return buf.toString('base64').replace(/=/g, '').replace(/\+/g, '-').replace(/\//g, '_');
}

function makeAlgNoneToken(payload = { sub: 'forged-user', email: 'forged@example.com' }) {
  const header = b64url(JSON.stringify({ alg: 'none', typ: 'JWT' }));
  const body = b64url(JSON.stringify(payload));
  return `${header}.${body}.`;
}

function makeForeignSignedToken(payload = { sub: 'forged-user', email: 'forged@example.com' }) {
  const secret = crypto.randomBytes(32).toString('hex');
  const header = b64url(JSON.stringify({ alg: 'HS256', typ: 'JWT' }));
  const now = Math.floor(Date.now() / 1000);
  const fullPayload = { iat: now, exp: now + 3600, ...payload };
  const body = b64url(JSON.stringify(fullPayload));
  const sig = b64url(crypto.createHmac('sha256', secret).update(`${header}.${body}`).digest());
  return `${header}.${body}.${sig}`;
}

function makeExpiredToken(payload = { sub: 'expired-user', email: 'expired@example.com' }) {
  const secret = crypto.randomBytes(32).toString('hex');
  const header = b64url(JSON.stringify({ alg: 'HS256', typ: 'JWT' }));
  const now = Math.floor(Date.now() / 1000);
  const fullPayload = { iat: now - 7200, exp: now - 3600, ...payload };
  const body = b64url(JSON.stringify(fullPayload));
  const sig = b64url(crypto.createHmac('sha256', secret).update(`${header}.${body}`).digest());
  return `${header}.${body}.${sig}`;
}

function getHostileAuthHeaders() {
  return [
    { label: 'malformed-jwt', Authorization: 'Bearer invalid.token.here' },
    { label: 'empty-bearer', Authorization: 'Bearer ' },
    { label: 'basic-scheme', Authorization: 'Basic dXNlcjpwYXNz' },
    { label: 'alg-none', Authorization: `Bearer ${makeAlgNoneToken()}` },
    { label: 'foreign-hs256', Authorization: `Bearer ${makeForeignSignedToken()}` },
    { label: 'expired-hs256', Authorization: `Bearer ${makeExpiredToken()}` },
  ];
}

function assertNoSensitiveLeak(res) {
  const raw = typeof res.data === 'string' ? res.data : JSON.stringify(res.data || '');
  const leakPatterns = [
    /\bat\s+Object\./i,
    /\bat\s+Function\./i,
    /Traceback\s+\(most recent call last\)/i,
    /"password_hash"\s*:/i,
    /"passwordHash"\s*:/i,
    /"password"\s*:\s*"/i,
    /"jwtSecret"\s*:/i,
    /"SECRET_KEY"\s*:/i,
  ];
  for (const pattern of leakPatterns) {
    expect(raw).not.toMatch(pattern);
  }
}

function getCoverageLogPath() {
  const target = process.env.TARGET || 'unknown';
  return path.resolve(__dirname, '../results', `.coverage_${target}.jsonl`);
}

function recordEndpointHit(method, endpointPath) {
  try {
    const file = getCoverageLogPath();
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const cleanPath = String(endpointPath || '').split('?')[0];
    fs.appendFileSync(file, `${JSON.stringify({ method: String(method || '').toUpperCase(), path: cleanPath })}\n`);
  } catch (_) {
    // Coverage recording must never fail functional tests.
  }
}

module.exports = {
  makeAlgNoneToken,
  makeForeignSignedToken,
  makeExpiredToken,
  getHostileAuthHeaders,
  assertNoSensitiveLeak,
  getCoverageLogPath,
  recordEndpointHit,
};
