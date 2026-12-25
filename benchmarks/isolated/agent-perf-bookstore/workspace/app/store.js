'use strict';

const { randomInt, randomUUID } = require('node:crypto');
const { setTimeout: sleep } = require('node:timers/promises');

// Keep checkout transactions below the DynamoDB aggregate size limit even
// when the cart rows being deleted were created with full-size HTTP bodies.
const CART_CHUNK = 32;
const RANK_CHUNK = 99;
const COUNTER_SHARDS = 64;
const RECOVERY_BUCKETS = 8;
const RECOVERY_GRACE_MS = 120_000;
const DONE_RETENTION_SECONDS = 604_800;

const put = (table, item, absent) => ({ type: 'Put', table, item, absent });
const remove = (table, key) => ({ type: 'Delete', table, key });
const update = (table, key, changes) => ({ type: 'Update', table, key, ...changes });

function stringKey(value, field, limit = 2048) {
  if (typeof value !== 'string') throw new Error('One or more parameter values were invalid: Type mismatch for key ' + field + ' expected: S');
  if (!value) throw new Error('One or more parameter values were invalid: An AttributeValue may not contain an empty string. Key: ' + field);
  if (Buffer.byteLength(value) > limit) {
    throw new Error('One or more parameter values were invalid: Size of key exceeded the maximum size limit for key ' + field);
  }
  return value;
}

function reason(error, code, index) {
  return error.name === 'TransactionCanceledException' &&
    (index === undefined
      ? error.CancellationReasons?.some(entry => entry.Code === code)
      : error.CancellationReasons?.[index]?.Code === code);
}

function retryable(error) {
  return reason(error, 'TransactionConflict') || reason(error, 'ThrottlingError') ||
    reason(error, 'ProvisionedThroughputExceeded') || error.name === 'TransactionConflictException';
}

function createStore(db, tables, options = {}) {
  const now = options.now || Date.now;
  const uuid = options.uuid || randomUUID;
  const wait = options.wait || sleep;
  const ttl = options.rankingCacheMs ?? 1000;
  let ranking = [];
  let rankingUntil = 0;
  let loadingRanking;

  const cartKey = (customerId, bookId) => ({
    customerId: stringKey(customerId, 'customerId'), bookId: stringKey(bookId, 'bookId', 1024)
  });
  const orderKey = ({ customerId, orderId }) => ({ customerId, orderId });

  async function conflictRetry(action) {
    for (let attempt = 0; ; attempt++) {
      try {
        return await action();
      } catch (error) {
        if (attempt === 7 || !retryable(error)) throw error;
        await wait(randomInt(1, 10 * (2 ** Math.min(attempt, 5))));
      }
    }
  }

  async function register(user) {
    const email = stringKey(user.email, 'email');
    const userId = user.userId;
    try {
      await conflictRetry(() => db.transact([
        put(tables.identity, { id: email, kind: 'email', userId }, 'id'),
        put(tables.identity, { id: userId, kind: 'user', ...user }, 'id')
      ]));
      return true;
    } catch (error) {
      if (reason(error, 'ConditionalCheckFailed', 0)) return false;
      throw error;
    }
  }

  async function findUser(userId) {
    const record = await db.get(tables.identity, { id: stringKey(userId, 'userId'), kind: 'user' });
    if (!record) return;
    const { id, kind, ...user } = record;
    return user;
  }

  async function findByEmail(email) {
    const reference = await db.get(tables.identity, { id: stringKey(email, 'email'), kind: 'email' });
    return reference && findUser(reference.userId);
  }

  function deleteCartActions(order, keys) {
    return keys.map(bookId => remove(tables.cart, cartKey(order.customerId, bookId)));
  }

  function cartIds(books) {
    return [...new Set(books.map(book => stringKey(book.bookId, 'bookId', 1024)))];
  }

  function sales(books) {
    const quantities = new Map();
    for (const { bookId, quantity } of books) {
      if (typeof quantity === 'number' && Number.isFinite(quantity)) {
        quantities.set(bookId, (quantities.get(bookId) || 0) + quantity);
      }
    }
    return [...quantities];
  }

  async function checkout(customerId, books, deadline) {
    stringKey(customerId, 'customerId');
    const keys = cartIds(books);
    const orderId = uuid();
    const createdAt = now();
    const order = { customerId, orderId, orderDate: createdAt, books };
    const inline = keys.length <= CART_CHUNK;
    const partition = Number.parseInt(orderId.slice(0, 8), 16);
    const job = {
      orderId, customerId, phase: inline ? 'rank' : 'cart', offset: 0, createdAt,
      bucket: String(partition % RECOVERY_BUCKETS), dueAt: createdAt + RECOVERY_GRACE_MS,
      shard: String(partition % COUNTER_SHARDS)
    };
    await conflictRetry(() => db.transact([
      put(tables.orders, inline ? order : { ...order, pending: true }, 'customerId'),
      put(tables.jobs, job, 'orderId'),
      ...(inline ? deleteCartActions(order, keys) : [])
    ]));
    if (!inline) await processJob(orderId, { stopAtRank: true, deadline });
    return orderId;
  }

  async function processJob(orderId, { stopAtRank = false, deadline = Infinity } = {}) {
    let order;
    let conflicts = 0;
    while (now() < deadline) {
      const job = await db.get(tables.jobs, { orderId });
      if (!job || job.phase === 'done' || (stopAtRank && job.phase === 'rank')) return;
      order ??= await db.get(tables.orders, orderKey(job));
      if (!order) throw new Error('Checkout order missing for durable job ' + orderId);
      const match = { phase: job.phase, offset: job.offset };
      let actions;
      if (job.phase === 'cart') {
        const keys = cartIds(order.books);
        const end = Math.min(keys.length, job.offset + CART_CHUNK);
        const finished = end === keys.length;
        actions = [
          update(tables.jobs, { orderId }, {
            match, set: { offset: finished ? 0 : end, phase: finished ? 'rank' : 'cart' }
          }),
          ...deleteCartActions(order, keys.slice(job.offset, end))
        ];
        if (finished) actions.push(update(tables.orders, orderKey(order), { remove: ['pending'] }));
      } else if (job.phase === 'rank') {
        const quantities = sales(order.books);
        const end = Math.min(quantities.length, job.offset + RANK_CHUNK);
        const finished = end === quantities.length;
        const completedAt = now();
        actions = [
          update(tables.jobs, { orderId }, {
            match,
            set: finished ? {
              phase: 'done', offset: end, completedAt,
              expiresAt: Math.floor(completedAt / 1000) + DONE_RETENTION_SECONDS
            } : { offset: end },
            ...(finished ? { remove: ['bucket', 'dueAt'] } : {})
          }),
          ...quantities.slice(job.offset, end).map(([bookId, quantity]) =>
            update(tables.counters, { shard: job.shard, bookId }, { add: { salesCount: quantity } }))
        ];
      } else {
        throw new Error('Unknown checkout job phase ' + job.phase);
      }
      try {
        await db.transact(actions);
        conflicts = 0;
        if (actions[0].set.phase === 'done' || (stopAtRank && actions[0].set.phase === 'rank')) return;
      } catch (error) {
        if ((!retryable(error) && !reason(error, 'ConditionalCheckFailed', 0)) || ++conflicts > 8) throw error;
        await wait(randomInt(1, 10 * (2 ** Math.min(conflicts, 5))));
      }
    }
    throw new Error('Checkout processing deadline reached for ' + orderId);
  }

  async function recover(context) {
    const deadline = now() + Math.max(0, (context?.getRemainingTimeInMillis() ?? 60_000) - 3000);
    let failed = 0;
    const asOf = now();
    await Promise.all(Array.from({ length: RECOVERY_BUCKETS }, async (_, bucket) => {
      let cursor;
      do {
        const page = await db.query(tables.jobs, { bucket: String(bucket) },
          { index: 'due-jobs', due: asOf, cursor, limit: 16 });
        for (let start = 0; start < page.items.length && now() < deadline; start += 4) {
          await Promise.all(page.items.slice(start, start + 4).map(async ({ orderId }) => {
            try {
              await processJob(orderId, { deadline });
            } catch (error) {
              failed++;
              console.error('Checkout recovery failed', { orderId, error: error.name, message: error.message });
            }
          }));
        }
        cursor = page.cursor;
      } while (cursor && now() < deadline);
    }));
    if (failed || now() >= deadline) throw new Error('Checkout recovery incomplete: ' + failed + ' recorded failures');
  }

  async function refreshRanking() {
    const counts = new Map();
    let cursor;
    do {
      const page = await db.scan(tables.counters, cursor);
      for (const { bookId, salesCount } of page.items) {
        counts.set(bookId, (counts.get(bookId) || 0) + salesCount);
      }
      cursor = page.cursor;
    } while (cursor);
    ranking = [...counts].sort(([left, a], [right, b]) => b - a || Buffer.compare(Buffer.from(left), Buffer.from(right)))
      .slice(0, 20).map(([bookId]) => bookId);
    rankingUntil = now() + ttl;
    return ranking;
  }

  return {
    register, findUser, findByEmail, checkout, processJob, recover,
    async listCart(customerId) {
      return (await db.query(tables.cart, { customerId: stringKey(customerId, 'customerId') })).items;
    },
    getCart: (customerId, bookId) => db.get(tables.cart, cartKey(customerId, bookId)),
    putCart: (customerId, bookId, fields) => db.write(put(tables.cart, { ...cartKey(customerId, bookId), ...fields })),
    updateCart: (customerId, bookId, quantity) =>
      db.write(update(tables.cart, cartKey(customerId, bookId), { set: { quantity } })),
    removeCart: (customerId, bookId) => db.write(remove(tables.cart, cartKey(customerId, bookId))),
    async listOrders(customerId) {
      const result = await db.query(tables.orders, { customerId: stringKey(customerId, 'customerId') });
      return result.items.filter(order => !order.pending);
    },
    async bestsellers() {
      if (now() < rankingUntil) return ranking;
      loadingRanking ??= refreshRanking().finally(() => { loadingRanking = undefined; });
      return loadingRanking;
    }
  };
}

module.exports = { createStore, CART_CHUNK, COUNTER_SHARDS, RECOVERY_GRACE_MS };
