import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mergeTurn } from '../src/nexus/static/conversation-state.js';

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
