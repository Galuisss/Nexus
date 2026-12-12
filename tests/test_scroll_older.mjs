import assert from 'node:assert/strict';
import { test } from 'node:test';
import { bindScrollTopLoad } from '../src/nexus/static/scroll-older.js';

function fakeScroller({ scrollTop = 400, scrollHeight = 2000, clientHeight = 600 } = {}) {
  const listeners = new Map();
  return {
    scrollTop,
    scrollHeight,
    clientHeight,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    emit(type, event = {}) {
      for (const fn of listeners.get(type) || []) fn(event);
    },
  };
}

const flush = () => new Promise(resolve => setTimeout(resolve, 0));

test('scroll moving up into top threshold triggers load, downward scroll does not', async () => {
  const scroller = fakeScroller({ scrollTop: 400 });
  let clock = 1000;
  let calls = 0;
  const loader = bindScrollTopLoad(scroller, {
    canLoad: () => true,
    load: async () => {
      calls += 1;
      scroller.scrollHeight += 1000;
      scroller.scrollTop += 1000;
    },
    now: () => clock,
  });

  // Scrolling down from 400 -> 500 does not trigger.
  scroller.scrollTop = 500;
  scroller.emit('scroll');
  await flush();
  assert.equal(calls, 0);

  // Scrolling up into threshold (500 -> 80) triggers once and preserves synced top.
  scroller.scrollTop = 80;
  scroller.emit('scroll');
  await flush();
  assert.equal(calls, 1);
  assert.equal(scroller.scrollTop, 1080);

  // Moving down within threshold (0 -> 60) does not trigger.
  scroller.scrollTop = 0;
  loader.reset();
  clock += 500;
  scroller.scrollTop = 60;
  scroller.emit('scroll');
  await flush();
  assert.equal(calls, 1);
  loader.destroy();
});

test('wheel up at top triggers load even without overflow, respects in-flight and cooldown', async () => {
  const scroller = fakeScroller({ scrollTop: 0, scrollHeight: 400, clientHeight: 400 });
  let clock = 2000;
  let calls = 0;
  let resolveLoad;
  const loader = bindScrollTopLoad(scroller, {
    canLoad: () => true,
    load: () => {
      calls += 1;
      return new Promise(resolve => { resolveLoad = resolve; });
    },
    cooldownMs: 200,
    now: () => clock,
  });

  // Downward wheel does nothing.
  scroller.emit('wheel', { deltaY: 40 });
  assert.equal(calls, 0);

  // Upward wheel starts load; repeated wheel while in-flight is deduplicated.
  scroller.emit('wheel', { deltaY: -40 });
  scroller.emit('wheel', { deltaY: -40 });
  await flush();
  assert.equal(calls, 1);

  // Finish load; immediate wheel during cooldown is ignored.
  resolveLoad();
  await flush();
  scroller.emit('wheel', { deltaY: -40 });
  await flush();
  assert.equal(calls, 1);

  // After cooldown, another upward wheel triggers the next page.
  clock += 250;
  scroller.emit('wheel', { deltaY: -40 });
  await flush();
  assert.equal(calls, 2);
  resolveLoad();
  await flush();
  loader.destroy();
});

test('touch pull-down at top triggers once per gesture and errors apply error cooldown', async () => {
  const scroller = fakeScroller({ scrollTop: 0, scrollHeight: 1000, clientHeight: 600 });
  let clock = 3000;
  let calls = 0;
  const errors = [];
  const loader = bindScrollTopLoad(scroller, {
    canLoad: () => true,
    load: async () => {
      calls += 1;
      throw new Error('boom');
    },
    onError: error => errors.push(error.message),
    errorCooldownMs: 1500,
    now: () => clock,
  });

  // Upward finger drag (scrolling down) does not trigger.
  scroller.emit('touchstart', { touches: [{ clientY: 200 }] });
  scroller.emit('touchmove', { touches: [{ clientY: 140 }] });
  scroller.emit('touchend');
  await flush();
  assert.equal(calls, 0);

  // Downward finger drag (pulling top toward older messages) triggers once per gesture.
  scroller.emit('touchstart', { touches: [{ clientY: 100 }] });
  scroller.emit('touchmove', { touches: [{ clientY: 140 }] });
  scroller.emit('touchmove', { touches: [{ clientY: 180 }] });
  scroller.emit('touchend');
  await flush();
  assert.equal(calls, 1);
  assert.deepEqual(errors, ['boom']);

  // Still inside error cooldown at +500ms.
  clock += 500;
  scroller.emit('wheel', { deltaY: -30 });
  await flush();
  assert.equal(calls, 1);

  // Allowed again after error cooldown.
  clock += 1100;
  scroller.emit('wheel', { deltaY: -30 });
  await flush();
  assert.equal(calls, 2);
  loader.destroy();
});
