import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DashboardFeed } from '../dist/feed.js';

function harness(t) {
  const sockets = [], requests = [], seen = [];
  const nodes = { 'ws-status': {}, 'hft-refresh-status': {} };
  const state = { now: 1_000_000, reloads: 0 };
  t.mock.method(Date, 'now', () => state.now);
  class Socket {
    readyState = 0;
    constructor(url) {
      assert.equal(url, 'wss://desk.test/ws');
      sockets.push(this);
    }
    open() { this.readyState = 1; this.onopen(); }
    close() { this.readyState = 3; this.onclose(); }
    push(value) { this.onmessage({ data: JSON.stringify(value) }); }
  }
  const mocks = {
    WebSocket: Socket,
    document: { getElementById: key => nodes[key] },
    window: { location: { host: 'desk.test', protocol: 'https:', reload: () => ++state.reloads } },
    fetch: (url, options) => new Promise(resolve => requests.push({ url, options, resolve })),
  };
  for (const [key, value] of Object.entries(mocks)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, key, original);
      else delete globalThis[key];
    });
  }
  const feed = new DashboardFeed(summary => seen.push(summary.total_equity_usd));
  return { feed, sockets, requests, seen, state, nodes };
}
const data = total => ({ balances: {}, total_equity_usd: total });

test('a quiet socket gets a fresh HTTP check and a stalled connection is replaced', async t => {
  const { feed, sockets, requests, seen, state } = harness(t);
  const initial = feed.tick();
  sockets[0].open();
  sockets[0].push(data(50000));
  assert.equal(requests[0].url, '/api/v5/status');
  assert.equal(requests[0].options.credentials, 'same-origin');
  assert.equal(requests[0].options.cache, 'no-store');
  requests[0].resolve(Response.json(data(1)));
  await initial;
  assert.deepEqual(seen, [50000]);
  state.now += 9999;
  await feed.tick();
  assert.equal(requests.length, 1);
  state.now += 1;
  const quiet = feed.tick();
  requests[1].resolve(Response.json(data(50001)));
  await quiet;
  assert.deepEqual(seen, [50000, 50001]);
  assert.equal(sockets[0].readyState, 1);
  state.now += 20000;
  const stalled = feed.tick();
  assert.equal(sockets[0].readyState, 3);
  requests[2].resolve(Response.json(data(50002)));
  await stalled;
  state.now += 2000;
  const reconnected = feed.tick();
  sockets[1].open();
  sockets[1].push(data(50003));
  sockets[0].push(data(5));
  requests[3].resolve(new Response(null, { status: 503 }));
  await reconnected;
  assert.deepEqual(seen, [50000, 50001, 50002, 50003]);
});

test('bad frames and HTTP error bodies leave the last good balance visible', async t => {
  const { feed, sockets, requests, seen, nodes, state } = harness(t);
  const initial = feed.tick();
  sockets[0].open();
  sockets[0].push(data(51234));
  sockets[0].push({ error: 'Snapshot unavailable' });
  assert.equal(sockets[0].readyState, 3);
  requests[0].resolve(Response.json(data(0)));
  await initial;
  const missing = feed.tick();
  await feed.tick();
  assert.equal(requests.length, 2);
  requests[1].resolve(Response.json({ error: 'Invalid state' }));
  await missing;
  assert.match(nodes['hft-refresh-status'].textContent, /last snapshot/);
  assert.deepEqual(seen, [51234]);
  const expired = feed.tick();
  requests[2].resolve(new Response(null, { status: 401 }));
  await expired;
  assert.equal(state.reloads, 1);
});
