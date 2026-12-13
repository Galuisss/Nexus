import assert from 'node:assert/strict';
import { test } from 'node:test';
import * as throughput from '../src/nexus/static/throughput.js';

test('live TPS measures over recent output window and drops after pause', () => {
  const item = { type: 'agentMessage', _active: true };
  const turn = { items: [item] };

  throughput.recordDelta(item, 'a'.repeat(400), 1000);
  assert.equal(throughput.live(turn, 1200), null);

  throughput.recordDelta(item, 'b'.repeat(400), 2000);
  const active = throughput.live(turn, 2500);
  assert.ok(active && active.estimated);
  // 100 tokens over 1000ms => 100 TPS (window anchored at last delta, not wall clock)
  assert.equal(Math.round(active.tps), 100);

  // Hidden reasoning pause longer than 3000ms clears live TPS.
  assert.equal(throughput.live(turn, 5000), null);
});

test('average TPS combines native and estimated active measurements', () => {
  const estimatedItem = { type: 'agentMessage', text: 'hello', _active: true };
  throughput.recordDelta(estimatedItem, 'x'.repeat(200), 1000);
  throughput.recordDelta(estimatedItem, 'y'.repeat(200), 2000);

  const nativeItem = {
    type: 'agentMessage',
    text: 'done',
    nexusTps: { tokens: 200, durationMs: 1000 },
  };
  const metric = throughput.average({ items: [estimatedItem, nativeItem] });
  assert.ok(metric);
  assert.equal(metric.estimated, true);
  // (100 estimated + 200 native) tokens / 2000ms = 150 TPS
  assert.equal(Math.round(metric.tps), 150);
  assert.equal(throughput.format(metric), '≈ 150.0 TPS');
});

test('average TPS falls back to turn-level step throughput when deltas are buffered', () => {
  const turn = {
    nexusTps: { tokens: 600, durationMs: 10000 },
    items: [{ type: 'agentMessage', text: 'buffered reply', nexusTps: null }],
  };
  assert.equal(throughput.enabled({ summary: 'auto' }, turn), true);
  const metric = throughput.average(turn);
  assert.deepEqual(metric, { tps: 60, estimated: false });
  assert.equal(throughput.format(metric), '60.0 TPS');
});
