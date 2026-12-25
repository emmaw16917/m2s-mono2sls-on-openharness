'use strict';

const { randomUUID } = require('node:crypto');

function value(input) {
  if (input === null) return { NULL: true };
  if (typeof input === 'string') return { S: input };
  if (typeof input === 'boolean') return { BOOL: input };
  if (typeof input === 'number' && Number.isFinite(input)) return { N: String(input) };
  if (Array.isArray(input)) return { L: input.map(value) };
  if (input && typeof input === 'object') return { M: item(input) };
  throw new TypeError('Unsupported DynamoDB attribute value');
}

function item(input) {
  return Object.fromEntries(Object.entries(input)
    .filter(([, field]) => field !== undefined)
    .map(([key, field]) => [key, value(field)]));
}

function fromValue(input) {
  if ('S' in input) return input.S;
  if ('N' in input) return Number(input.N);
  if ('BOOL' in input) return input.BOOL;
  if ('NULL' in input) return null;
  if ('L' in input) return input.L.map(fromValue);
  if ('M' in input) return fromItem(input.M);
  throw new TypeError('Unexpected DynamoDB attribute type');
}

function fromItem(input) {
  return Object.fromEntries(Object.entries(input).map(([key, field]) => [key, fromValue(field)]));
}

function expressions() {
  const names = {};
  const values = {};
  return {
    name(field) {
      const token = '#n' + Object.keys(names).length;
      names[token] = field;
      return token;
    },
    value(field) {
      const token = ':v' + Object.keys(values).length;
      values[token] = value(field);
      return token;
    },
    parameters() {
      return {
        ...(Object.keys(names).length ? { ExpressionAttributeNames: names } : {}),
        ...(Object.keys(values).length ? { ExpressionAttributeValues: values } : {})
      };
    }
  };
}

function commandFor(action) {
  const tokens = expressions();
  const params = { TableName: action.table };
  if (action.type === 'Put') params.Item = item(action.item);
  else params.Key = item(action.key);
  if (action.absent) params.ConditionExpression = 'attribute_not_exists(' + tokens.name(action.absent) + ')';
  if (action.match) {
    params.ConditionExpression = Object.entries(action.match)
      .map(([field, expected]) => tokens.name(field) + ' = ' + tokens.value(expected))
      .join(' AND ');
  }
  if (action.type === 'Update') {
    const changes = [];
    if (action.set) {
      changes.push('SET ' + Object.entries(action.set)
        .map(([field, next]) => tokens.name(field) + ' = ' + tokens.value(next)).join(', '));
    }
    if (action.remove) changes.push('REMOVE ' + action.remove.map(tokens.name).join(', '));
    if (action.add) {
      changes.push('ADD ' + Object.entries(action.add)
        .map(([field, delta]) => tokens.name(field) + ' ' + tokens.value(delta)).join(', '));
    }
    params.UpdateExpression = changes.join(' ');
  }
  return { ...params, ...tokens.parameters() };
}

function createDynamo() {
  const sdk = require('@aws-sdk/client-dynamodb');
  const client = new sdk.DynamoDBClient({ maxAttempts: 4 });
  const send = (operation, parameters) => client.send(new sdk[operation + 'Command'](parameters));
  return {
    async get(table, key) {
      const result = await send('GetItem', { TableName: table, Key: item(key), ConsistentRead: true });
      return result.Item && fromItem(result.Item);
    },
    async query(table, key, options = {}) {
      const tokens = expressions();
      let condition = Object.entries(key)
        .map(([field, expected]) => tokens.name(field) + ' = ' + tokens.value(expected)).join(' AND ');
      if (options.due) condition += ' AND ' + tokens.name('dueAt') + ' <= ' + tokens.value(options.due);
      const result = await send('Query', {
        TableName: table, IndexName: options.index, ConsistentRead: !options.index,
        KeyConditionExpression: condition, ...tokens.parameters(),
        ExclusiveStartKey: options.cursor, Limit: options.limit
      });
      return { items: (result.Items || []).map(fromItem), cursor: result.LastEvaluatedKey };
    },
    async scan(table, cursor) {
      const result = await send('Scan', { TableName: table, ExclusiveStartKey: cursor });
      return { items: (result.Items || []).map(fromItem), cursor: result.LastEvaluatedKey };
    },
    write(action) {
      return send(action.type + 'Item', commandFor(action));
    },
    transact(actions) {
      return send('TransactWriteItems', {
        ClientRequestToken: randomUUID(),
        TransactItems: actions.map(action => ({ [action.type]: commandFor(action) }))
      });
    }
  };
}

module.exports = { createDynamo, commandFor, fromItem };
