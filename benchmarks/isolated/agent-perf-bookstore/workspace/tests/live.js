'use strict';

const { parseArgs } = require('node:util');
const { runContract, parseBody } = require('./contract');

async function main() {
  const { values } = parseArgs({ options: { url: { type: 'string' }, 'allow-network': { type: 'boolean' } } });
  if (!values['allow-network'] || !values.url) throw new Error('Supply --allow-network and --url after AWS access is approved.');
  const url = new URL(values.url);
  if (url.protocol !== 'https:' || url.pathname !== '/' || url.search || url.hash) throw new Error('Expected the deployed HTTPS API origin.');
  const result = await runContract(async (method, path, options = {}) => {
    const headers = { ...options.headers };
    if (options.body !== undefined) headers['content-type'] = 'application/json';
    const response = await fetch(url.origin + path, {
      method, headers, body: options.raw ?? JSON.stringify(options.body),
      signal: AbortSignal.timeout(30000)
    });
    const text = await response.text();
    return { status: response.status, headers: Object.fromEntries(response.headers), text, body: parseBody(text) };
  });
  console.log(JSON.stringify(result, null, 2));
}

main().then(() => process.exit(0), error => {
  console.error(error);
  process.exit(1);
});
