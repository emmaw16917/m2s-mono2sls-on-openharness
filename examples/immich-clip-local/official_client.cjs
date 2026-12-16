// Execute pinned official Repository method bodies, without booting Nest/DB/BullMQ.
// Only dependency injection/type imports are removed; no request methods replaced.
const fs = require('node:fs/promises');
const { createHash } = require('node:crypto');
const { stripTypeScriptTypes } = require('node:module');
const path = require('node:path');
const hash = data => createHash('sha256').update(data).digest('hex');
const SOURCE_SHA = 'f4d8564b05322c9ee264406160fc4b50c7f66a6b92f672f480a28dbf53e1d4f2';

async function main() {
  const config = JSON.parse(await fs.readFile(process.argv[2], 'utf8'));
  const bytes = await fs.readFile(config.repository);
  if (hash(bytes) !== SOURCE_SHA) throw Error('Official Repository source hash differs');
  for (const key of ['hybrid', 'original']) {
    const u = new URL(config[key]);
    if (u.protocol !== 'http:' || !['127.0.0.1','gateway','retain'].includes(u.hostname) || u.username || u.password || u.pathname !== '/' || u.search || u.hash)
      throw Error('Only explicit local handoff endpoints are accepted');
  }
  let source = bytes.toString('utf8');
  const removed = ["import { Injectable } from '@nestjs/common';", "import { Duration } from 'luxon';",
    "import { MachineLearningConfig } from 'src/dtos/config.dto.js';",
    "import { LoggingRepository } from 'src/repositories/logging.repository.js';", '@Injectable()'];
  for (const line of removed) {
    if (source.split(line).length !== 2) throw Error('Unexpected official import/decorator layout');
    source = source.replace(line, '');
  }
  // Availability checks are disabled below; accidental use is an error, not a fake timer.
  source += '\nconst Duration = { fromObject() { throw Error("Health timer not exercised by this client check"); } };\n';
  const js = stripTypeScriptTypes(source, { mode: 'transform', sourceMap: false });
  const { MachineLearningRepository } = await import('data:text/javascript;base64,' + Buffer.from(js).toString('base64'));
  const logger = { setContext() {}, log() {}, warn(...args) { process.stderr.write(args.map(String).join(' ')+'\n'); } };
  const rawFetch = globalThis.fetch;
  const requests = [];
  let active;
  globalThis.fetch = async (url, init) => {
    const request = new Request(url, { ...init, signal: AbortSignal.timeout(180000) });
    const requestBytes = Buffer.from(await request.clone().arrayBuffer());
    const response = await rawFetch(request);
    const responseBytes = Buffer.from(await response.clone().arrayBuffer());
    const u = new URL(url);
    requests.push({ label: active, method: request.method, path: u.pathname+u.search, status: response.status,
      request_sha256: hash(requestBytes), response_sha256: hash(responseBytes), request_body_b64: requestBytes.toString('base64'),
      request_headers: [...request.headers], response_body_b64: responseBytes.toString('base64'), response_headers: [...response.headers] });
    return response;
  };
  const models = {};
  for (const label of ['original','hybrid']) {
    const repo = new MachineLearningRepository(logger);
    repo.setup({ enabled:true, urls:[config[label]], availabilityChecks:{enabled:false}, clip:{modelName:config.model} });
    models[label]=repo;
  }
  const inputs=[];
  for (const im of config.images) {
    inputs.push({id:im.id+'-image',method:'encodeImage',value:path.join(config.assets,im.file)});
    inputs.push({id:im.id+'-text',method:'encodeText',value:im.text});
  }
  inputs.push({id:'unicode-text',method:'encodeText',value:config.unicode_text});
  const results=[];
  try {
    for (const input of inputs) {
      const values={};
      for (const label of ['original','hybrid']) {
        active=label;
        const wire = await models[label][input.method](input.value,{modelName:config.model});
        if (typeof wire!=='string') throw Error('Official vector field is no longer a string');
        const vector=JSON.parse(wire);
        if (!Array.isArray(vector) || vector.length!==512 || vector.some(x=>!Number.isFinite(x))) throw Error('Invalid vector');
        values[label]=vector;
      }
      const fixed=config.vectors[input.id].values;
      const difference=Math.max(...values.hybrid.map((x,i)=>Math.max(Math.abs(x-values.original[i]),Math.abs(x-fixed[i]),Math.abs(values.original[i]-fixed[i]))));
      if (difference>1e-6) throw Error('Vector mismatch: '+input.id);
      results.push({id:input.id,max_abs_diff:difference,...values});
    }
    process.stdout.write(JSON.stringify({status:'PASS',source_sha256:SOURCE_SHA,transformed_sha256:hash(js),
      scope:'official_ml_repository_methods_only',full_immich_server_verified:false,
      shell_changes:removed,availability_checks:false,cases:results.length,results,requests}));
  } finally {
    globalThis.fetch=rawFetch;
    for (const repo of Object.values(models)) repo.teardown();
  }
}
main().catch(error=>{process.stderr.write(String(error.stack||error)+'\n');process.exitCode=1;});
