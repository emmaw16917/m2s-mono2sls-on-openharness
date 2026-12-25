'use strict';
/** Minimal assertion helpers (no external test framework). Throws AssertionError with a readable diff. */

class AssertionError extends Error {
  constructor(message) {
    super(message);
    this.name = 'AssertionError';
  }
}

function ok(cond, msg) {
  if (!cond) throw new AssertionError(msg || `expected truthy, got ${JSON.stringify(cond)}`);
}

function eq(actual, expected, msg) {
  if (actual !== expected) {
    throw new AssertionError(`${msg || 'expected equality'}: got ${show(actual)}, want ${show(expected)}`);
  }
}

function deepEq(actual, expected, msg) {
  const a = JSON.stringify(actual);
  const b = JSON.stringify(expected);
  if (a !== b) throw new AssertionError(`${msg || 'expected deep equality'}: got ${cut(a)}, want ${cut(b)}`);
}

function isArray(value, msg) {
  if (!Array.isArray(value)) {
    throw new AssertionError(`${msg || 'expected an array'}: got ${show(value)}`);
  }
}

function oneOf(actual, allowed, msg) {
  if (!allowed.includes(actual)) {
    throw new AssertionError(`${msg || 'unexpected value'}: got ${show(actual)}, want one of ${JSON.stringify(allowed)}`);
  }
}

function includesText(haystack, needle, msg) {
  if (typeof haystack !== 'string' || !haystack.includes(needle)) {
    throw new AssertionError(`${msg || 'expected substring'}: ${show(haystack)} !~ ${show(needle)}`);
  }
}

function inRange(value, lo, hi, msg) {
  if (typeof value !== 'number' || Number.isNaN(value) || value < lo || value > hi) {
    throw new AssertionError(`${msg || 'out of range'}: ${show(value)} not in [${lo}, ${hi}]`);
  }
}

function show(v) {
  if (typeof v === 'string') return v.length > 120 ? `${v.slice(0, 120)}…` : JSON.stringify(v);
  return cut(JSON.stringify(v === undefined ? 'undefined' : v));
}

function cut(s) {
  return s && s.length > 300 ? `${s.slice(0, 300)}…` : s;
}

module.exports = { AssertionError, ok, eq, deepEq, isArray, oneOf, includesText, inRange };
