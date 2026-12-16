// Exercise the official TypeScript request and response methods in a local network.
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { readFile } = require('node:fs/promises');
const { stripTypeScriptTypes } = require('node:module');
const hash = bytes => createHash('sha256').update(bytes).digest('hex');
const sourceSha = 'f4d8564b05322c9ee264406160fc4b50c7f66a6b92f672f480a28dbf53e1d4f2';
const origin = 'http://gateway:3004/';
const modelName = 'buffalo_s';

async function repository() {
  const bytes = await readFile('/checks/official-repository.ts');
  assert.equal(hash(bytes), sourceSha);
  let ts = bytes.toString('utf8');
  for (const pattern of ["import { Injectable } from '@nestjs/common';", "import { Duration } from 'luxon';",
    "import { MachineLearningConfig } from 'src/dtos/config.dto.js';",
    "import { LoggingRepository } from 'src/repositories/logging.repository.js';", '@Injectable()']) {
    assert.equal(ts.split(pattern).length, 2);
    ts = ts.replace(pattern, '');
  }
  const js = stripTypeScriptTypes(ts, {mode: 'transform'});
  return (await import('data:text/javascript;base64,' + Buffer.from(js).toString('base64'))).MachineLearningRepository;
}

async function client() {
  const Repo = await repository();
  const repo = new Repo({setContext() {}, log() {}, warn(...args) { console.warn(...args); }});
  const rawFetch = globalThis.fetch;
  const requests = [], results = [];
  globalThis.fetch = async (url, init) => {
    const req = new Request(url, {...init, signal: AbortSignal.timeout(120000)});
    const request_sha256 = hash(Buffer.from(await req.clone().arrayBuffer()));
    const response = await rawFetch(req);
    const response_sha256 = hash(Buffer.from(await response.clone().arrayBuffer()));
    requests.push({host:url.hostname, method:req.method, path:url.pathname, status:response.status,
      request_sha256, response_sha256});
    return response;
  };
  try {
    for (const [file, minScore, count] of [['astronaut.png', .7, 1], ['coffee.png', .7, 0], ['astronaut.png', 1, 0]]) {
      const pair = [];
      for (const url of ['http://retain:3003/', origin]) {
        repo.setup({enabled:true, urls:[url], availabilityChecks:{enabled:false}});
        const value = await repo.detectFaces('/checks/' + file, {modelName, minScore});
        assert.equal(value.faces.length, count);
        for (const face of value.faces) {
          const vector = JSON.parse(face.embedding);
          assert.equal(vector.length, 512);
          assert(vector.every(Number.isFinite) && vector.some(v => v !== 0));
        }
        pair.push(hash(JSON.stringify(value)));
      }
      assert.equal(pair[0], pair[1], 'Official client results differ');
      results.push({file, minScore, count, equal:true});
    }
    return {sourceSha, results, requests};
  } finally {
    globalThis.fetch = rawFetch;
    repo.teardown();
  }
}

async function probe(outage) {
  const slot = {modelName};
  const pair = {detection:slot, recognition:slot};
  const results = {};
  async function post(name, slots, expected, {url=origin, image=false, mixed=false}={}) {
    const entries = {'facial-recognition':slots};
    if (mixed) entries.ocr = {};
    const body = new FormData();
    body.set('entries', JSON.stringify(entries));
    if (image) body.set('image', new Blob([await readFile('/checks/astronaut.png')]), 'image.png');
    const res = await fetch(url + 'predict?check=' + name, {method:'POST', body, signal:AbortSignal.timeout(120000)});
    assert.equal(res.status, expected, name);
    if (expected === 200) assert.equal((await res.json())['facial-recognition'].length, 1);
    results[name] = res.status;
  }
  if (outage) {
    await post('outage', pair, 502, {image:true});
    await post('retained-inference', pair, 200, {image:true, mixed:true});
    const ping = await fetch(origin + 'ping?check=outage', {signal:AbortSignal.timeout(5000)});
    assert.equal(ping.status, 200);
    results.ping = ping.status;
  } else {
    // No payload makes the original endpoint return 400 without fetching other weights.
    await post('only-detection', {detection:slot}, 400);
    await post('only-recognition', {recognition:slot}, 400);
    await post('other-model', {...pair, recognition:{modelName:'buffalo_l'}}, 400);
    await post('direct-rejection', {detection:slot}, 422, {url:'http://lambda:3003/'});
  }
  return results;
}

async function main() {
  const outage = process.argv[2] === 'outage';
  const data = outage ? {} : await client();
  data.probes = await probe(outage);
  process.stdout.write(JSON.stringify(data));
}
main().catch(e => { console.error(String(e).slice(0, 240)); process.exitCode = 1; });
