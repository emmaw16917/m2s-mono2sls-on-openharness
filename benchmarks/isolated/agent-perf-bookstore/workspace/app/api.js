'use strict';

const { randomUUID } = require('node:crypto');
const catalog = require('./catalog.json');
const { authenticate } = require('./auth');
const { request, jsonResponse, notFound, preflight, decodeParameter } = require('./http');

const byId = new Map(catalog.map(book => [book.id, book]));
const searchIndex = catalog.map(book => ({
  book, terms: [book.name, book.author, book.category].map(term => term.toLowerCase())
}));
const protectedRoute = /^\/api\/(?:books|cart|orders|bestsellers|search)(?:\/|$)/i;

function createApi({ store, tokens, passwords, devMode = false, now = Date.now, development = false }) {
  const ok = result => [200, result];
  const error = (status, message) => [status, { error: message }];
  const registrationExists = () => error(409, 'User with this email already exists');
  const badLogin = () => error(401, 'Invalid email or password');
  const missingCredentials = () => error(400, 'Email and password are required');
  const session = ({ userId, email, name }, message) => ({
    message, user: { userId, email, name },
    accessToken: tokens.access({ userId, email }), refreshToken: tokens.refresh({ userId })
  });

  const routes = [
    ['POST', /^\/api\/auth\/register\/?$/i, async ({ body }) => {
      const { email, password, name } = body;
      if (!email || !password) return missingCredentials();
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) return error(400, 'Invalid email format');
      if (password.length < 6) return error(400, 'Password must be at least 6 characters long');
      if (await store.findByEmail(email)) return registrationExists();
      const hash = await passwords.hash(password);
      const user = {
        userId: randomUUID(), email, password: hash, name: name || email.split('@')[0],
        createdAt: now(), updatedAt: now()
      };
      return (await store.register(user)) ? [201, session(user, 'User registered successfully')] : registrationExists();
    }],
    ['POST', /^\/api\/auth\/login\/?$/i, async ({ body }) => {
      const { email, password } = body;
      if (!email || !password) return missingCredentials();
      const user = await store.findByEmail(email);
      if (!user || !(await passwords.verify(password, user.password))) return badLogin();
      return ok(session(user, 'Login successful'));
    }],
    ['POST', /^\/api\/auth\/refresh\/?$/i, async ({ body }) => {
      const { refreshToken } = body;
      if (!refreshToken) return error(400, 'Refresh token is required');
      const payload = tokens.verifyRefresh(refreshToken);
      if (!payload) return error(401, 'Invalid or expired refresh token');
      const user = await store.findUser(payload.userId);
      if (!user) return error(401, 'User not found');
      return ok({ accessToken: tokens.access({ userId: user.userId, email: user.email }) });
    }],
    ['GET', /^\/api\/auth\/me\/?$/i, async ({ customerId }) => {
      if (!customerId || customerId === 'default-customer-id') return error(401, 'Authentication required');
      const profile = await store.findUser(customerId);
      if (!profile) return error(404, 'User not found');
      const { password, ...user } = profile;
      return ok({ user });
    }, true],
    ['GET', /^\/api\/books\/?$/i, ({ query }) => {
      if (!query.category) return ok(catalog);
      if (typeof query.category !== 'string') throw new Error('Condition parameter type does not match schema type');
      return ok(catalog.filter(book => book.category === query.category));
    }],
    ['GET', /^\/api\/books\/([^/]+)\/?$/i, ({ param }) => {
      const book = byId.get(param);
      return book ? ok(book) : error(404, 'Book not found');
    }],
    ['GET', /^\/api\/cart\/?$/i, async ({ customerId }) => ok(await store.listCart(customerId))],
    ['GET', /^\/api\/cart\/([^/]+)\/?$/i, async ({ customerId, param }) => {
      const item = await store.getCart(customerId, param);
      return item ? ok(item) : error(404, 'Item not found in cart');
    }],
    ['POST', /^\/api\/cart\/?$/i, async ({ customerId, body }) => {
      const { bookId, quantity, price } = body;
      if (!bookId || !quantity || !price) return error(400, 'Missing required fields: bookId, quantity, price');
      await store.putCart(customerId, bookId, { quantity, price });
      return ok({ message: 'Item added to cart successfully' });
    }],
    ['PUT', /^\/api\/cart\/?$/i, async ({ customerId, body }) => {
      const { bookId, quantity } = body;
      if (!bookId || !quantity) return error(400, 'Missing required fields: bookId, quantity');
      await store.updateCart(customerId, bookId, quantity);
      return ok({ message: 'Cart updated successfully' });
    }],
    ['DELETE', /^\/api\/cart\/?$/i, async ({ customerId, body }) => {
      if (!body.bookId) return error(400, 'Missing required field: bookId');
      await store.removeCart(customerId, body.bookId);
      return ok({ message: 'Item removed from cart successfully' });
    }],
    ['GET', /^\/api\/orders\/?$/i, async ({ customerId }) => ok(await store.listOrders(customerId))],
    ['POST', /^\/api\/orders\/?$/i, async ({ customerId, body, deadline }) => {
      const { books } = body;
      if (!Array.isArray(books) || !books.length) return error(400, 'Missing or invalid books array');
      const orderId = await store.checkout(customerId, books, deadline);
      return ok({ message: 'Order created successfully', orderId });
    }],
    ['GET', /^\/api\/bestsellers\/?$/i, async () => {
      try {
        return ok(await store.bestsellers());
      } catch (failure) {
        console.error('Bestseller read failed', { name: failure.name, message: failure.message });
        return ok([]);
      }
    }],
    ['GET', /^\/api\/search\/?$/i, ({ query: { q: query } }) => {
      if (!query) return error(400, 'Missing required query parameter: q');
      const keyword = query.toLowerCase();
      const hits = searchIndex.filter(({ terms }) => terms.some(term => term.includes(keyword)))
        .map(({ book }) => ({ _source: book }));
      return ok({ total: hits.length, hits });
    }]
  ];

  return async function handle(event, context) {
    const req = request(event);
    if (req.method === 'OPTIONS') return preflight(req);
    try {
      const body = req.body();
      const method = req.method === 'HEAD' ? 'GET' : req.method;
      const route = routes.find(([verb, pattern]) => verb === method && pattern.test(req.path));
      let customerId;
      if (route?.[3] || protectedRoute.test(req.path)) {
        const identity = authenticate(req.headers, tokens, devMode);
        if (identity.error) return jsonResponse(req, ...error(401, identity.error));
        customerId = identity.customerId;
      }
      if (!route) return notFound(req);
      const [, pattern, action] = route;
      const captured = pattern.exec(req.path)[1];
      const param = captured && decodeParameter(captured);
      const deadline = context && now() + Math.max(0, context.getRemainingTimeInMillis() - 1000);
      return jsonResponse(req, ...await action({ body, query: req.query, customerId, param, deadline }));
    } catch (failure) {
      if (!failure.status) console.error('Bookstore request failed', {
        requestId: event.requestContext.requestId, name: failure.name, message: failure.message
      });
      return jsonResponse(req, failure.status || 500, {
        error: failure.message || 'Internal Server Error',
        ...(development ? { stack: failure.stack } : {})
      });
    }
  };
}

module.exports = { createApi };
