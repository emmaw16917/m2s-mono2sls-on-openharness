'use strict';
/**
 * A2 functional suite - thin transport adapter (zero external dependencies).
 *
 * Only `BASE_URL` (or --base-url) is needed to point the exact same suite at
 *   * the monolith oracle `M-asg` (A4 / frozen golden oracle)
 *   * any migrated variant under C3 / D / E (same contract, no rewrites)
 *
 * Node >= 18 global fetch is used; no axios / undici / jest / mocha.
 */

const DEFAULT_TIMEOUT_MS = 20000;

function resolveBase(explicit) {
  const raw = explicit || process.env.BASE_URL || process.env.RSI_BASE_URL || '';
  if (!raw) {
    throw new Error('BASE_URL is required (env BASE_URL or --base-url), e.g. http://alb-xxx:3000');
  }
  return raw.replace(/\/+$/, '');
}

/**
 * Perform one HTTP call and normalise the response into an envelope object.
 * @returns {Promise<{status:number, ms:number, raw:string, json:*, isArray:boolean,
 *                    contentType:string, errorText:string, headers:object}>}
 */
async function request(base, method, path, opts = {}) {
  const headers = Object.assign({ Accept: 'application/json' }, opts.headers || {});
  if (opts.token) headers.Authorization = `Bearer ${opts.token}`;
  let body;
  if (opts.body !== undefined && opts.body !== null) {
    body = typeof opts.body === 'string' ? opts.body : JSON.stringify(opts.body);
    if (!hasHeader(headers, 'content-type')) headers['Content-Type'] = 'application/json';
  }
  const url = base + (path.startsWith('/') ? path : `/${path}`);
  const started = process.hrtime.bigint();
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), opts.timeoutMs || DEFAULT_TIMEOUT_MS);
  try {
    const resp = await fetch(url, { method, headers, body, signal: ac.signal, redirect: 'manual' });
    const raw = await resp.text();
    const ms = Number(process.hrtime.bigint() - started) / 1e6;
    let json = null;
    try {
      json = JSON.parse(raw);
    } catch {
      json = null;
    }
    return {
      method,
      path,
      status: resp.status,
      ms,
      raw,
      json,
      isArray: Array.isArray(json),
      contentType: String(resp.headers.get('content-type') || ''),
      headers: Object.fromEntries(resp.headers.entries()),
      errorText: (json && typeof json.error === 'string' && json.error) || '',
    };
  } finally {
    clearTimeout(timer);
  }
}

function hasHeader(headers, name) {
  return Object.keys(headers).some((k) => k.toLowerCase() === name);
}

module.exports = { request, resolveBase, DEFAULT_TIMEOUT_MS };
