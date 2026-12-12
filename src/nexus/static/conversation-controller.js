import { errorText } from './feedback.js';
import { api, query, threadPath } from './api.js';
import { applyTurnEvent, mergeTurn } from './conversation-state.js';
import * as throughput from './throughput.js';

const cachedFields = ['turns', 'retrying', 'compactions', 'settings', 'goal', 'goalSupported',
  'cursor', 'eventCursor', 'epoch', 'viewState'];

// Each pane retains its recent conversations while reads follow the selection.
export class ConversationController {
  constructor({ onSnapshot, onEvent, onChange, onError }) {
    Object.assign(this, { onSnapshot, onEvent, onChange, onError });
    this.generation = 0;
    this.submissions = new Map();
    this.cache = new Map();
    this.select(null);
  }

  select(selection) {
    if (this.selection && this.loaded) {
      this.cache.delete(this.path);
      this.cache.set(this.path, Object.fromEntries(cachedFields.map(field => [field, this[field]])));
    }
    const path = selection && threadPath(selection.machineId, selection.threadId);
    const cached = path && this.cache.get(path);
    if (cached) this.cache.delete(path);
    if (this.cache.size > 4) this.cache.delete(this.cache.keys().next().value);
    this.invalidate();
    this.selection = selection;
    this.turns = [];
    this.retrying = null;
    this.compactions = null;
    this.settings = {};
    this.goal = null;
    this.goalSupported = true;
    this.cursor = null;
    this.eventCursor = null;
    this.epoch = null;
    this.viewState = null;
    this.pending = [];
    if (cached) Object.assign(this, cached);
    this.loaded = Boolean(cached);
    this.loading = Boolean(selection) && !cached;
    this.loadingOlder = false;
    this.buffering = Boolean(selection);
    return selection;
  }

  forget(machineId, threadId) {
    this.cache.delete(threadPath(machineId, threadId));
    if (this.selection?.machineId === machineId && this.selection.threadId === threadId) this.loaded = false;
  }

  get path() { return threadPath(this.selection.machineId, this.selection.threadId); }

  get retryLabel() {
    if (!this.retrying) return '';
    return errorText(this.retrying, { retrying: true });
  }

  get visibleTurns() {
    const turns = [...this.turns];
    if (!this.selection) return turns;
    for (const submission of this.submissions.values()) {
      if (submission.path !== this.path) continue;
      const index = turns.findIndex(turn => turn.id === submission.turnId);
      if (index >= 0) {
        const turn = turns[index];
        turns[index] = { ...turn, items: [...turn.items, submission.item] };
      } else {
        turns.push({ id: `local:${submission.item.id}`, status: 'pending', items: [submission.item], _local: true });
      }
    }
    return turns;
  }

  reconcileSubmissions() {
    if (!this.submissions.size) return;
    for (const turn of this.turns) for (const item of turn.items) {
      if (item.type !== 'userMessage') continue;
      const id = item.clientId || item.id;
      if (this.submissions.get(id)?.path === this.path) this.submissions.delete(id);
    }
  }

  invalidate({ clear = false } = {}) {
    clearTimeout(this.refreshTimer);
    this.generation += 1;
    this.request = null;
    this.loadingOlder = false;
    this.buffering = true;
    if (clear) {
      this.loaded = false;
      this.turns = [];
      this.compactions = null;
      this.cursor = null;
    }
  }

  refresh({ reload = false, clear = false } = {}) {
    if (!this.selection) return Promise.resolve();
    if (this.request && !reload) return this.request;
    this.invalidate({ clear });
    this.request = this.readSnapshot(this.generation, this.loading);
    return this.request;
  }

  async readSnapshot(generation, initial) {
    let changed = false;
    try {
      const result = await api(`${this.path}/snapshot${query({ limit: Math.max(30, this.turns.length), itemLimit: 100, includeSharedContext: false })}`);
      if (generation !== this.generation) return;
      const settingsChanged = JSON.stringify(this.settings) !== JSON.stringify(result.settings);
      const retryingChanged = JSON.stringify(this.retrying) !== JSON.stringify(result.retrying ?? null);
      this.settings = result.settings;
      this.retrying = result.retrying ?? null;
      this.goal = result.goal ?? null;
      this.goalSupported = result.goalSupported !== false;
      const previous = new Map(this.turns.map(turn => [turn.id, turn]));
      const incoming = [...result.data].reverse().map(turn => mergeTurn(previous.get(turn.id), turn));
      const incomingIds = new Set(incoming.map(turn => turn.id));
      const retainedEarlier = result.nextCursor?.startsWith('items:')
        ? this.turns.filter(turn => !incomingIds.has(turn.id))
        : [];
      const turns = [...retainedEarlier, ...incoming];
      const keepCursor = retainedEarlier.length > 0 && this.cursor !== undefined;
      const nextCursor = keepCursor ? this.cursor : result.nextCursor;
      changed = settingsChanged || retryingChanged || nextCursor !== this.cursor || turns.length !== this.turns.length
        || turns.some((turn, index) => turn !== this.turns[index]);
      this.turns = turns;
      this.reconcileSubmissions();
      this.compactions = new Set(result.compactionIds);
      this.cursor = nextCursor;
      this.eventCursor = result.eventCursor;
      this.epoch = result.eventCursor.epoch;
      this.loaded = true;
      this.onSnapshot(result);
      return result;
    } catch (error) {
      if (generation === this.generation) throw error;
    } finally {
      if (generation === this.generation) {
        this.request = null;
        this.loading = false;
        this.buffering = false;
        const pending = this.pending;
        this.pending = [];
        for (const event of pending) this.handleEvent(event);
        if (generation === this.generation) this.onChange({ initial, changed });
      }
    }
  }

  scheduleRefresh({ reload = false, clear = false } = {}) {
    if (!this.selection) return;
    if (reload) this.invalidate({ clear });
    clearTimeout(this.refreshTimer);
    this.refreshTimer = setTimeout(() => this.refresh().catch(this.onError), 220);
    if (clear) this.onChange({ initial: false, changed: true });
  }

  async older() {
    if (!this.selection || !this.cursor || this.buffering || this.loadingOlder) return false;
    const generation = this.generation;
    this.loadingOlder = true;
    try {
      const params = this.cursor.startsWith('items:')
        ? { cursor: this.cursor, itemLimit: 100 }
        : { cursor: this.cursor, limit: 30 };
      const result = await api(`${this.path}/history${query(params)}`);
      if (generation !== this.generation) return false;
      const byId = new Map(this.turns.map(turn => [turn.id, turn]));
      const prepend = [];
      for (const turn of [...result.data].reverse()) {
        const existing = byId.get(turn.id);
        if (existing) {
          const existingIds = new Set((existing.items || []).map(item => item.id));
          const earlier = (turn.items || []).filter(item => !existingIds.has(item.id));
          if (earlier.length) {
            const index = this.turns.indexOf(existing);
            this.turns[index] = {
              ...existing,
              partial: Boolean(turn.partial),
              items: [...earlier, ...(existing.items || [])],
            };
          } else if (!turn.partial && existing.partial) {
            const index = this.turns.indexOf(existing);
            this.turns[index] = { ...existing, partial: false };
          }
        } else {
          prepend.push(turn);
          byId.set(turn.id, turn);
        }
      }
      if (prepend.length) this.turns.unshift(...prepend);
      this.cursor = result.nextCursor;
      this.onChange({ initial: false, changed: true, older: true });
      return true;
    } catch (error) {
      if (generation === this.generation) throw error;
      return false;
    } finally {
      if (generation === this.generation) this.loadingOlder = false;
    }
  }

  handleEvent(event) {
    const p = event.params || {};
    if (['thread/deleted', 'thread/reverted'].includes(event.method)) {
      this.forget(event.machineId, p.threadId);
    }
    if (event.method === 'nexus/resync' || (this.epoch && event.epoch !== this.epoch)) this.cache.clear();
    if (!this.selection) return;
    const restarted = this.epoch && event.epoch !== this.epoch;
    this.epoch = event.epoch;
    if (event.method === 'nexus/resync' || restarted) {
      this.eventCursor = null;
      this.pending = [];
      this.refresh({ reload: true }).catch(this.onError);
      return;
    }
    if (event.machineId !== this.selection.machineId
        || (p.threadId || p.thread?.id) !== this.selection.threadId) return;
    if (event.method === 'nexus/history/changed') {
      this.refresh({ reload: true }).catch(this.onError);
      return;
    }
    if (this.buffering) {
      this.pending.push(event);
      return;
    }
    if (this.eventCursor && event.id <= this.eventCursor.id) return;
    this.eventCursor = { epoch: event.epoch, id: event.id };
    if (event.origin && p.item) p.item.origin = event.origin;
    const wasEnabled = throughput.enabled(this.settings);
    if (['thread/settings/updated', 'nexus/thread/settings/updated'].includes(event.method)) {
      const control = p.threadSettings?.agentControl;
      if (this.settings.agentControl?.phase === 'switching' && control?.error) this.onError(control.error);
      this.settings = { ...this.settings, ...p.threadSettings };
    }
    if (event.method === 'thread/goal/updated') { this.goal = p.goal; this.goalSupported = true; }
    if (event.method === 'thread/goal/cleared') this.goal = null;
    if (wasEnabled && !throughput.enabled(this.settings)) {
      for (const turn of this.turns) for (const item of turn.items) delete item._throughput;
    }
    const turnChanged = applyTurnEvent(this.turns, event.method, p, this.settings);
    if (event.method === 'nexus/upstream/changed') this.retrying = p.error ? { turnId: p.turnId, ...p.error } : null;
    else if (event.method === 'error') this.retrying = p.willRetry ? { ...(this.retrying?.turnId === p.turnId ? this.retrying : {}), ...p.error, turnId: p.turnId } : null;
    else if (['turn/started', 'turn/completed', 'thread/closed', 'thread/archived', 'thread/deleted', 'thread/reverted'].includes(event.method)
        || (event.method === 'thread/status/changed' && p.status.type !== 'active')
        || (['item/started', 'item/completed'].includes(event.method) && ['agentMessage', 'reasoning'].includes(p.item.type))
        || ['item/agentMessage/delta', 'item/reasoning/summaryTextDelta', 'item/reasoning/textDelta'].includes(event.method)) this.retrying = null;
    if (turnChanged && (p.turn || p.item?.type === 'userMessage')) this.reconcileSubmissions();
    if (event.method === 'item/completed' && p.item.type === 'contextCompaction') this.compactions?.add(p.item.id);
    if (event.method === 'turn/completed') {
      for (const item of p.turn.items) if (item.type === 'contextCompaction') this.compactions?.add(item.id);
    }
    this.onEvent(event, turnChanged);
    if (event.method === 'thread/reverted') this.scheduleRefresh({ reload: true, clear: true });
  }
}
