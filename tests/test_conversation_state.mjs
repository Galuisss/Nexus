import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mergeSnapshotTurns, mergeTurn } from '../src/nexus/static/conversation-state.js';

test('mergeTurn keeps earlier items before and newer live items after a partial tail snapshot', () => {
  const existing = {
    id: 'turn-1',
    status: 'inProgress',
    partial: true,
    items: [
      { id: 'older-1', type: 'commandExecution', status: 'completed' },
      { id: 't1', type: 'commandExecution', status: 'completed' },
      { id: 't2', type: 'commandExecution', status: 'completed' },
      { id: 'final-msg', type: 'agentMessage', text: 'Done!', _active: true },
    ],
  };
  const snapshot = {
    id: 'turn-1',
    status: 'inProgress',
    partial: true,
    itemsView: 'full',
    items: [
      { id: 't1', type: 'commandExecution', status: 'completed' },
      { id: 't2', type: 'commandExecution', status: 'completed' },
    ],
  };
  const merged = mergeTurn(existing, snapshot);
  assert.deepEqual(
    merged.items.map(item => item.id),
    ['older-1', 't1', 't2', 'final-msg'],
  );
});

test('mergeTurn does not place final output above older process output when overlapping only via a long-running command', () => {
  const existing = {
    id: 'turn-3',
    status: 'inProgress',
    partial: true,
    items: [
      { id: 'old-457', type: 'commandExecution', status: 'completed', completedAtMs: 1000 },
      { id: 'long-exec', type: 'commandExecution', status: 'inProgress', _active: true, startedAtMs: 900 },
      { id: 'process-458', type: 'agentMessage', phase: 'commentary', text: 'Progress 1', completedAtMs: 1100 },
      { id: 'process-459', type: 'commandExecution', status: 'completed', completedAtMs: 1200 },
    ],
  };
  const snapshot = {
    id: 'turn-3',
    status: 'completed',
    partial: true,
    itemsView: 'full',
    items: [
      { id: 'tail-918', type: 'reasoning', completedAtMs: 5000 },
      { id: 'long-exec', type: 'commandExecution', status: 'completed', startedAtMs: 900, completedAtMs: 5500 },
      { id: 'tail-1016', type: 'commandExecution', status: 'completed', completedAtMs: 5600 },
      { id: 'final-1017', type: 'agentMessage', phase: 'final_answer', text: 'Final answer', completedAtMs: 5700 },
    ],
  };
  const merged = mergeTurn(existing, snapshot);
  assert.equal(merged.partial, true);
  assert.deepEqual(
    merged.items.map(item => item.id),
    ['tail-918', 'long-exec', 'tail-1016', 'final-1017'],
  );
});

test('mergeTurn resets discontinuous long-running overlap even while turn is inProgress and long-running item is window start', () => {
  const existing = {
    id: 'turn-3',
    status: 'inProgress',
    partial: true,
    items: [
      { id: 'old-457', type: 'commandExecution', status: 'completed', completedAtMs: 1000 },
      { id: 'long-exec', type: 'commandExecution', status: 'inProgress', _active: true, startedAtMs: 900 },
      { id: 'process-458', type: 'agentMessage', phase: 'commentary', text: 'Progress 1', completedAtMs: 1100 },
    ],
  };
  const snapshot = {
    id: 'turn-3',
    status: 'inProgress',
    partial: true,
    itemsView: 'full',
    items: [
      { id: 'long-exec', type: 'commandExecution', status: 'completed', startedAtMs: 900, completedAtMs: 5500 },
      { id: 'tail-919', type: 'agentMessage', phase: 'commentary', text: 'Later progress', completedAtMs: 5600 },
    ],
  };
  const merged = mergeTurn(existing, snapshot);
  assert.deepEqual(
    merged.items.map(item => item.id),
    ['long-exec', 'tail-919'],
  );
  assert.equal(merged.items[0]._active, false);
});

test('mergeTurn self-heals stale completed items trailing after final output on completed partial snapshot', () => {
  const existing = {
    id: 'turn-3',
    status: 'completed',
    partial: true,
    items: [
      { id: 'old-457', type: 'commandExecution', status: 'completed' },
      { id: 'tail-918', type: 'commandExecution', status: 'completed' },
      { id: 'final-1017', type: 'agentMessage', phase: 'final_answer', text: 'Final answer' },
      { id: 'stale-458', type: 'agentMessage', phase: 'commentary', text: 'Old progress' },
    ],
  };
  const snapshot = {
    id: 'turn-3',
    status: 'completed',
    partial: true,
    itemsView: 'full',
    items: [
      { id: 'tail-918', type: 'commandExecution', status: 'completed' },
      { id: 'final-1017', type: 'agentMessage', phase: 'final_answer', text: 'Final answer' },
    ],
  };
  const merged = mergeTurn(existing, snapshot);
  assert.deepEqual(
    merged.items.map(item => item.id),
    ['tail-918', 'final-1017'],
  );
});

test('mergeTurn preserves history between a long-running command start and a contiguous partial window', () => {
  const existing = {
    id: 'turn-3',
    status: 'inProgress',
    partial: false,
    items: [
      { id: 'early-1', type: 'commandExecution', status: 'completed' },
      { id: 'long-exec', type: 'commandExecution', status: 'inProgress', _active: true },
      { id: 'mid-1', type: 'agentMessage', phase: 'commentary', text: 'Mid progress' },
      { id: 'tail-1', type: 'commandExecution', status: 'completed' },
      { id: 'active-mid', type: 'commandExecution', status: 'inProgress', _active: true },
      { id: 'tail-2', type: 'commandExecution', status: 'completed' },
    ],
  };
  const snapshot = {
    id: 'turn-3',
    status: 'inProgress',
    partial: true,
    itemsView: 'full',
    items: [
      { id: 'tail-1', type: 'commandExecution', status: 'completed' },
      { id: 'long-exec', type: 'commandExecution', status: 'completed' },
      { id: 'tail-2', type: 'commandExecution', status: 'completed' },
    ],
  };
  const merged = mergeTurn(existing, snapshot);
  assert.equal(merged.partial, false);
  assert.deepEqual(
    merged.items.map(item => item.id),
    ['early-1', 'mid-1', 'tail-1', 'long-exec', 'active-mid', 'tail-2'],
  );
  assert.equal(merged.items.find(item => item.id === 'long-exec')._active, false);
});

test('mergeSnapshotTurns resets earlier turns and cursor on a discontinuous partial tail jump', () => {
  const existingTurns = [
    { id: 'turn-1', status: 'completed', items: [{ id: 'u1', type: 'userMessage' }] },
    {
      id: 'turn-2',
      status: 'inProgress',
      partial: false,
      items: [
        { id: 't2-1', type: 'commandExecution', status: 'completed' },
        { id: 'long-exec', type: 'commandExecution', status: 'inProgress', _active: true },
        { id: 't2-2', type: 'agentMessage', phase: 'commentary', text: 'Early progress' },
      ],
    },
  ];
  const snapshotDataDesc = [
    {
      id: 'turn-2',
      status: 'completed',
      partial: true,
      itemsView: 'full',
      items: [
        { id: 't2-918', type: 'commandExecution', status: 'completed' },
        { id: 'long-exec', type: 'commandExecution', status: 'completed' },
        { id: 't2-final', type: 'agentMessage', phase: 'final_answer', text: 'Final' },
      ],
    },
  ];
  const { turns, nextCursor } = mergeSnapshotTurns(existingTurns, snapshotDataDesc, null, 'items:before-918');
  assert.deepEqual(turns.map(turn => turn.id), ['turn-2']);
  assert.deepEqual(turns[0].items.map(item => item.id), ['t2-918', 'long-exec', 't2-final']);
  assert.equal(turns[0].partial, true);
  assert.equal(nextCursor, 'items:before-918');
});

test('mergeSnapshotTurns preserves existing cursor when a partial tail refresh is contiguous with loaded older items', () => {
  const existingTurns = [
    {
      id: 'turn-2',
      status: 'completed',
      partial: true,
      items: [
        { id: 't2-818', type: 'commandExecution', status: 'completed' },
        { id: 't2-918', type: 'commandExecution', status: 'completed' },
        { id: 't2-final', type: 'agentMessage', phase: 'final_answer', text: 'Final' },
      ],
    },
  ];
  const snapshotDataDesc = [
    {
      id: 'turn-2',
      status: 'completed',
      partial: true,
      itemsView: 'full',
      items: [
        { id: 't2-918', type: 'commandExecution', status: 'completed' },
        { id: 't2-final', type: 'agentMessage', phase: 'final_answer', text: 'Final' },
      ],
    },
  ];
  const { turns, nextCursor } = mergeSnapshotTurns(
    existingTurns,
    snapshotDataDesc,
    'items:before-818',
    'items:before-918',
  );
  assert.deepEqual(turns[0].items.map(item => item.id), ['t2-818', 't2-918', 't2-final']);
  assert.equal(nextCursor, 'items:before-818');
});
