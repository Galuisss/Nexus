import { conversationFeedback, activityLabel, errorDetail, setFeedback } from './feedback.js';
import { t, locale } from './i18n.js';
import { api, query, threadPath, ApiError } from './api.js';
import { icon } from './icons.js';
import { ConversationRenderer } from './conversation.js';
import { ConversationController } from './conversation-controller.js';
import { ConversationActions, draftStorageKey, setQuestionBusy, bindQuestionInputs, renderRequestCards } from './conversation-actions.js';
import * as view from './views.js';
import * as composer from './composer.js';
import { GoalPanel } from './goals.js';
import { enhanceSelects, closeSelectMenu, updateSelectOptions, setSettingsDisabled } from './select.js';
import { bindScrollTopLoad } from './scroll-older.js';
import { previewImageFromEvent } from './markdown.js';

const $ = id => document.getElementById(`side-${id}`);

export class SidePanel {
  constructor({ toast, models, threads, connection, openThread, openImage, refreshRequests, rightPanel, openModal, closeModal, onViewChange }) {
    Object.assign(this, { toast, models, threads, connection, openThread, openImage, refreshRequests, rightPanel, openModal, closeModal, onViewChange });
    rightPanel.register('side', $('pane'), () => this.show(false));
    this.renderer = new ConversationRenderer($('conversation'));
    this.contextRenderer = new ConversationRenderer($('context'));
    this.conversation = new ConversationController({
      onSnapshot: result => {
        this.thread = result.thread;
        const sideMeta = result.thread.sideConversation;
        const inlineContext = sideMeta?.sharedContext;
        this.hasSharedContext = Boolean(sideMeta?.hasSharedContext ?? inlineContext?.length);
        if (Array.isArray(inlineContext)) {
          this.sharedContext = inlineContext;
          this.sharedContextLoaded = true;
          this.sharedContextNextBefore = null;
          this.sharedContextDirty = true;
        } else if (!this.hasSharedContext) {
          this.sharedContext = [];
          this.sharedContextLoaded = true;
          this.sharedContextNextBefore = null;
          this.sharedContextDirty = true;
        }
        this.settings = result.settings;
        this.tokenUsage = result.tokenUsage ?? this.tokenUsage;
        this.names.set(this.id, result.thread.name);
        this.error();
        if ($('shared').open && this.hasSharedContext && !this.sharedContextLoaded) {
          this.loadSharedContext().catch(error => this.error(error));
        }
      },
      onEvent: (event, turnChanged) => this.applyEvent(event, turnChanged),
      onChange: ({ initial, older }) => this.render(initial, undefined, { preserveBottom: Boolean(older) }),
      onError: error => this.error(error),
    });
    this.sharedContext = [];
    this.hasSharedContext = false;
    this.sharedContextLoaded = false;
    this.sharedContextLoading = false;
    this.sharedContextNextBefore = null;
    this.sharedContextDirty = false;
    this.goalPanel = new GoalPanel({
      element: $('goal-panel'), button: $('goal'), conversation: this.conversation, openModal, closeModal,
    });
    this.tokenUsage = null;
    this.ids = [];
    this.names = new Map();
    this.requests = [];
    this.actions = new ConversationActions({
      conversation: this.conversation, state: this, input: $('input'), transcript: $('conversation'),
      thread: () => this.thread,
      onChange: bottom => bottom ? this.resize(true) : this.render(),
      onCommit: (context, result) => {
        if (context.selection === this.conversation.selection) this.error();
        if (result?.queued) this.toast("消息已排队");
      },
      onSettings: result => { this.settings = result.settings; },
      refreshRequests,
    });
    this.bindEvents();
  }

  get path() { return threadPath(this.parent.machineId, this.id); }
  get key() { return this.parent && `${this.parent.machineId}/${this.parent.threadId}`; }
  get running() { return this.settings?.agentControl?.execution !== 'paused' && (this.settings?.agentControl?.execution === 'stopping' || this.settings?.activeSubagents > 0 || view.isRunning(this.thread) || this.conversation.turns.some(view.isTurnRunning)); }
  get storageKey() { return `nexus-side-panel:${this.key}`; }
  draftKey(id = this.id) { return draftStorageKey(`${this.parent.machineId}/${id}`); }
  error(message = '') { $('error').hidden = !message; setFeedback($('error'), message); }
  run(fn) { return (...args) => Promise.resolve(fn(...args)).catch(error => this.error(error)); }

  saveDraft() {
    this.actions.saveDraft();
  }

  rememberConversation() {
    if (!this.id) return;
    const scroll = $('scroll');
    this.conversation.viewState = {
      thread: this.thread, settings: this.settings, tokenUsage: this.tokenUsage,
      sharedContext: this.sharedContext, hasSharedContext: this.hasSharedContext,
      sharedContextLoaded: this.sharedContextLoaded, sharedContextNextBefore: this.sharedContextNextBefore,
      sharedOpen: $('shared').open,
      renderer: this.renderer, contextRenderer: this.contextRenderer,
      scrollTop: scroll.clientHeight ? scroll.scrollTop : this.conversation.viewState?.scrollTop ?? 0,
      atBottom: scroll.clientHeight ? scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 140 : this.conversation.viewState?.atBottom ?? true,
    };
  }

  restoreRenderers(cached) {
    cancelAnimationFrame(this.frame);
    this.frame = null;
    this.renderer = cached?.renderer || new ConversationRenderer($('conversation'));
    this.contextRenderer = cached?.contextRenderer || new ConversationRenderer($('context'));
    $('conversation').replaceChildren();
    $('context').replaceChildren();
  }

  remember() {
    if (this.parent) localStorage.setItem(this.storageKey, JSON.stringify({ open: this.opened, id: this.id }));
  }

  show(open = true) {
    if (this.opened && !open) this.rememberConversation();
    this.opened = open;
    this.onViewChange?.();
    this.rightPanel.show('side', open);
    document.getElementById('toggle-side').classList.toggle('active', open);
    document.getElementById('toggle-side').setAttribute('aria-expanded', String(open));
    this.remember();
    if (!open) closeSelectMenu();
  }

  async setParent(parent) {
    this.saveDraft();
    this.rememberConversation();
    this.conversation.select(null);
    this.restoreRenderers();
    this.id = null;
    this.parent = parent;
    this.ids = [];
    this.sharedContext = [];
    this.hasSharedContext = false;
    this.sharedContextLoaded = false;
    this.sharedContextLoading = false;
    this.sharedContextNextBefore = null;
    this.sharedContextDirty = false;
    this.tokenUsage = null;
    this.thread = null;
    this.editing = null;
    this.opening = null;
    this.creating = false;
    this.deleting = null;
    this.error();
    if (!parent) { this.show(false); return; }
    let saved;
    try { saved = JSON.parse(localStorage.getItem(this.storageKey)); } catch { /* Closed by default. */ }
    this.opened = Boolean(saved?.open);
    this.show(this.opened);
    this.render();
    const key = this.key;
    await this.loadList();
    if (key !== this.key || this.opening) return;
    if (this.opened && this.ids.length) await this.select(this.ids.includes(saved.id) ? saved.id : this.ids.at(-1));
    else this.show(false);
  }

  async loadList() {
    if (!this.parent) return;
    const key = this.key;
    const opening = this.opening;
    const result = await api(`${threadPath(this.parent.machineId, this.parent.threadId)}/sides`);
    if (key !== this.key || opening !== this.opening) return;
    this.ids = result.data;
    for (const [id, name] of Object.entries(result.names || {})) this.names.set(id, name);
    if (this.id && !this.ids.includes(this.id)) await this.remove(this.id);
    this.renderTabs();
  }

  async deleteCurrent() {
    if (!this.id || this.deleting) return;
    const key = this.key;
    const id = this.id;
    const attachmentKey = this.actions.key;
    const draftKey = this.draftKey(id);
    const parentPath = threadPath(this.parent.machineId, this.parent.threadId);
    this.deleting = id;
    this.error();
    this.render();
    try {
      await api(`${parentPath}/sides/${encodeURIComponent(id)}`, { method: 'DELETE' });
      localStorage.removeItem(draftKey);
      this.attachments.delete(attachmentKey);
      if (key === this.key) await this.remove(id);
      this.toast("侧聊已删除");
    } finally {
      if (this.deleting === id) this.deleting = null;
      this.render();
    }
  }

  async remove(id) {
    const index = this.ids.indexOf(id);
    if (index < 0 && this.id !== id) return;
    this.ids = this.ids.filter(candidate => candidate !== id);
    this.names.delete(id);
    this.statuses?.delete(id);
    this.attachments.delete(`${this.parent.machineId}/${id}`);
    localStorage.removeItem(this.draftKey(id));
    if (this.id === id) {
      this.id = null;
      this.conversation.select(null);
      this.sharedContext = [];
      this.hasSharedContext = false;
      this.sharedContextLoaded = false;
      this.sharedContextLoading = false;
      this.sharedContextNextBefore = null;
      this.sharedContextDirty = false;
      this.tokenUsage = null;
      this.thread = null;
      this.settings = {};
      this.editing = null;
      $('input').value = '';
      this.remember();
      if (this.ids.length) await this.select(this.ids[Math.max(0, Math.min(index, this.ids.length - 1))]);
      else { this.show(false); document.getElementById('message-input').focus(); }
    }
    this.conversation.forget(this.parent.machineId, id);
    this.render();
  }

  async open({ fresh = false, text = '', attachments = [] } = {}) {
    if (!this.parent || this.creating) return false;
    const parent = this.parent;
    const selectedId = this.id;
    const hasMessage = Boolean(text || attachments.length);
    const opening = {};
    this.opening = opening;
    if (hasMessage) {
      const body = { text, actor: 'human', clientUserMessageId: crypto.randomUUID().replaceAll('-', '') };
      if (attachments.length) body.input = [...(text ? [{ type: 'text', text }] : []), ...attachments.map(file => file.input)];
      opening.submission = {
        body,
        item: { id: body.clientUserMessageId, type: 'userMessage', content: body.input || [{ type: 'text', text }], startedAtMs: Date.now(), _local: true },
      };
      this.saveDraft();
      this.rememberConversation();
      this.conversation.select(null);
      this.restoreRenderers();
      this.id = null;
      this.sharedContext = [];
      this.hasSharedContext = false;
      this.sharedContextLoaded = false;
      this.sharedContextLoading = false;
      this.sharedContextNextBefore = null;
      this.sharedContextDirty = false;
      this.thread = null;
      this.settings = {};
      this.tokenUsage = null;
      this.editing = null;
      $('input').value = '';
      this.creating = true;
    }
    this.show();
    this.error();
    if (hasMessage) this.render(true);
    try {
      await this.loadList();
      if (this.opening !== opening || !this.opened) return false;
      let id = selectedId && this.ids.includes(selectedId) ? selectedId : this.ids.at(-1);
      if (fresh || !id) {
        this.creating = true;
        this.render();
        const result = await api(`${threadPath(parent.machineId, parent.threadId)}/sides`, { method: 'POST' });
        id = result.thread.id;
        if (this.opening === opening) {
          if (!this.ids.includes(id)) this.ids.push(id);
          this.names.set(id, result.thread.name);
        }
      }
      if (hasMessage) {
        // Delivery belongs to the created side even after the user navigates away.
        const path = threadPath(parent.machineId, id);
        const submission = opening.submission;
        Object.assign(submission, { path, key: `${parent.machineId}/${id}` });
        this.conversation.submissions.set(submission.item.id, submission);
        const delivery = api(`${path}/messages`, { method: 'POST', body: submission.body });
        if (this.opening === opening && this.opened) {
          const refresh = this.select(id);
          submission.selection = this.conversation.selection;
          refresh.then(() => {
            if (submission.selection === this.conversation.selection && this.opened) $('input').focus();
          }).catch(error => {
            if (submission.selection === this.conversation.selection) this.error(error);
          });
        }
        try {
          const result = await delivery;
          submission.turnId = result.turnId || result.turn?.id;
          await this.actions.committed(submission, result);
        } catch (error) {
          submission.item = { ...submission.item, _sendError: error };
          if (submission.selection === this.conversation.selection) this.render();
          throw error;
        }
        return true;
      }
      if (this.opening !== opening || !this.opened) return true;
      await this.select(id);
      if (this.opening === opening) $('input').focus();
      return true;
    } catch (error) {
      if (this.opening === opening) this.error(error);
      throw error;
    } finally { if (this.opening === opening) { this.creating = false; this.render(); } }
  }

  async select(id) {
    this.saveDraft();
    this.rememberConversation();
    closeSelectMenu();
    this.id = id;
    this.conversation.select({ machineId: this.parent.machineId, threadId: id });
    const cached = this.conversation.viewState;
    this.restoreRenderers(cached);
    $('shared').open = cached?.sharedOpen || false;
    this.sharedContext = cached?.sharedContext || [];
    this.hasSharedContext = cached?.hasSharedContext ?? Boolean(this.sharedContext.length);
    this.sharedContextLoaded = cached?.sharedContextLoaded ?? Boolean(this.sharedContext.length);
    this.sharedContextLoading = false;
    this.sharedContextNextBefore = cached?.sharedContextNextBefore ?? null;
    this.sharedContextDirty = Boolean($('shared').open && this.sharedContext.length);
    this.settings = cached?.settings || {};
    this.tokenUsage = cached?.tokenUsage ?? null;
    this.thread = cached?.thread || null;
    this.editing = null;
    this.error();
    this.show();
    $('input').value = localStorage.getItem(this.draftKey()) || '';
    this.render(cached?.atBottom ?? true, cached?.scrollTop);
    this.scrollLoader?.reset();
    this.sharedScrollLoader?.reset();
    await this.refresh();
  }

  refresh(options) { return this.conversation.refresh(options); }

  async fork(params) {
    if (this.creating || this.sending || this.deleting || this.editing?.saving) return;
    const key = this.key;
    this.creating = true;
    this.render();
    try {
      const result = await api(`${this.path}/fork`, { method: 'POST', body: params, timeout: 60_000 });
      if (key !== this.key) return;
      const id = result.thread.id;
      if (!this.ids.includes(id)) this.ids.push(id);
      this.names.set(id, result.thread.name);
      await this.select(id);
      this.toast("已创建分叉侧聊");
    } finally {
      if (key === this.key) { this.creating = false; this.render(); }
    }
  }

  async older() {
    if (!this.conversation.cursor || this.conversation.loading || this.conversation.buffering || this.conversation.loadingOlder) return false;
    $('older').disabled = true;
    try {
      return await this.conversation.older();
    } finally { $('older').disabled = false; }
  }

  handleEvent(event) {
    if (!this.parent) return;
    this.conversation.handleEvent(event);
    const p = event.params || {};
    if (event.machineId !== this.parent.machineId) return;
    if ((event.method === 'nexus/side/deleted' && p.parentThreadId === this.parent.threadId)
        || (event.method === 'thread/deleted' && this.ids.includes(p.threadId))) {
      this.run(() => this.remove(p.threadId))();
      return;
    }
    if (event.method === 'nexus/side/created' && p.parentThreadId === this.parent.threadId) this.run(() => this.loadList())();
    if (event.method === 'thread/status/changed' && this.ids.includes(p.threadId)) {
      this.statuses ||= new Map();
      this.statuses.set(p.threadId, p.status);
      this.renderTabs();
    }
  }

  applyEvent(event, turnChanged) {
    const p = event.params || {};
    const method = event.method;
    if (method === 'thread/settings/updated' || method === 'nexus/thread/settings/updated') {
      const settings = { ...p.threadSettings, ...p.settings };
      if ('effort' in settings) settings.reasoningEffort = settings.effort;
      this.settings = { ...this.settings, ...settings };
    }
    else if (method === 'thread/tokenUsage/updated') this.tokenUsage = p.tokenUsage;
    else if (method === 'thread/reverted') this.tokenUsage = null;
    else if (method === 'thread/status/changed' && this.thread) this.thread.status = p.status;
    else if (method === 'thread/name/updated') this.names.set(this.id, p.threadName || p.name);
    else if (method === 'error') {
      if (!p.willRetry) this.error(p.error || p);
    }
    else if (turnChanged) {
      this.renderer.invalidate(p.turnId || p.turn?.id, p.itemId || p.item?.id);
      if (this.thread && ['turn/started', 'turn/completed'].includes(method)) this.thread.status = { type: method === 'turn/started' ? 'active' : 'idle' };
    }
    this.scheduleRender();
  }

  scheduleRender() {
    if (this.frame) return;
    this.frame = requestAnimationFrame(() => { this.frame = null; this.render(); });
  }

  renderTabs() {
    const tabs = $('tabs');
    const signature = JSON.stringify([locale(), this.ids, this.id, this.ids.map(id => [this.names.get(id), this.statuses?.get(id)?.type])]);
    if (signature === this.tabsSignature) return;
    this.tabsSignature = signature;
    const left = tabs.scrollLeft;
    tabs.innerHTML = this.ids.map((id, index) => `<button type="button" role="tab" id="side-tab-${view.h(id)}" aria-controls="side-scroll" data-side-id="${view.h(id)}" aria-selected="${id === this.id}" tabindex="${id === this.id ? 0 : -1}" class="side-tab ${id === this.id ? 'active' : ''}">${this.statuses?.get(id)?.type === 'active' ? '<i class="working-pulse"></i>' : ''}<span>${view.h(this.names.get(id) || t("侧聊 {0}", index + 1))}</span></button>`).join('');
    if (this.id) $('scroll').setAttribute('aria-labelledby', `side-tab-${this.id}`);
    tabs.scrollLeft = left;
  }

  async loadSharedContext({ older = false } = {}) {
    if (!this.id || !this.parent || this.sharedContextLoading) return;
    if (older && this.sharedContextNextBefore == null) return;
    const targetId = this.id;
    const scroller = $('shared-body');
    this.sharedContextLoading = true;
    $('shared-older').disabled = true;
    try {
      const params = older
        ? { limit: 100, before: this.sharedContextNextBefore }
        : { limit: 100 };
      const result = await api(`${this.path}/shared-context${query(params)}`);
      if (targetId !== this.id) return;
      const incoming = result.data || [];
      if (older && this.sharedContext.length && incoming.length) {
        const merged = [...this.sharedContext];
        for (const turn of [...incoming].reverse()) {
          const existing = merged.find(candidate => candidate.id === turn.id);
          if (existing) {
            const ids = new Set(existing.items.map(item => item.id));
            const earlier = turn.items.filter(item => !ids.has(item.id));
            if (earlier.length) {
              const index = merged.indexOf(existing);
              merged[index] = { ...existing, items: [...earlier, ...existing.items] };
            }
          } else {
            merged.unshift(turn);
          }
        }
        this.sharedContext = merged;
      } else if (!older) {
        this.sharedContext = incoming;
      }
      this.sharedContextLoaded = true;
      this.sharedContextNextBefore = result.hasMore ? result.nextBefore : null;
      this.sharedContextDirty = true;
      const oldHeight = older ? scroller.scrollHeight : 0;
      const oldTop = older ? scroller.scrollTop : 0;
      this.renderSharedContext();
      if (older && targetId === this.id) {
        scroller.scrollTop = oldTop + (scroller.scrollHeight - oldHeight);
      }
    } finally {
      if (targetId === this.id) {
        this.sharedContextLoading = false;
        $('shared-older').disabled = false;
        $('shared-older').hidden = this.sharedContextNextBefore == null;
      }
    }
  }

  renderSharedContext() {
    $('shared-older').hidden = this.sharedContextNextBefore == null;
    if (!$('shared').open || !this.sharedContext.length) return;
    if (!this.sharedContextDirty && this.contextLocale === locale()) return;
    this.sharedContextDirty = false;
    this.contextLocale = locale();
    this.contextRenderer.render(this.sharedContext, this.threads(), {
      machineId: this.parent?.machineId, cwd: this.thread?.cwd, readOnly: true,
    });
    const contextKey = JSON.stringify([this.id, this.sharedContext.map(turn => [turn.id, turn.items.length, turn.items.at(-1)?.id])]);
    if (contextKey !== this.contextKey) {
      const wasEmpty = !this.contextKey || !this.contextKey.startsWith(`["${this.id}"`);
      this.contextKey = contextKey;
      if (wasEmpty) requestAnimationFrame(() => { $('shared-body').scrollTop = $('shared-body').scrollHeight; });
    }
  }

  render(bottom = false, restoredScrollTop, { preserveBottom = false } = {}) {
    const scroll = $('scroll');
    const oldHeight = scroll.scrollHeight;
    const oldTop = scroll.scrollTop;
    const nearBottom = !preserveBottom && (bottom || (restoredScrollTop === undefined && oldHeight - oldTop - scroll.clientHeight < 140));
    const pending = !this.id && this.opening?.submission;
    const turns = pending ? [{ id: `local:${pending.item.id}`, status: 'pending', items: [pending.item], _local: true }] : this.conversation.visibleTurns;
    this.renderTabs();
    const showShared = !this.conversation.loading && (this.hasSharedContext || Boolean(this.sharedContext.length));
    $('shared').hidden = !showShared;
    $('boundary').hidden = !showShared;
    this.renderSharedContext();
    if (!this.editing?.composing && !$('conversation').querySelector('[data-composing]')) {
      this.renderer.render(turns, this.threads(), { settings: { ...this.settings, agySide: true }, machineId: this.parent?.machineId, cwd: this.thread?.cwd, running: this.running, busy: this.sending || this.creating || Boolean(this.deleting), editing: this.editing });
    }
    $('loading').hidden = Boolean(turns.length) || (!this.conversation.loading && !this.creating);
    this.goalPanel.render({ running: this.running, disabled: !this.id || this.conversation.loading || this.sending || Boolean(this.deleting) });
    $('older').hidden = !this.conversation.cursor || this.conversation.loading;
    const feedback = conversationFeedback(this.feedbackContext());
    $('status').textContent = this.thread ? feedback.label : '';
    $('status').title = errorDetail(this.conversation.retrying);
    $('status').className = `status-label ${feedback.phase}`;
    $('new').disabled = this.creating || this.sending || Boolean(this.deleting);
    $('delete').disabled = !this.id || this.conversation.loading || this.creating || this.sending || this.uploadingFiles || Boolean(this.deleting) || this.editing?.saving;
    $('input').disabled = !this.id || this.conversation.loading || Boolean(this.deleting);
    const attachments = this.attachments.get(this.actions.key) || [];
    $('send').disabled = !this.id || this.creating || this.sending || this.uploadingFiles || this.conversation.loading || Boolean(this.deleting) || this.editing?.saving || (!$('input').value.trim() && !attachments.length);
    $('attach').disabled = !this.id || this.uploadingFiles || this.sending || Boolean(this.deleting);
    $('interrupt').hidden = !this.running;
    $('interrupt').disabled = Boolean(this.deleting);
    const goalControls = this.conversation.goal && this.conversation.goal.status !== 'complete';
    const resumable = this.settings?.agentControl?.execution === 'paused' || (!view.isAgy(this.id) && !goalControls && !this.running && this.conversation.turns.at(-1)?.status === 'interrupted');
    $('working-interrupt').hidden = !this.running;
    $('working-interrupt').disabled = Boolean(this.deleting);
    for (const id of ['resume', 'working-resume']) {
      $(id).hidden = !resumable;
      $(id).disabled = this.sending || this.editing?.saving || this.conversation.loading || Boolean(this.deleting);
    }
    $('working').hidden = (!this.running && !resumable) || this.conversation.loading;
    $('working').classList.toggle('resumable', resumable);
    $('working').classList.toggle('retrying', Boolean(this.conversation.retrying));
    this.tick();
    this.renderControls();
    this.renderRequests();
    if (this.renderer.hasQuestions) {
      $('conversation').querySelectorAll('[data-question-item]').forEach(form => setQuestionBusy(form, this.sending || this.editing?.saving));
    }
    $('attachments').hidden = !attachments.length;
    $('attachments').innerHTML = attachments.map((file, index) => `<div class="attachment-chip">${file.preview ? `<button type="button" class="attachment-preview" data-side-preview="${index}" aria-label="${t("预览 {0}", view.h(file.name))}"><img src="${view.h(file.preview)}" alt="${view.h(file.name)}"></button>` : icon('file-code')}<span>${view.h(file.name)}</span><button type="button" data-side-remove="${index}" aria-label="${t("移除附件")}" data-i18n-aria-label="移除附件">${icon('x')}</button></div>`).join('');
    const selection = this.conversation.selection;
    if (preserveBottom) scroll.scrollTop = oldTop + (scroll.scrollHeight - oldHeight);
    else if (nearBottom && !this.editing) requestAnimationFrame(() => { if (selection === this.conversation.selection) scroll.scrollTop = scroll.scrollHeight; });
    else if (restoredScrollTop !== undefined) scroll.scrollTop = restoredScrollTop;
  }

  tick() {
    this.renderer.tick();
    const turn = [...this.conversation.turns].reverse().find(view.isTurnRunning);
    const duration = turn && view.turnDuration(turn);
    $('duration').textContent = duration == null ? '' : view.formatDuration(duration);
    $('activity').textContent = activityLabel(this.feedbackContext());
    $('activity').title = errorDetail(this.conversation.retrying);
  }

  feedbackContext() {
    return { thread: this.thread, turns: this.conversation.turns, retrying: this.conversation.retrying,
      settings: this.settings, ...this.connection(this.parent?.machineId) };
  }

  renderControls() {
    const settings = this.settings || {};
    const models = this.models();
    const agy = view.isAgy(this.parent?.threadId);
    $('options').hidden = agy;
    if (agy) $('goal').hidden = true;
    $('context-usage').hidden = agy && !this.tokenUsage;
    $('effort').closest('.composer-effort').hidden = agy && !composer.reasoningEfforts(models, settings.model).length;
    $('agy-mode').closest('.composer-mode').hidden = !agy;
    if (agy) {
      updateSelectOptions($('agy-mode'), composer.agyModeOptions(settings.agyMode));
      setSettingsDisabled($('agy-mode'), !this.id || this.conversation.loading || Boolean(this.deleting), this.settingsSaving);
    }
    updateSelectOptions($('model'), composer.modelOptions(models, settings.model));
    const ultra = settings.reasoningEffort === 'ultra';
    updateSelectOptions($('effort'), (composer.supportsUltra(models, settings.model) ? `<option value="ultra" ${ultra ? 'selected' : ''}>Ultra</option>` : '')
      + composer.effortOptions(models, settings.model, ultra ? '' : settings.reasoningEffort));
    if (ultra) $('effort').value = 'ultra';
    enhanceSelects($('pane'));
    setSettingsDisabled($('model'), !this.id || this.conversation.loading || Boolean(this.deleting), this.settingsSaving);
    setSettingsDisabled($('effort'), !this.id || this.conversation.loading || Boolean(this.deleting), this.settingsSaving);
    composer.renderSpeedControl($('fast'), models, settings.model, settings.serviceTier);
    setSettingsDisabled($('fast'), !this.id || Boolean(this.deleting), this.settingsSaving);
    $('agent-limit-value').textContent = composer.agentLimitLabel(settings);
    $('handoff').hidden = settings.agentControl?.phase !== 'draining';
    setSettingsDisabled($('handoff'), Boolean(settings.agentControl?.handoffComplete), this.settingsSaving);
    setSettingsDisabled($('agent-limit'), !this.id || Boolean(this.deleting), this.settingsSaving);
    const reloadLabel = settings.agentControl?.phase === 'switching' ? t("切换中") : settings.agentControl?.reloadPending ? t("待生效") : '';
    if ($('reload-runtime-value').textContent !== reloadLabel) $('reload-runtime-value').textContent = reloadLabel;
    setSettingsDisabled($('reload-runtime'), !this.id || Boolean(this.deleting) || settings.agentControl?.phase === 'switching' || Boolean(settings.agentControl?.reloadPending), this.settingsSaving);
    const contextSignature = JSON.stringify([locale(), this.tokenUsage]);
    if (contextSignature !== this.contextSignature) {
      this.contextSignature = contextSignature;
      const context = composer.contextInfo(this.tokenUsage);
      $('context-percent').textContent = context ? `${context.percent}%` : '—';
      $('context-ring').style.setProperty('--context-used', `${context?.percent || 0}%`);
      $('context-ring').classList.toggle('unknown', !context);
      $('context-popover').innerHTML = composer.contextContents(this.tokenUsage);
    }
  }

  patch(settings) { return this.actions.patchSettings(settings); }

  async send(options) {
    if (this.creating || this.deleting) return;
    if (/^\/(?:side|btw)(?:\s|$)/i.test($('input').value.trim())) throw new ApiError("请从主会话创建侧聊", 400);
    return this.actions.send(options);
  }

  resumeTurn() { if (!this.deleting) return this.actions.resume(); }
  addFiles(files, kind = 'file') { if (!this.uploadingFiles) return this.actions.addFiles(files, kind); }

  setRequests(requests) { this.requests = requests; this.renderRequests(); }

  renderRequests() {
    const requests = this.requests.filter(request => request.machineId === this.parent?.machineId && request.threadId === this.id);
    const signature = JSON.stringify([locale(), requests]);
    if (signature === this.requestSignature || $('requests').querySelector('[data-composing]')) return;
    this.requestSignature = signature;
    renderRequestCards($('requests'), requests);
    enhanceSelects($('requests'));
  }

  answer(form) { return this.actions.answer(form); }

  resize(bottom = false) {
    $('input').style.height = 'auto';
    $('input').style.height = `${$('input').scrollHeight}px`;
    this.render(bottom);
  }

  editMessage(itemId, turnId, options) {
    const editing = this.actions.editMessage(itemId, turnId, options);
    if (!editing || options?.regenerate) return editing;
    $('conversation').querySelector('.message-edit-input')?.focus();
  }
  regenerateTurn(turnId) { return this.actions.regenerateTurn(turnId); }
  regenerateMessage(itemId, turnId) { return this.actions.regenerateMessage(itemId, turnId); }
  saveEditedMessage() { return this.actions.saveEditedMessage(); }

  bindEvents() {
    $('close').addEventListener('click', () => { this.saveDraft(); this.show(false); document.getElementById('message-input').focus(); });
    $('new').addEventListener('click', this.run(() => this.open({ fresh: true })));
    $('delete').addEventListener('click', this.run(() => this.deleteCurrent()));
    $('shared').addEventListener('toggle', this.run(async () => {
      if (!$('shared').open) return;
      if (this.hasSharedContext && !this.sharedContextLoaded) {
        await this.loadSharedContext();
      } else {
        this.sharedContextDirty = true;
        this.renderSharedContext();
        $('shared-body').scrollTop = $('shared-body').scrollHeight;
      }
    }));
    $('shared-older').addEventListener('click', this.run(() => this.loadSharedContext({ older: true })));
    this.sharedScrollLoader = bindScrollTopLoad($('shared-body'), {
      threshold: 60,
      canLoad: () => Boolean(this.id && $('shared').open && this.sharedContextNextBefore != null) && !this.sharedContextLoading,
      load: () => this.loadSharedContext({ older: true }),
      onError: error => this.error(error),
    });
    $('context').addEventListener('click', event => {
      const image = previewImageFromEvent(event);
      if (image) this.openImage(image.currentSrc || image.src, { alt: image.alt });
    });
    $('tabs').addEventListener('click', this.run(event => { const id = event.target.closest('[data-side-id]')?.dataset.sideId; if (id) return this.select(id); }));
    $('tabs').addEventListener('keydown', this.run(event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const index = this.ids.indexOf(this.id);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? this.ids.length - 1 : (index + (event.key === 'ArrowRight' ? 1 : -1) + this.ids.length) % this.ids.length;
      return this.select(this.ids[next]).then(() => $('tabs').querySelector('[aria-selected="true"]')?.focus());
    }));
    $('older').addEventListener('click', this.run(() => this.older()));
    this.scrollLoader = bindScrollTopLoad($('scroll'), {
      canLoad: () => Boolean(this.id && this.conversation.cursor) && !this.conversation.loading && !this.conversation.buffering && !this.conversation.loadingOlder,
      load: () => this.older(),
      onError: error => this.error(error),
    });
    $('form').addEventListener('submit', this.run(event => { event.preventDefault(); return this.send(); }));
    $('input').addEventListener('input', () => { this.saveDraft(); this.resize(); });
    $('agy-mode').addEventListener('change', this.run(() => this.patch({ agyMode: $('agy-mode').value })));
    $('model').addEventListener('change', this.run(() => this.patch({ model: $('model').value })));
    $('effort').addEventListener('change', this.run(() => this.patch({ effort: $('effort').value })));
    $('fast').addEventListener('click', this.run(() => this.patch({ serviceTier: composer.nextSpeedTier(this.models(), this.settings.model, this.settings.serviceTier) })));
    $('handoff').addEventListener('click', this.run(() => this.patch({ completeHandoff: true })));
    $('reload-runtime').addEventListener('click', this.run(async () => {
      if (!this.id) return;
      $('options-menu').hidePopover();
      const id = this.id;
      this.settingsSaving = true;
      this.renderControls();
      try {
        const result = await api(`${this.path}/agent-control/reload`, { method: 'POST', timeout: 60_000 });
        if (this.id === id) this.settings = result.settings;
        this.toast(result.settings?.agentControl?.reloadPending ? "空闲后自动重载运行时" : "运行时已重载");
      } finally {
        this.settingsSaving = false;
        this.renderControls();
      }
    }));
    composer.bindOptions($('options-menu'), $('options'));
    $('agent-limit').addEventListener('click', () => {
      $('options-menu').hidePopover();
      this.openModal({
        title: t("最大子代理数"), body: composer.agentLimitField(this.settings.maxSubagents, 'side-max-subagents'),
        onSubmit: async form => {
          const value = form.get('maxSubagents');
          await this.patch({ maxSubagents: value ? Number(value) : null });
          this.closeModal();
        },
      });
    });
    for (const id of ['interrupt', 'working-interrupt']) $(id).addEventListener('click', this.run(() => this.actions.interrupt()));
    for (const id of ['resume', 'working-resume']) $(id).addEventListener('click', this.run(() => this.resumeTurn()));
    $('conversation').addEventListener('click', this.run(async event => {
      const menuAction = event.target.closest('.turn-menu button');
      if (menuAction) menuAction.closest('.turn-menu').open = false;
      const image = previewImageFromEvent(event);
      if (image) return this.openImage(image.currentSrc || image.src, { alt: image.alt });
      const agent = event.target.closest('[data-open-agent]');
      if (agent) return this.openThread(this.parent.machineId, agent.dataset.openAgent);
      const forkMessage = event.target.closest('[data-fork-message]');
      if (forkMessage) {
        return this.fork({ turnId: forkMessage.closest('[data-turn-id]').dataset.turnId, lastItemId: forkMessage.dataset.forkMessage });
      }
      const regenerateMessage = event.target.closest('[data-regenerate-message]');
      if (regenerateMessage) return this.regenerateMessage(regenerateMessage.dataset.regenerateMessage, regenerateMessage.closest('[data-turn-id]').dataset.turnId);
      const fork = event.target.closest('[data-fork-turn]');
      if (fork) return this.fork({ lastTurnId: fork.dataset.forkTurn });
      const regenerate = event.target.closest('[data-regenerate-turn]');
      if (regenerate) return this.regenerateTurn(regenerate.dataset.regenerateTurn);
      const copyMessage = event.target.closest('[data-copy-message]');
      if (copyMessage) {
        const turn = this.conversation.visibleTurns.find(turn => turn.id === copyMessage.closest('[data-turn-id]').dataset.turnId);
        const item = turn.items.find(item => item.id === copyMessage.dataset.copyMessage);
        await navigator.clipboard.writeText(view.itemText(item));
        return this.toast("消息已复制");
      }
      const copy = event.target.closest('[data-copy-turn]');
      if (copy) {
        const turn = this.conversation.turns.find(turn => turn.id === copy.dataset.copyTurn);
        await navigator.clipboard.writeText(turn.items.filter(item => item.type === 'agentMessage').map(view.itemText).join('\n\n'));
        return this.toast("本轮回复已复制");
      }
      if (event.target.closest('[data-cancel-edit]')) return this.actions.cancelEdit();
      const edit = event.target.closest('[data-edit-message]');
      if (edit) return this.editMessage(edit.dataset.editMessage, edit.closest('[data-turn-id]').dataset.turnId);
    }));
    $('conversation').addEventListener('submit', this.run(event => {
      event.preventDefault();
      if (event.target.matches('[data-question-form]')) return this.answer(event.target);
      return this.saveEditedMessage();
    }));
    $('requests').addEventListener('submit', this.run(event => { event.preventDefault(); return this.answer(event.target); }));
    for (const container of [$('conversation'), $('context')]) container.addEventListener('nexus/visualization-follow-up', this.run(async event => {
      await api(`${this.path}/messages`, { method: 'POST', body: { text: event.detail.prompt, actor: 'human' } });
    }));
    $('requests').addEventListener('click', this.run(event => this.actions.respond(event.target.closest('button'))));
    for (const container of [$('requests'), $('conversation')]) bindQuestionInputs(container, () => this.render());
    $('upload-menu').addEventListener('toggle', event => {
      if (event.newState !== 'open') return;
      const rect = $('attach').getBoundingClientRect();
      $('upload-menu').style.left = `${Math.min(rect.left, innerWidth - $('upload-menu').offsetWidth - 12)}px`;
      $('upload-menu').style.top = `${rect.top - $('upload-menu').offsetHeight - 8}px`;
    });
    $('upload-menu').addEventListener('click', event => { const choice = event.target.closest('[data-side-upload]'); if (choice) { $('upload-menu').hidePopover(); $(choice.dataset.sideUpload === 'image' ? 'images' : 'files').click(); } });
    for (const kind of ['files', 'images']) $(kind).addEventListener('change', this.run(event => { const files = [...event.target.files]; event.target.value = ''; return this.addFiles(files, kind === 'images' ? 'image' : 'file'); }));
    $('input').addEventListener('paste', this.run(event => { const files = [...(event.clipboardData?.items || [])].filter(item => item.kind === 'file').map(item => item.getAsFile()); if (files.length) { event.preventDefault(); return this.addFiles(files, files.every(file => file.type.startsWith('image/')) ? 'image' : 'file'); } }));
    const area = $('form').closest('.composer-area');
    area.addEventListener('dragover', event => { if ([...event.dataTransfer.items].some(item => item.kind === 'file')) { event.preventDefault(); area.classList.add('drag-over'); } });
    area.addEventListener('dragleave', event => { if (!area.contains(event.relatedTarget)) area.classList.remove('drag-over'); });
    area.addEventListener('drop', this.run(event => {
      event.preventDefault(); area.classList.remove('drag-over');
      const files = [...event.dataTransfer.files];
      return this.addFiles(files, event.shiftKey && files.every(file => file.type.startsWith('image/')) ? 'image' : 'file');
    }));
    $('attachments').addEventListener('click', event => {
      const preview = event.target.closest('[data-side-preview]');
      if (preview) {
        const file = this.attachments.get(this.actions.key)[Number(preview.dataset.sidePreview)];
        if (file) return this.openImage(file.preview, { title: file.name, alt: file.name });
      }
      const remove = event.target.closest('[data-side-remove]');
      if (remove) { this.attachments.get(this.actions.key).splice(Number(remove.dataset.sideRemove), 1); this.render(); }
    });
  }
}
