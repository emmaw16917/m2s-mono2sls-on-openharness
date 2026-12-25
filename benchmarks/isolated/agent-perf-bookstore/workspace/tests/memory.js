'use strict';

const keys = {
  identity: ['id', 'kind'], cart: ['customerId', 'bookId'], orders: ['customerId', 'orderId'],
  jobs: ['orderId'], counters: ['shard', 'bookId']
};

function memory() {
  const tables = Object.fromEntries(Object.keys(keys).map(name => [name, new Map()]));
  const faults = { transactions: [], scan: false };
  const keyFor = (table, object) => JSON.stringify(keys[table].map(field => object[field]));
  const matches = (current, expected) =>
    current && Object.entries(expected).every(([field, value]) => current[field] === value);
  const changes = [];
  const scans = [];
  let pageSize = Infinity;
  let pause;

  function prepare(action) {
    const { table, type } = action;
    const key = keyFor(table, action.key || action.item);
    const current = tables[table].get(key);
    if ((action.absent && current && action.absent in current) || (action.match && !matches(current, action.match))) return;
    return () => {
      if (type === 'Delete') {
        tables[table].delete(key);
      } else if (type === 'Put') {
        tables[table].set(key, structuredClone(action.item));
      } else {
        const next = { ...(current || action.key), ...structuredClone(action.set) };
        for (const field of action.remove || []) delete next[field];
        for (const [field, delta] of Object.entries(action.add || {})) next[field] = (next[field] || 0) + delta;
        tables[table].set(key, next);
      }
    };
  }

  function canceled(codes) {
    return Object.assign(new Error('Transaction canceled'), {
      name: 'TransactionCanceledException', CancellationReasons: codes.map(Code => ({ Code }))
    });
  }

  return {
    faults, changes, scans,
    rows: table => structuredClone([...tables[table].values()]),
    get: async (table, key) => structuredClone(tables[table].get(keyFor(table, key))),
    setScanPageSize: size => { pageSize = size; },
    beforeTransaction: handler => { pause = handler; },
    async query(table, key, options = {}) {
      const { cursor, due, limit } = options;
      const sorted = [...tables[table].entries()]
        .filter(([id, row]) => (!cursor || id > cursor) && matches(row, key) && (!due || row.dueAt <= due))
        .sort(([a], [b]) => Buffer.compare(Buffer.from(a), Buffer.from(b)));
      const page = sorted.slice(0, limit);
      return { items: structuredClone(page.map(([, row]) => row)),
        cursor: sorted.length > page.length ? page.at(-1)[0] : undefined };
    },
    async scan(table, cursor = 0) {
      scans.push([table, cursor]);
      if (faults.scan) throw new Error('Simulated read failure');
      const values = [...tables[table].values()];
      return { items: structuredClone(values.slice(cursor, cursor + pageSize)),
        cursor: values.length > cursor + pageSize ? cursor + pageSize : undefined };
    },
    async write(action) {
      prepare(action)();
      changes.push([action]);
    },
    async transact(actions) {
      if (pause) await pause(actions);
      const fault = faults.transactions.shift();
      if (fault === 'Conflict') throw canceled(['TransactionConflict']);
      if (fault === 'BeforeCommit') throw new Error('Simulated pre-commit failure');
      if (actions.length > 100) throw new Error('Transaction exceeds AWS action limit');
      const targets = actions.map(action => action.table + keyFor(action.table, action.key || action.item));
      if (new Set(targets).size !== targets.length) throw new Error('Duplicate transaction target');
      const operations = actions.map(prepare);
      if (operations.some(entry => !entry)) throw canceled(operations.map(entry => entry ? 'None' : 'ConditionalCheckFailed'));
      for (const operation of operations) operation();
      changes.push(actions);
      if (fault === 'AfterCommit') throw new Error('Simulated lost commit response');
    }
  };
}

module.exports = { memory, names: Object.fromEntries(Object.keys(keys).map(name => [name, name])) };
