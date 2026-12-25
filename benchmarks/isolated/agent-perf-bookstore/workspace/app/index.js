'use strict';

const { createApi } = require('./api');
const { fromEnvironment, bcrypt } = require('./auth');
const { createDynamo, fromItem } = require('./dynamo');
const { createStore } = require('./store');

let dynamo;
let store;
let api;

function applicationStore() {
  if (!store) {
    const db = Object.fromEntries(['get', 'query', 'scan', 'write', 'transact'].map(operation =>
      [operation, (...args) => (dynamo ??= createDynamo())[operation](...args)]));
    store = createStore(db, {
      identity: process.env.IDENTITY_TABLE, cart: process.env.CART_TABLE, orders: process.env.ORDERS_TABLE,
      jobs: process.env.JOBS_TABLE, counters: process.env.COUNTERS_TABLE
    }, { rankingCacheMs: Number(process.env.RANKING_CACHE_MS ?? 1000) });
  }
  return store;
}

exports.api = (event, context) => {
  api ??= createApi({
    store: applicationStore(), tokens: fromEnvironment(process.env), passwords: bcrypt,
    devMode: process.env.AUTH_DEV_MODE === 'true'
  });
  return api(event, context);
};

async function processStream(event, store, remainingTime, logger = console) {
  const batchItemFailures = [];
  const records = event.Records;
  const deadline = Date.now() + Math.max(0, remainingTime() - 2500);
  for (let start = 0; start < records.length; start += 8) {
    const failures = await Promise.all(records.slice(start, start + 8).map(async ({ dynamodb: record }) => {
      try {
        const { orderId } = fromItem(record.Keys);
        await store.processJob(orderId, { deadline });
        return null;
      } catch (error) {
        logger.error('Checkout stream processing failed', {
          sequence: record.SequenceNumber, error: error.name, message: error.message
        });
        return { itemIdentifier: record.SequenceNumber };
      }
    }));
    batchItemFailures.push(...failures.filter(Boolean));
  }
  return { batchItemFailures };
}

exports.processStream = processStream;
exports.worker = (event, context) => {
  const store = applicationStore();
  return Array.isArray(event.Records)
    ? processStream(event, store, () => context.getRemainingTimeInMillis())
    : store.recover(context);
};
