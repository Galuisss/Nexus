import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';

const source = readFileSync(process.env.NEXUS_API_SOURCE || 'src/nexus/static/api.js', 'utf8')
  .replace("import { errorText } from './feedback.js';", 'const errorText = value => value.message;')
  .replaceAll('export ', '');

function client() {
  let now = 0, fail = false, pending;
  const timers = new Map(), sources = [], states = [], received = [], requests = [];
  let sequence = 0;
  class EventSource {
    static OPEN = 1;
    static CLOSED = 2;
    constructor(url) { this.url = url; this.readyState = 1; this.handlers = {}; sources.push(this); }
    addEventListener(type, listener) { this.handlers[type] = listener; }
    close() { this.closed = true; this.readyState = 2; }
    event(type, payload) { this.handlers[type]?.({ data: JSON.stringify(payload) }); }
  }
  const context = {
    URLSearchParams, AbortSignal, FormData, TypeError, queueMicrotask,
    performance: { now: () => now }, console: { info() {} }, EventSource,
    setTimeout: (callback, delay) => { const id = ++sequence; timers.set(id, { callback, due: now + delay }); return id; },
    clearTimeout: id => timers.delete(id),
    fetch: async (url) => {
      requests.push(url);
      if (url !== '/api/config') return {};
      if (pending) return pending;
      if (fail) { now += 5000; throw new TypeError('timeout'); }
      return { ok: true, status: 200, json: async () => ({}) };
    },
  };
  const open = vm.runInNewContext(`${source}\nopenEvents`, context);
  const events = open(event => received.push(event), online => states.push(online));
  sources[0].onopen();
  return {
    events, sources, states, received, requests, timers,
    time(value) { now = value; }, fail() { fail = true; },
    defer(promise) { pending = promise; },
    async poll(time) {
      now = time;
      const [id, timer] = [...timers.entries()].sort((a, b) => a[1].due - b[1].due)[0];
      timers.delete(id);
      await timer.callback();
    },
  };
}

test('one failed heartbeat preserves an open stream and its online state', async () => {
  const c = client();
  c.fail();
  await c.poll(20_000);
  assert.equal(c.sources[0].closed, undefined);
  assert.deepEqual(c.states, [true]);
  c.sources[0].event('nexus', { id: 7, epoch: 'a', method: 'update' });
  assert.equal(c.received.length, 1);
  c.events.close();
});

test('heartbeats keep an idle stream alive without extra HTTP probes', async () => {
  const c = client();
  for (const time of [10_000, 20_000, 30_000, 40_000]) {
    c.time(time - 1000);
    c.sources[0].event('heartbeat', {});
    await c.poll(time);
  }
  assert.deepEqual(c.states, [true]);
  assert.deepEqual(c.requests, []);
  c.events.close();
});

test('a transient stream error recovers without flashing offline', () => {
  const c = client();
  c.sources[0].onerror();
  c.time(3000);
  c.sources[0].onopen();
  assert.deepEqual(c.states, [true]);
  c.events.close();
});

test('sustained loss reports offline and stream activity reports recovery', async () => {
  const c = client();
  c.fail();
  c.sources[0].readyState = 0;
  c.sources[0].onerror();
  await c.poll(10_000);
  assert.deepEqual(c.states, [true]);
  await c.poll(25_000);
  assert.deepEqual(c.states, [true, false]);
  assert.equal(c.sources[0].closed, undefined);
  c.time(31_000);
  c.sources[0].onopen();
  assert.deepEqual(c.states, [true, false, true]);
  c.events.close();
});

test('a permanently closed or stalled stream reconnects with its cursor', async () => {
  for (const state of [1, 2]) {
    const c = client();
    c.sources[0].event('nexus', { id: 37, epoch: 'epoch', method: 'update' });
    c.sources[0].readyState = state;
    await c.poll(30_000);
    assert.equal(c.sources.length, 2);
    assert.equal(new URL(c.sources[1].url, 'https://nexus.test').searchParams.get('after'), '37');
    assert.equal(new URL(c.sources[1].url, 'https://nexus.test').searchParams.get('epoch'), 'epoch');
    c.sources[0].event('nexus', { id: 38, epoch: 'epoch', method: 'old' });
    assert.equal(c.received.length, 1);
    assert.deepEqual(c.states, [true]);
    c.events.close();
  }
});

test('closing a client while its probe is pending leaves no timer or offline notification', async () => {
  const c = client();
  let reject;
  c.defer(new Promise((_, fail) => { reject = fail; }));
  const polling = c.poll(20_000);
  c.events.close();
  reject(new TypeError('closed'));
  await polling;
  assert.deepEqual(c.states, [true]);
  assert.equal(c.timers.size, 0);
});

test('view changes coalesce and preserve the consumed event cursor', async () => {
  const c = client();
  c.sources[0].event('nexus', { id: 9, epoch: 'epoch', method: 'update' });
  c.events.setViews([{ machineId: 'local', threadId: 'a' }]);
  c.events.setViews([{ machineId: 'local', threadId: 'b' }]);
  await Promise.resolve();
  assert.equal(c.sources.length, 2);
  const params = new URL(c.sources[1].url, 'https://nexus.test').searchParams;
  assert.equal(params.get('view'), 'local/b');
  assert.equal(params.get('after'), '9');
  c.events.close();
});
