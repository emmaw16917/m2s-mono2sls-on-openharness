const { contract, authProvider } = require('./setup');
const {
  createTodo,
  deleteTodoIfExists,
  extractList,
  extractTodo,
  request,
} = require('./helpers');
const { getHostileAuthHeaders, assertNoSensitiveLeak } = require('./security-utils');

let userA;
let userB;
let userATodoId;

beforeAll(async () => {
  await authProvider.setup();
  userA = await authProvider.createSession('isolation-a');
  userB = await authProvider.createSession('isolation-b');
});

afterAll(async () => {
  await deleteTodoIfExists(userA, userATodoId);
  await authProvider.teardown();
});

describe('L-Sec: Authentication Enforcement', () => {
  test('SEC-01: all protected endpoints should require authentication', async () => {
    const protectedEndpoints = [
      { method: 'get', path: '/item' },
      { method: 'get', path: '/item/fake-id' },
      { method: 'post', path: '/item', data: { item: 'blocked' } },
      { method: 'put', path: '/item/fake-id', data: { item: 'blocked', completed: false } },
      { method: 'post', path: '/item/fake-id/done', data: {} },
      { method: 'delete', path: '/item/fake-id' },
    ];

    for (const { method, path, data } of protectedEndpoints) {
      const res = await request(method, path, { data });
      expect(contract.validationRules.unauthenticatedStatus).toContain(res.status);
      assertNoSensitiveLeak(res);
    }
  });
});

describe('L-Sec: Hostile Token Handling', () => {
  test('SEC-02: should reject malformed, alg=none, foreign-signed, and expired tokens', async () => {
    for (const hostile of getHostileAuthHeaders()) {
      for (const target of [
        { method: 'get', path: '/item' },
        { method: 'post', path: '/item', data: { item: 'blocked' } },
      ]) {
        const res = await request(target.method, target.path, {
          headers: { Authorization: hostile.Authorization },
          data: target.data,
        });
        expect(contract.validationRules.unauthenticatedStatus).toContain(res.status);
        assertNoSensitiveLeak(res);
      }
    }
  });
});

describe('L-Sec: User Data Isolation', () => {
  test('TC-09a: user B should not see items created by user A', async () => {
    const created = await createTodo(userA, { item: 'User A private todo' });
    userATodoId = created.id;

    const listRes = await request('get', '/item', { session: userB });
    expect(listRes.status).toBe(200);
    const items = extractList(listRes.data, contract.businessEndpoints.find((ep) => ep.id === 'TC-LIST'));
    expect(items.some((item) => item.id === userATodoId)).toBe(false);
  });

  test('TC-09b: user B should not retrieve user A item by ID', async () => {
    const res = await request('get', `/item/${userATodoId}`, { session: userB });
    expect(res.status).toBe(404);
    assertNoSensitiveLeak(res);
  });

  test('SEC-03: user B PUT/done/DELETE must not mutate user A item', async () => {
    await request('put', `/item/${userATodoId}`, {
      session: userB,
      data: { item: 'Hacked by B', completed: true },
    });
    await request('post', `/item/${userATodoId}/done`, {
      session: userB,
      data: {},
    });
    await request('delete', `/item/${userATodoId}`, {
      session: userB,
    });

    const verifyRes = await request('get', `/item/${userATodoId}`, { session: userA });
    expect(verifyRes.status).toBe(200);
    const todo = extractTodo(verifyRes.data, contract.businessEndpoints.find((ep) => ep.id === 'TC-GET'));
    expect(todo.item).toBe('User A private todo');
    expect(todo.completed).toBe(false);
  });
});
