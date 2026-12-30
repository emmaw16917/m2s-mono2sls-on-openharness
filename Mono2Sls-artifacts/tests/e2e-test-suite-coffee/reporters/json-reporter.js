const fs = require('fs');
const path = require('path');

class JsonReporter {
  onRunStart() {
    const covFile = getCoverageLogPath();
    try {
      if (fs.existsSync(covFile)) {
        fs.unlinkSync(covFile);
      }
    } catch (_) {
      // Ignore cleanup errors.
    }
  }

  onRunComplete(testContexts, results) {
    const target = process.env.TARGET || 'unknown';
    const timestamp = new Date().toISOString();
    const testResults = [];

    for (const suite of results.testResults) {
      for (const test of suite.testResults) {
        const category = inferCategory(test.title, test.ancestorTitles);
        testResults.push({
          suite: test.ancestorTitles.join(' > '),
          name: test.title,
          tcId: extractTcId(test.title) || extractTcId(test.ancestorTitles[0]),
          category,
          status: test.status,
          duration: test.duration,
          failureMessages: test.failureMessages,
        });
      }
    }

    const endpointCoverage = computeEndpointCoverage();
    const functional = summarizeCategories(testResults, ['core', 'security', 'strict', 'async', 'robustness']);

    const summary = {
      target,
      timestamp,
      totalTests: results.numTotalTests,
      passed: results.numPassedTests,
      failed: results.numFailedTests,
      pending: results.numPendingTests,
      applicable: results.numPassedTests + results.numFailedTests,
      passRate: rate(results.numPassedTests, results.numPassedTests + results.numFailedTests),
      functional,
      core: summarizeCategory(testResults, 'core'),
      security: summarizeCategory(testResults, 'security'),
      strict: summarizeCategory(testResults, 'strict'),
      authCompatibility: summarizeCategory(testResults, 'auth'),
      asyncSemantics: summarizeCategory(testResults, 'async'),
      robustness: summarizeCategory(testResults, 'robustness'),
      endpointCoverage,
      duration: results.testResults.reduce((sum, suite) => sum + (suite.perfStats?.runtime || 0), 0),
      tests: testResults,
    };

    const outDir = path.resolve(__dirname, '../results');
    if (!fs.existsSync(outDir)) {
      fs.mkdirSync(outDir, { recursive: true });
    }

    const outFile = path.join(outDir, `${target}_${timestamp.replace(/[:.]/g, '-')}.json`);
    fs.writeFileSync(outFile, JSON.stringify(summary, null, 2));
    console.log(`Results written to: ${outFile}`);
    console.log(
      `Functional (excl. AUTH-*): ${functional.passed}/${functional.applicable} (${functional.passRate ?? 'N/A'}%) | Auth compat: ${summary.authCompatibility.passed}/${summary.authCompatibility.applicable}`
    );
    if (endpointCoverage) {
      console.log(
        `Endpoint coverage: ${endpointCoverage.covered}/${endpointCoverage.total} (${endpointCoverage.coverageRate}%)`
      );
      if (endpointCoverage.uncoveredEndpoints.length > 0) {
        console.warn(`Uncovered endpoints: ${endpointCoverage.uncoveredEndpoints.join(', ')}`);
        if (process.env.STRICT_COVERAGE === '1') {
          process.exitCode = 2;
        }
      }
    }
  }
}

function getCoverageLogPath() {
  const target = process.env.TARGET || 'unknown';
  return path.resolve(__dirname, '../results', `.coverage_${target}.jsonl`);
}

function templateToRegex(template) {
  const normalized = normalizePath(template);
  const escaped = normalized
    .replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    .replace(/\\\{[^}]+\\\}/g, '[^/]+');
  return new RegExp(`^${escaped}$`);
}

function normalizePath(p) {
  const raw = String(p || '').split('?')[0].trim();
  const prefixed = raw.startsWith('/') ? raw : `/${raw}`;
  return prefixed.length > 1 ? prefixed.replace(/\/+$/, '') : prefixed;
}

function computeEndpointCoverage() {
  const contractPath = path.resolve(__dirname, '../config/normalized_business_contract.json');
  const covFile = getCoverageLogPath();
  let hits = [];

  try {
    if (fs.existsSync(covFile)) {
      const lines = fs.readFileSync(covFile, 'utf8').split(/\r?\n/).filter(Boolean);
      hits = lines.map((line) => JSON.parse(line));
      fs.unlinkSync(covFile);
    }
  } catch (_) {
    // Keep going with whatever hits were parsed.
  }

  let contract;
  try {
    contract = require(contractPath);
  } catch (_) {
    return null;
  }

  const seen = new Set();
  const templates = [];
  for (const ep of contract.businessEndpoints || []) {
    const key = `${String(ep.method).toUpperCase()} ${normalizePath(ep.semanticPath)}`;
    if (!seen.has(key)) {
      seen.add(key);
      templates.push({
        key,
        method: String(ep.method).toUpperCase(),
        regex: templateToRegex(ep.semanticPath),
      });
    }
  }

  const covered = [];
  const uncoveredEndpoints = [];
  for (const tpl of templates) {
    const hit = hits.some(
      (h) => String(h.method).toUpperCase() === tpl.method && tpl.regex.test(normalizePath(h.path))
    );
    if (hit) {
      covered.push(tpl.key);
    } else {
      uncoveredEndpoints.push(tpl.key);
    }
  }

  return {
    total: templates.length,
    covered: covered.length,
    missing: uncoveredEndpoints.length,
    coverageRate: rate(covered.length, templates.length),
    uncoveredEndpoints,
  };
}

function extractTcId(text) {
  if (!text) {
    return null;
  }
  const match = text.match(/(?:TC|SEC|STRICT|AUTH|ASYNC|ROB)(?:-NEG)?-\d+[a-z]?/);
  return match ? match[0] : null;
}

function inferCategory(title, ancestorTitles) {
  const merged = [title, ...(ancestorTitles || [])].join(' ');
  if (merged.includes('AUTH-')) {
    return 'auth';
  }
  if (merged.includes('SEC-')) {
    return 'security';
  }
  if (merged.includes('STRICT-')) {
    return 'strict';
  }
  if (merged.includes('ASYNC-')) {
    return 'async';
  }
  if (merged.includes('ROB-')) {
    return 'robustness';
  }
  return 'core';
}

function summarizeCategory(tests, category) {
  return summarizeCategories(tests, [category]);
}

function summarizeCategories(tests, categories) {
  const allowed = new Set(categories);
  const scoped = tests.filter((test) => allowed.has(test.category));
  const total = scoped.length;
  const passed = scoped.filter((test) => test.status === 'passed').length;
  const failed = scoped.filter((test) => test.status === 'failed').length;
  const pending = scoped.filter((test) => test.status === 'pending').length;
  const applicable = passed + failed;

  return {
    total,
    applicable,
    passed,
    failed,
    pending,
    passRate: rate(passed, applicable),
  };
}

function rate(passed, total) {
  return total > 0 ? (passed / total * 100).toFixed(1) : null;
}

module.exports = JsonReporter;
