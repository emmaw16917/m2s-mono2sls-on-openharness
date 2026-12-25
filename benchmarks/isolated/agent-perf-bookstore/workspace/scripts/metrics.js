'use strict';

const { spawnSync } = require('node:child_process');
const { readFileSync, writeFileSync } = require('node:fs');
const { resolve, relative, isAbsolute } = require('node:path');
const { setTimeout: sleep } = require('node:timers/promises');
const { parseArgs } = require('node:util');
const { percentiles } = require('./benchmark');

const root = resolve(__dirname, '..');

function workspaceFile(name) {
  const path = resolve(root, name);
  const rel = relative(root, path);
  if (!rel || rel.startsWith('..') || isAbsolute(rel)) throw new Error('File must be inside workspace.');
  return path;
}

function reader(state) {
  return (...args) => {
    const result = spawnSync('aws', [...args, '--region', state.region, '--profile', state.profile,
      '--no-cli-pager', '--output', 'json'], { encoding: 'utf8', maxBuffer: 16 * 1024 * 1024, windowsHide: true });
    if (result.error) throw result.error;
    if (result.status) throw new Error(result.stderr);
    return JSON.parse(result.stdout);
  };
}

function metricQueries(output, tableNames) {
  const queries = [];
  function add(namespace, dimensions, metrics) {
    for (const [MetricName, Stat] of metrics) {
      queries.push({
        Id: 'm' + queries.length,
        Label: [Object.values(dimensions).join('/'), MetricName, Stat].join(' '),
        MetricStat: {
          Metric: {
            Namespace: namespace, MetricName,
            Dimensions: Object.entries(dimensions).map(([Name, Value]) => ({ Name, Value }))
          },
          Period: 60, Stat
        }
      });
    }
  }
  add('AWS/ApiGateway', { ApiId: output.HttpApiId }, [
    ['Count', 'SampleCount'], ['4xx', 'Sum'], ['5xx', 'Sum'], ['Latency', 'p95'], ['Latency', 'p99'],
    ['IntegrationLatency', 'p95'], ['IntegrationLatency', 'p99']
  ]);
  for (const FunctionName of [output.ApiFunctionName, output.WorkerFunctionName]) {
    add('AWS/Lambda', { FunctionName }, [
      ['Invocations', 'Sum'], ['Errors', 'Sum'], ['Throttles', 'Sum'], ['Duration', 'p95'], ['Duration', 'p99'],
      ['ConcurrentExecutions', 'Maximum'], ...(FunctionName === output.WorkerFunctionName ? [['IteratorAge', 'Maximum']] : [])
    ]);
  }
  for (const TableName of tableNames) {
    add('AWS/DynamoDB', { TableName }, [
      ['ConsumedReadCapacityUnits', 'Sum'], ['ConsumedWriteCapacityUnits', 'Sum'],
      ['ReadThrottleEvents', 'Sum'], ['WriteThrottleEvents', 'Sum'], ['TransactionConflict', 'Sum']
    ]);
  }
  add('AWS/DynamoDB', { TableName: output.JobsTableName, GlobalSecondaryIndexName: 'due-jobs' }, [
    ['ConsumedReadCapacityUnits', 'Sum'], ['ConsumedWriteCapacityUnits', 'Sum'],
    ['ReadThrottleEvents', 'Sum'], ['WriteThrottleEvents', 'Sum']
  ]);
  return queries;
}

async function reportLogs(aws, functions, startMs, endMs) {
  const request = {
    logGroupNames: functions.map(name => '/aws/lambda/' + name),
    startTime: Math.floor(startMs / 1000), endTime: Math.ceil(endMs / 1000),
    queryString: [
      'filter @type = "REPORT"',
      'parse @message /Init Duration: (?<initMs>[0-9.]+) ms/',
      'stats count(*) as invocations, count(initMs) as coldStarts, pct(initMs, 95) as coldP95Ms,',
      'sum(@billedDuration) as billedMs, pct(@duration, 95) as durationP95Ms, pct(@duration, 99) as durationP99Ms by @log'
    ].join('\n')
  };
  const { queryId } = aws('logs', 'start-query', '--cli-input-json', JSON.stringify(request));
  for (let attempt = 0; attempt < 30; attempt++) {
    const result = aws('logs', 'get-query-results', '--query-id', queryId);
    if (result.status === 'Complete') return result;
    if (!['Scheduled', 'Running'].includes(result.status)) throw new Error('Logs Insights query ' + result.status);
    await sleep(2000);
  }
  throw new Error('Logs Insights query is still running: ' + queryId);
}

async function checkoutJobs(aws, table, records) {
  const result = new Map();
  for (let start = 0; start < records.length; start += 100) {
    let request = {
      [table]: {
        Keys: records.slice(start, start + 100).map(({ orderId }) => ({ orderId: { S: orderId } })),
        ConsistentRead: true,
        ProjectionExpression: 'orderId, phase, createdAt, completedAt'
      }
    };
    for (let attempt = 0; Object.keys(request).length; attempt++) {
      if (attempt === 8) throw new Error('DynamoDB BatchGet still has unprocessed checkout IDs.');
      const rows = aws('dynamodb', 'batch-get-item', '--request-items', JSON.stringify(request));
      for (const row of rows.Responses[table] || []) result.set(row.orderId.S, row);
      request = rows.UnprocessedKeys || {};
      if (Object.keys(request).length) await sleep(50 * 2 ** attempt);
    }
  }
  return result;
}

async function checkAsync(aws, table, records) {
  const jobs = await checkoutJobs(aws, table, records);
  const phaseResults = {};
  const missing = [];
  for (const record of records) {
    phaseResults[record.phase] ??= { completed: 0, expected: 0, checkoutToCounterMs: [], submitToCounterMs: [] };
    const phase = phaseResults[record.phase];
    phase.expected++;
    const job = jobs.get(record.orderId);
    if (job?.phase.S !== 'done' || !job.completedAt) {
      missing.push({ orderId: record.orderId, phase: job?.phase.S || 'missing' });
      continue;
    }
    phase.completed++;
    phase.checkoutToCounterMs.push(Number(job.completedAt.N) - Number(job.createdAt.N));
    phase.submitToCounterMs.push(Number(job.completedAt.N) - record.submittedAt);
  }
  for (const phase of Object.values(phaseResults)) {
    phase.checkoutToCounterMs = percentiles(phase.checkoutToCounterMs);
    phase.submitToCounterMs = percentiles(phase.submitToCounterMs);
  }
  return { phases: phaseResults, missing };
}

async function main() {
  const { values } = parseArgs({ options: {
    'allow-aws': { type: 'boolean' }, benchmark: { type: 'string', default: 'benchmark.json' },
    output: { type: 'string', default: 'metrics.json' }
  } });
  if (!values['allow-aws']) throw new Error('Supply --allow-aws after cloud access is approved.');
  const state = JSON.parse(readFileSync(workspaceFile('deployment-state.json'), 'utf8'));
  const benchmark = JSON.parse(readFileSync(workspaceFile(values.benchmark), 'utf8'));
  const path = workspaceFile(values.output);
  const aws = reader(state);
  if (aws('sts', 'get-caller-identity').Account !== state.account_id) throw new Error('AWS profile account differs from local deployment state.');
  const stack = aws('cloudformation', 'describe-stacks', '--stack-name', state.stack).Stacks[0];
  const tags = Object.fromEntries(stack.Tags.map(tag => [tag.Key, tag.Value]));
  if (tags['benchmark:run'] !== 'agent-perf-bookstore' || tags['benchmark:deployment'] !== state.owner) throw new Error('Stack ownership check failed.');
  const output = Object.fromEntries(stack.Outputs.map(row => [row.OutputKey, row.OutputValue]));
  if (benchmark.baseUrl !== output.BaseUrl) throw new Error('Benchmark belongs to another API.');
  const resources = aws('cloudformation', 'list-stack-resources', '--stack-name', state.stack).StackResourceSummaries;
  const tables = resources.filter(entry => entry.ResourceType === 'AWS::DynamoDB::Table').map(entry => entry.PhysicalResourceId);
  const start = Date.parse(benchmark.startedAt);
  const end = Date.parse(benchmark.drainedAt);
  const metricStart = new Date(Math.floor(start / 60000) * 60000).toISOString();
  const metricEnd = new Date(Math.ceil((end + 120000) / 60000) * 60000).toISOString();
  const asyncVerification = await checkAsync(aws, output.JobsTableName, benchmark.checkoutOrderIds);
  const metrics = aws('cloudwatch', 'get-metric-data', '--start-time', metricStart, '--end-time', metricEnd,
    '--metric-data-queries', JSON.stringify(metricQueries(output, tables)));
  const logs = await reportLogs(aws, [output.ApiFunctionName, output.WorkerFunctionName], start, end + 120000);
  const alarmState = aws('cloudwatch', 'describe-alarms', '--alarm-name-prefix', state.stack).MetricAlarms;
  writeFileSync(path, JSON.stringify({ functions: [output.ApiFunctionName, output.WorkerFunctionName],
    metricStart, metricEnd, asyncVerification, metrics, logs, alarmState }, null, 2) + '\n', { flag: 'wx' });
  console.log(JSON.stringify(asyncVerification, null, 2));
  if (asyncVerification.missing.length) process.exitCode = 2;
}

main().then(() => process.exit(process.exitCode || 0), error => {
  console.error(error);
  process.exit(1);
});
