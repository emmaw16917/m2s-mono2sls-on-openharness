'use strict';

// Deployment-only entrypoint; app source and business routes are untouched.
async function start() {
  const { NODE_ENV, AUTH_DEV_MODE, AWS_REGION, RSI_BOOKSTORE_JWT_PARAMETER } = process.env;
  if (NODE_ENV !== 'production' || AUTH_DEV_MODE !== 'false' || !AWS_REGION || !RSI_BOOKSTORE_JWT_PARAMETER) {
    throw new Error('Bookstore baseline requires production auth and runtime signing configuration');
  }

  const SSM = require('aws-sdk/clients/ssm');
  const ssm = new SSM({ region: AWS_REGION, maxRetries: 3, httpOptions: { connectTimeout: 2000, timeout: 5000 } });
  const response = await ssm.getParameter({ Name: RSI_BOOKSTORE_JWT_PARAMETER, WithDecryption: true }).promise();
  if (response.Parameter?.Type !== 'SecureString') throw new Error('Expected SecureString');
  const { access, refresh } = JSON.parse(response.Parameter.Value);
  const validKey = key => typeof key === 'string' && /^[A-Za-z0-9_-]{43}$/.test(key);
  if (!validKey(access) || !validKey(refresh) || access === refresh) throw new Error('Invalid signing configuration');
  process.env.JWT_SECRET = access;
  process.env.JWT_REFRESH_SECRET = refresh;

  const app = require('./server.js');
  app.get('/health', (_req, res) => res.status(200).json({ status: 'ok' }));
}

start().catch(() => {
  // Never log the parameter response or a parsing exception containing it.
  console.error('Bookstore startup failed; check runtime configuration, signing parameter availability, and app dependencies.');
  process.exit(1);
});
