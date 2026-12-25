#!/usr/bin/env node
'use strict';
/**
 * A2 self-generated E2E contract suite - single entry point (Track B, --no-official-tests).
 *
 * Usage:
 *   node tests/functional/run.cjs --base-url http://<M-asg-alb>:3000 [--tier all|L-Core|L-Sec|L-Strict]
 *                                [--out WS/storage/functional_report.json] [--fail-fast]
 * Environment: BASE_URL (fallback for --base-url), T_FUNC_S (async gate, default 60), POLL_INTERVAL_MS.
 *
 * Zero dependencies: node:builtin fetch only. Exit code 0 == 100% PASS (the frozen golden oracle gate),
 * 2 == at least one contract failure, 3 == harness/environment error (e.g. BASE_URL unreachable).
 */

const fs = require('fs');
const path = require('path');
const httpLib = require('./lib/http.cjs');
const authLib = require('./lib/auth.cjs');
const runner = require('./lib/runner.cjs');
const authAdapter = require('./lib/auth.cjs');

const WS = path.resolve(__dirname, '..', '..');

function arg(name, fallback = '') {
  const i = process.argv.indexOf(`--${name}`);
  if (i >= 0 && process.argv[i + 1] !== undefined) return process.argv[i + 1];
  const eq = process.argv.find((v) => v.startsWith(`--${name}=`));
  if (eq) return eq.split('=').slice(1).join('=');
  return fallback;
}

function buildContext(base) {
  const ctx = {
    base,
    stamp: authLib.runStamp(),
    ws: WS,
    trace: [],
    report: {},
    profileRoutes: [],
    register: (prefix) => authAdapter.registerUser(ctx, { prefix }),
    http: async (method, p, opts = {}) => {
      const res = await httpLib.request(base, method, p, opts);
      ctx.trace.push({ method: String(method).toUpperCase(), path: p, status: res.status, ms: Math.round(res.ms) });
      return res;
    },
  };
  try {
    ctx.profileRoutes = runner.loadRoutesFromProfile(WS);
  } catch (err) {
    process.stderr.write(`warn: could not load monolith_profile.json for coverage proof: ${err.message}\n`);
  }
  return ctx;
}

async function main() {
  const base = httpLib.resolveBase(arg('base-url'));
  const only = arg('tier', 'all');
  const out = arg('out', path.join(WS, 'storage', 'functional_report.json'));
  const failFast = process.argv.includes('--fail-fast');

  require('./suites/l-core.cjs');
  require('./suites/l-sec.cjs');
  require('./suites/l-strict.cjs');

  const ctx = buildContext(base);
  process.stdout.write(`A2 functional contract suite\n  target: ${base}\n  tier:   ${only}\n  cases:  ${runner.cases.length}\n\n`);

  const report = { executed_at: new Date().toISOString(), args: { base, only, failFast } };
  let result;
  if (failFast) {
    result = await runFailFast(ctx, only, report);
  } else {
    result = await runner.runAll(ctx, { only });
  }
  result.t_func_s = Number(process.env.T_FUNC_S || 60);
  result.async_effects = ctx.report.async_effects || [];

  fs.mkdirSync(path.dirname(out), { recursive: true });
  fs.writeFileSync(out, `${JSON.stringify(result, null, 1)}\n`, 'utf-8');

  const s = result.summary;
  process.stdout.write(`\nsummary: ${s.pass}/${s.total} pass, ${s.fail} fail, ${s.skip} skip ` +
    `(pass_rate=${(s.pass_rate * 100).toFixed(1)}%, ${result.duration_ms} ms)\n`);
  for (const [tier, v] of Object.entries(s.by_tier)) {
    process.stdout.write(`  ${tier.padEnd(9)} pass=${v.pass} fail=${v.fail} skip=${v.skip}\n`);
  }
  const cov = result.endpoint_coverage;
  process.stdout.write(`endpoint coverage: ${cov.exercised_routes}/${cov.expected_routes} ` +
    `(${cov.coverage_pct}%)${cov.missing_routes.length ? ` missing=${cov.missing_routes.join(', ')}` : ''}\n`);
  process.stdout.write(`report: ${out}\n`);
  if (s.fail) {
    for (const c of result.cases.filter((x) => x.status === 'fail')) {
      process.stdout.write(`\nFAIL ${c.tier} ${c.name}\n  ${c.error}\n`);
    }
    process.exitCode = 2;
  } else if (cov.expected_routes && cov.missing_routes.length) {
    process.stdout.write('\ngate: 100% endpoint coverage not met\n');
    process.exitCode = 2;
  }
}

/** Sequential short-circuit mode used by CI-style re-runs. */
async function runFailFast(ctx, only) {
  const TIERS = runner.TIERS;
  const wanted = only === 'all' ? TIERS : TIERS.filter((t) => t.toLowerCase() === only.toLowerCase());
  const chosen = runner.cases.filter((c) => wanted.includes(c.tier));
  const saved = runner.cases.splice(0, runner.cases.length, ...chosen);
  const res = await runner.runAll(ctx, { only: 'all' });
  runner.cases.push(...saved);
  return res;
}

main().then(() => process.exit(process.exitCode || 0)).catch((err) => {
  process.stderr.write(`harness error: ${err && err.stack ? err.stack : err}\n`);
  process.exit(3);
});
