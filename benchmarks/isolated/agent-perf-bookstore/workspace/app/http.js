'use strict';

const { createHash } = require('node:crypto');
const { gunzipSync, inflateSync } = require('node:zlib');
const { TextDecoder } = require('node:util');

const LIMIT = 100 * 1024;
const cors = { 'access-control-allow-origin': '*', 'access-control-allow-credentials': 'true' };
const escapeHtml = input => input.replace(/[&<>"']/g, char => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
}[char]));

function httpError(status, message) {
  return Object.assign(new Error(message), { status });
}

function fields(raw, arrayLimit) {
  const root = Object.create(null);
  for (const [key, value] of new URLSearchParams(raw)) {
    const first = /^[^[]*/.exec(key)[0];
    const path = [first, ...[...key.matchAll(/\[([^\]]*)\]/g)].map(match => match[1])];
    if (!first || path.some(part => ['__proto__', 'constructor', 'prototype'].includes(part))) continue;
    let target = root;
    for (let index = 0; index < path.length; index++) {
      const label = path[index] === '' && Array.isArray(target) ? target.length : path[index];
      const next = path[index + 1];
      if (next === undefined) {
        const old = target[label];
        target[label] = old === undefined ? value : [].concat(old, value);
      } else {
        const useArray = next === '' || (/^(0|[1-9]\d*)$/.test(next) && Number(next) <= arrayLimit);
        if (!target[label] || typeof target[label] !== 'object') target[label] = useArray ? [] : Object.create(null);
        target = target[label];
      }
    }
  }
  function compact(element) {
    if (Array.isArray(element)) return element.filter(value => value !== undefined).map(compact);
    if (element && typeof element === 'object') {
      for (const key of Object.keys(element)) element[key] = compact(element[key]);
    }
    return element;
  }
  return compact(root);
}

function requestBody(event, headers) {
  const type = (headers['content-type'] || '').split(';')[0].trim().toLowerCase();
  if (!event.body || !['application/json', 'application/x-www-form-urlencoded'].includes(type)) return {};
  const charset = /(?:^|;)\s*charset\s*=\s*"?([^";\s]+)/i.exec(headers['content-type'])?.[1].toLowerCase() || 'utf-8';
  const json = type === 'application/json';
  if (json ? !charset.startsWith('utf-') : charset !== 'utf-8') {
    throw httpError(415, 'unsupported charset "' + charset.toUpperCase() + '"');
  }
  let bytes = Buffer.from(event.body, event.isBase64Encoded ? 'base64' : 'utf8');
  const encoding = (headers['content-encoding'] || 'identity').toLowerCase();
  if (encoding !== 'identity') {
    const inflate = { gzip: gunzipSync, deflate: inflateSync }[encoding];
    if (!inflate) throw httpError(415, 'unsupported content encoding "' + encoding + '"');
    try {
      bytes = inflate(bytes, { maxOutputLength: LIMIT + 1 });
    } catch (error) {
      if (error.code === 'ERR_BUFFER_TOO_LARGE') throw httpError(413, 'request entity too large');
      throw httpError(400, error.message);
    }
  }
  if (bytes.length > LIMIT) throw httpError(413, 'request entity too large');
  let source;
  try {
    source = new TextDecoder(charset).decode(bytes);
  } catch {
    throw httpError(415, 'unsupported charset "' + charset.toUpperCase() + '"');
  }
  if (!source) return {};
  if (!json) {
    const count = source.split('&').length;
    if (count > 1000) throw httpError(413, 'too many parameters');
    return fields(source, Math.max(100, count));
  }
  try {
    if (!/^[ \t\r\n]*[\[{]/.test(source) && source.trim()) {
      const position = source.search(/[^ \t\r\n]/);
      const invalid = source.slice(0, position) + '#'.repeat(source.length - position);
      try {
        JSON.parse(invalid);
      } catch (error) {
        throw new SyntaxError(error.message.replace(/#+/g, () => source.slice(position)));
      }
    }
    return JSON.parse(source);
  } catch (error) {
    throw httpError(400, error.message);
  }
}

function request(event) {
  const headers = Object.fromEntries(Object.entries(event.headers || {})
    .map(([key, value]) => [key.toLowerCase(), value]));
  return {
    headers,
    method: event.requestContext.http.method,
    path: event.rawPath,
    query: fields(event.rawQueryString || '', 20),
    body: () => requestBody(event, headers)
  };
}

function jsonResponse(req, statusCode, result) {
  const payload = JSON.stringify(result);
  const length = Buffer.byteLength(payload);
  const etag = 'W/"' + length.toString(16) + '-' +
    createHash('sha1').update(payload).digest('base64').slice(0, 27) + '"';
  const headers = { ...cors, 'content-type': 'application/json; charset=utf-8', etag };
  const noneMatch = (req.headers['if-none-match'] || '').split(/\s*,\s*/);
  if (statusCode === 200 && ['GET', 'HEAD'].includes(req.method) &&
      !/(?:^|,)\s*no-cache\s*(?:,|$)/i.test(req.headers['cache-control'] || '') &&
      (noneMatch.includes('*') || noneMatch.some(tag => tag.replace(/^W\//, '') === etag.slice(2)))) {
    delete headers['content-type'];
    return { statusCode: 304, headers, body: '' };
  }
  headers['content-length'] = String(length);
  return { statusCode, headers, body: req.method === 'HEAD' ? '' : payload };
}

function notFound(req) {
  const path = encodeURI(req.path).replace(/%25([a-f\d]{2})/gi, '%$1');
  const body = '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n' +
    '<title>Error</title>\n</head>\n<body>\n<pre>Cannot ' + escapeHtml(req.method) + ' ' +
    escapeHtml(path) + '</pre>\n</body>\n</html>\n';
  return {
    statusCode: 404,
    headers: {
      ...cors, 'content-type': 'text/html; charset=utf-8', 'content-length': String(Buffer.byteLength(body)),
      'content-security-policy': "default-src 'none'", 'x-content-type-options': 'nosniff'
    },
    body: req.method === 'HEAD' ? '' : body
  };
}

function preflight(req) {
  const headers = {
    ...cors, 'access-control-allow-methods': 'GET,HEAD,PUT,PATCH,POST,DELETE',
    vary: 'Access-Control-Request-Headers', 'content-length': '0'
  };
  const allowed = req.headers['access-control-request-headers'];
  if (allowed) headers['access-control-allow-headers'] = allowed;
  return { statusCode: 204, headers, body: '' };
}

function decodeParameter(value) {
  try {
    return decodeURIComponent(value);
  } catch {
    throw httpError(400, "Failed to decode param '" + value + "'");
  }
}

module.exports = { request, jsonResponse, notFound, preflight, decodeParameter };
