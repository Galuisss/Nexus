import * as throughput from './throughput.js';

function isLiveItem(item) {
  return Boolean(item._active || ['inProgress', 'running'].includes(item.status));
}

function isFinishedSnapshotItem(item) {
  return item.completedAtMs != null
    || ['completed', 'failed', 'declined', 'cancelled', 'interrupted'].includes(item.status);
}

function snapshotTailOverlapValid(existingItems, snapshotItemsList, existingIds, lastOverlap) {
  const lastSnapshot = snapshotItemsList[snapshotItemsList.length - 1];
  if (!existingIds.has(lastSnapshot.id)) return false;
  if (snapshotItemsList.length >= 2 && !existingIds.has(snapshotItemsList[snapshotItemsList.length - 2].id)) {
    return false;
  }
  if (lastSnapshot.completedAtMs != null) {
    const trailing = existingItems.slice(lastOverlap + 1);
    const staleByTime = trailing.some(item => !item._ephemeral && !isLiveItem(item)
      && item.completedAtMs != null && item.completedAtMs < lastSnapshot.completedAtMs);
    if (staleByTime) return false;
  }
  return true;
}

function mergePartialItems(existingItems, snapshotItemsList, snapshotItems, inProgress) {
  if (!existingItems.length) return { items: snapshotItemsList, reset: true };
  if (!snapshotItemsList.length) {
    return inProgress ? { items: existingItems, reset: false } : { items: [], reset: true };
  }

  const existingIds = new Set(existingItems.map(item => item.id));
  const hasStart = existingIds.has(snapshotItemsList[0].id);

  let lastOverlap = -1;
  for (let index = existingItems.length - 1; index >= 0; index -= 1) {
    if (snapshotItems.has(existingItems[index].id)) {
      lastOverlap = index;
      break;
    }
  }

  const trailing = lastOverlap >= 0 ? existingItems.slice(lastOverlap + 1) : [];
  const hasCompletedTrailing = trailing.some(item => !item._ephemeral && !isLiveItem(item));
  const tailValid = inProgress && lastOverlap >= 0
    && snapshotTailOverlapValid(existingItems, snapshotItemsList, existingIds, lastOverlap);
  const contiguous = hasStart && (!hasCompletedTrailing || tailValid);
  const liveTrailing = !inProgress
    ? (contiguous ? trailing.filter(item => item._ephemeral) : [])
    : tailValid
      ? trailing
      : (contiguous || (lastOverlap >= 0 && existingIds.has(snapshotItemsList[snapshotItemsList.length - 1].id))
        ? trailing.filter(item => isLiveItem(item) || item._ephemeral)
        : []);

  if (!contiguous) {
    return {
      items: liveTrailing.length ? [...snapshotItemsList, ...liveTrailing] : snapshotItemsList,
      reset: true,
    };
  }

  // Walk backwards from lastOverlap across snapshot/live/ephemeral items so an earlier
  // long-running item that completed inside the snapshot window does not truncate
  // already-loaded history between its start and the snapshot window start.
  let windowStart = lastOverlap;
  for (let index = lastOverlap - 1; index >= 0; index -= 1) {
    const item = existingItems[index];
    if (snapshotItems.has(item.id)) windowStart = index;
    else if (!isLiveItem(item) && !item._ephemeral) break;
  }

  const earlier = existingItems.slice(0, windowStart).filter(item => !snapshotItems.has(item.id));
  const merged = [...snapshotItemsList];
  if (inProgress || existingItems.some(item => item._ephemeral)) {
    const mergedIds = new Set(merged.map(item => item.id));
    for (let index = windowStart; index <= lastOverlap; index += 1) {
      const item = existingItems[index];
      if (mergedIds.has(item.id) || (!inProgress && !item._ephemeral)) continue;
      if (!isLiveItem(item) && !item._ephemeral) continue;
      const next = existingItems.slice(index + 1, lastOverlap + 1).find(candidate => mergedIds.has(candidate.id));
      const position = next ? merged.findIndex(candidate => candidate.id === next.id) : merged.length;
      merged.splice(position, 0, item);
      mergedIds.add(item.id);
    }
  }
  return {
    items: [...earlier, ...merged, ...liveTrailing],
    reset: false,
  };
}

function mergeTurnInternal(existing, snapshot) {
  if (!existing) return { turn: snapshot, partialReset: Boolean(snapshot.partial) };
  const inProgress = ['inProgress', 'active'].includes(snapshot.status);
  const partial = Boolean(snapshot.partial);
  const full = !partial && (snapshot.itemsView === 'full' || (!snapshot.itemsView && !inProgress));
  const oldItems = new Map((existing.items || []).map(item => [item.id, item]));
  const snapshotItems = new Map((snapshot.items || []).map(item => [item.id, item]));
  // Summaries group items by type; only full snapshots define complete message order.
  // Partial tail snapshots retain contiguous earlier items before the window and live items after it.
  const partialResult = partial
    ? mergePartialItems(existing.items || [], snapshot.items || [], snapshotItems, inProgress)
    : null;
  const orderedItems = partial
    ? partialResult.items
    : full ? snapshot.items || [] : [
      ...(existing.items || []).map(item => snapshotItems.get(item.id) || item),
      ...(snapshot.items || []).filter(item => !oldItems.has(item.id)),
    ];
  const items = orderedItems.map(item => {
    const old = oldItems.get(item.id);
    if (!old) return item;
    if (partial && !snapshotItems.has(item.id)) return old;
    if (!inProgress) {
      throughput.finish(old);
      const merged = { ...item, ...(old._throughput ? { _throughput: old._throughput } : {}), ...(old.nexusTps && !Object.hasOwn(item, 'nexusTps') ? { nexusTps: old.nexusTps } : {}) };
      return JSON.stringify(merged) === JSON.stringify(old) ? old : merged;
    }
    const merged = { ...old, ...item };
    if (isFinishedSnapshotItem(item)) merged._active = false;
    for (const field of ['text', 'aggregatedOutput']) {
      if (old[field]?.length > (item[field]?.length || 0)) merged[field] = old[field];
    }
    if (old.summary?.length && !item.summary?.length) merged.summary = old.summary;
    if (old.content?.length && !item.content?.length) merged.content = old.content;
    return JSON.stringify(merged) === JSON.stringify(old) ? old : merged;
  });
  if (full && (inProgress || existing.items?.some(item => item._ephemeral))) {
    const ids = new Set(items.map(item => item.id));
    for (const [index, item] of (existing.items || []).entries()) {
      if (ids.has(item.id) || (full && !inProgress && !item._ephemeral)) continue;
      const next = existing.items.slice(index + 1).find(candidate => ids.has(candidate.id));
      const position = next ? items.findIndex(candidate => candidate.id === next.id) : items.length;
      items.splice(position, 0, item);
      ids.add(item.id);
    }
  }
  const merged = {
    ...existing,
    ...snapshot,
    ...(existing.nexusTps && !Object.hasOwn(snapshot, 'nexusTps') ? { nexusTps: existing.nexusTps } : {}),
    partial: partial ? (partialResult.reset ? true : (existing.partial ?? true)) : false,
    items,
  };
  const { items: oldItemsList, ...before } = existing;
  const { items: newItemsList, ...after } = merged;
  const turn = items.length === (existing.items || []).length && items.every((item, index) => item === existing.items[index])
    && JSON.stringify(before) === JSON.stringify(after) ? existing : merged;
  return { turn, partialReset: Boolean(partialResult?.reset) };
}

export function mergeTurn(existing, snapshot) {
  return mergeTurnInternal(existing, snapshot).turn;
}

export function mergeSnapshotTurns(existingTurns, snapshotDataDesc, existingCursor, snapshotNextCursor) {
  const previous = new Map(existingTurns.map(turn => [turn.id, turn]));
  const snapshotAsc = [...snapshotDataDesc].reverse();
  const mergedResults = snapshotAsc.map(turn => mergeTurnInternal(previous.get(turn.id), turn));
  const incoming = mergedResults.map(entry => entry.turn);
  const incomingIds = new Set(incoming.map(turn => turn.id));
  const oldestSnapshot = snapshotAsc[0];
  const oldestMerged = mergedResults[0];
  const itemsCursor = Boolean(snapshotNextCursor?.startsWith('items:'));
  const continuousPrefix = Boolean(
    itemsCursor
    && oldestSnapshot
    && previous.has(oldestSnapshot.id)
    && !oldestMerged.partialReset,
  );
  const retainedEarlier = continuousPrefix
    ? existingTurns.filter(turn => !incomingIds.has(turn.id))
    : [];
  const turns = [...retainedEarlier, ...incoming];
  const keepCursor = continuousPrefix && existingCursor !== undefined;
  return {
    turns,
    nextCursor: keepCursor ? existingCursor : snapshotNextCursor,
  };
}

function eventTurn(turns, turnId) {
  let turn = turns.find(turn => turn.id === turnId);
  if (!turn) { turn = { id: turnId, status: 'inProgress', items: [] }; turns.push(turn); }
  return turn;
}

export function applyTurnEvent(turns, method, p, settings) {
  if (method === 'turn/started') {
    const turn = eventTurn(turns, p.turn.id);
    Object.assign(turn, mergeTurn(turn, p.turn));
  } else if (method === 'turn/completed') {
    const turn = eventTurn(turns, p.turn.id);
    Object.assign(turn, mergeTurn(turn, p.turn));
    turn.items.forEach(item => { item._active = false; throughput.finish(item); });
  } else if (method === 'item/started' || method === 'item/completed') {
    const turn = eventTurn(turns, p.turnId);
    const index = turn.items.findIndex(item => item.id === p.item.id);
    const item = { ...p.item, _active: method === 'item/started' };
    if (p.startedAtMs != null) item.startedAtMs = p.startedAtMs;
    if (p.completedAtMs != null) item.completedAtMs = p.completedAtMs;
    if (index >= 0) {
      const previous = turn.items[index];
      turn.items[index] = { ...previous, ...item };
      if (method === 'item/started') {
        for (const field of ['text', 'aggregatedOutput']) {
          if (previous[field]?.length > (item[field]?.length || 0)) turn.items[index][field] = previous[field];
        }
        if (previous.summary?.length && !item.summary?.length) turn.items[index].summary = previous.summary;
        if (previous.content?.length && !item.content?.length) turn.items[index].content = previous.content;
      }
    }
    else turn.items.push(item);
    if (method === 'item/completed') throughput.finish(turn.items.find(candidate => candidate.id === p.item.id));
  } else if (['item/agentMessage/delta', 'item/commandExecution/outputDelta', 'item/reasoning/summaryTextDelta', 'item/reasoning/textDelta'].includes(method)) {
    const turn = eventTurn(turns, p.turnId);
    let item = turn.items.find(item => item.id === p.itemId);
    if (!item) {
      item = { id: p.itemId, type: method.includes('agentMessage') ? 'agentMessage' : method.includes('commandExecution') ? 'commandExecution' : 'reasoning', text: '', status: 'inProgress', _active: true };
      turn.items.push(item);
    }
    if (method.includes('agentMessage')) {
      item.text = (item.text || '') + p.delta;
      if (throughput.enabled(settings, turn)) throughput.recordDelta(item, p.delta);
    }
    else if (method.includes('commandExecution')) item.aggregatedOutput = (item.aggregatedOutput || '') + p.delta;
    else if (method === 'item/reasoning/textDelta') {
      item.content ||= [''];
      const part = item.content[p.contentIndex || 0];
      item.content[p.contentIndex || 0] = (typeof part === 'string' ? part : part?.text || '') + p.delta;
    } else {
      item.summary ||= [''];
      const part = item.summary[p.summaryIndex || 0];
      item.summary[p.summaryIndex || 0] = (typeof part === 'string' ? part : part?.text || '') + p.delta;
    }
  } else if (method === 'item/reasoning/summaryPartAdded') {
    const turn = eventTurn(turns, p.turnId);
    let item = turn.items.find(item => item.id === p.itemId);
    if (!item) { item = { id: p.itemId, type: 'reasoning', summary: [], content: [], _active: true }; turn.items.push(item); }
    item.summary[p.summaryIndex || 0] ||= '';
  } else if (method === 'turn/plan/updated') {
    const turn = eventTurn(turns, p.turnId);
    const id = `plan-${p.turnId}`;
    const plan = { id, type: 'executionPlan', plan: p.plan, explanation: p.explanation, _ephemeral: true };
    const index = turn.items.findIndex(item => item.id === id);
    if (index >= 0) turn.items[index] = plan;
    else turn.items.push(plan);
  } else if (method === 'item/mcpToolCall/progress') {
    const turn = eventTurn(turns, p.turnId);
    const item = turn.items.find(item => item.id === p.itemId);
    if (item) item.progressMessage = p.message;
  } else if (method === 'thread/tokenUsage/updated') {
    if (p.turnNexusTps && p.turnId) {
      const turn = turns.find(candidate => candidate.id === p.turnId);
      if (turn) {
        turn.nexusTps = p.turnNexusTps;
        return !['inProgress', 'active'].includes(turn.status);
      }
    }
    return false;
  } else return false;
  return true;
}
