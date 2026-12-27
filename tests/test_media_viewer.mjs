import assert from 'node:assert/strict';
import { test } from 'node:test';

const preferences = new Map([['nexus-language', 'zh-CN']]);
globalThis.localStorage = { getItem: key => preferences.get(key), setItem: (key, value) => preferences.set(key, value) };
globalThis.window = new EventTarget();
const docListeners = new Map();
globalThis.document = {
  readyState: 'complete',
  fullscreenElement: null,
  webkitFullscreenElement: null,
  addEventListener(type, fn) {
    const list = docListeners.get(type) || [];
    list.push(fn);
    docListeners.set(type, list);
  },
  removeEventListener(type, fn) {
    const list = docListeners.get(type) || [];
    docListeners.set(type, list.filter(item => item !== fn));
  },
  dispatch(type, event = {}) {
    for (const fn of [...(docListeners.get(type) || [])]) fn(event);
  },
  getElementById() { return null; },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  documentElement: { dataset: {} },
  body: null,
};

const { MIN_SCALE, MAX_SCALE } = await import('../src/nexus/static/image-viewer.js');
const {
  createVideoViewerElement,
  formatMediaTime,
  mountMediaPlayback,
  mountVideoViewer,
} = await import('../src/nexus/static/media-viewer.js');

function makeElement(tag, { width = 0, height = 0, rect = null } = {}) {
  const listeners = new Map();
  const classes = new Set();
  const attrs = new Map();
  const styleProps = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    parentNode: null,
    children: [],
    dataset: {},
    style: {
      transform: '',
      setProperty(name, value) { styleProps.set(name, String(value)); },
      getPropertyValue(name) { return styleProps.get(name) || ''; },
    },
    type: '',
    min: '',
    max: '',
    step: '',
    value: '',
    disabled: false,
    draggable: false,
    textContent: '',
    clientWidth: width,
    clientHeight: height,
    offsetWidth: width,
    offsetHeight: height,
    isConnected: true,
    // Media element properties
    currentTime: 0,
    duration: NaN,
    readyState: 0,
    paused: true,
    ended: false,
    seeking: false,
    muted: false,
    volume: 1,
    playCalls: 0,
    pauseCalls: 0,
    play() {
      this.playCalls += 1;
      this.paused = false;
      this.ended = false;
      this.dispatch('play');
      return Promise.resolve();
    },
    pause() {
      this.pauseCalls += 1;
      this.paused = true;
      this.dispatch('pause');
    },
    get className() { return [...classes].join(' '); },
    set className(value) {
      classes.clear();
      String(value || '').split(/\s+/).filter(Boolean).forEach(name => classes.add(name));
    },
    classList: {
      add(...items) { items.forEach(item => classes.add(item)); },
      remove(...items) { items.forEach(item => classes.delete(item)); },
      toggle(item, force) {
        if (force === undefined) {
          if (classes.has(item)) classes.delete(item);
          else classes.add(item);
        } else if (force) classes.add(item);
        else classes.delete(item);
      },
      contains(item) { return classes.has(item); },
    },
    set innerHTML(html) {
      this._innerHTML = html;
      this.children = [];
      const matches = [...String(html).matchAll(/<button[^>]*?(data-zoom-(?:out|reset|in))[^>]*>([\s\S]*?)<\/button>/g)];
      for (const match of matches) {
        const btn = makeElement('button');
        const attr = match[1];
        if (attr === 'data-zoom-out') btn.dataset.zoomOut = '';
        if (attr === 'data-zoom-reset') btn.dataset.zoomReset = '';
        if (attr === 'data-zoom-in') btn.dataset.zoomIn = '';
        btn.disabled = /\bdisabled\b/.test(match[0]);
        btn.textContent = match[2].replace(/<[^>]+>/g, '');
        this.append(btn);
      }
    },
    get innerHTML() { return this._innerHTML || ''; },
    setAttribute(name, value) { attrs.set(name, String(value)); },
    getAttribute(name) { return attrs.get(name) ?? null; },
    getBoundingClientRect() { return rect || { left: 0, top: 0, width: this.clientWidth, height: this.clientHeight }; },
    append(...nodes) {
      for (const node of nodes) {
        node.parentNode = this;
        this.children.push(node);
      }
    },
    contains(target) {
      for (let cur = target; cur; cur = cur.parentNode) if (cur === this) return true;
      return false;
    },
    closest(selector) {
      for (let cur = this; cur; cur = cur.parentNode) if (cur.matches(selector)) return cur;
      return null;
    },
    matches(selector) {
      return selector.split(',').some(part => {
        const token = part.trim();
        if (token.startsWith('.')) return classes.has(token.slice(1));
        const dataMatch = token.match(/^\[data-([a-z-]+)\]$/);
        if (dataMatch) {
          const camel = dataMatch[1].replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
          return camel in this.dataset;
        }
        if (token === '[hidden]') return Boolean(this.hidden);
        if (token === '[contenteditable]') return attrs.has('contenteditable');
        return token.toUpperCase() === this.tagName;
      });
    },
    querySelector(selector) {
      for (const child of this.children) {
        if (child.matches(selector)) return child;
        const nested = child.querySelector(selector);
        if (nested) return nested;
      }
      return null;
    },
    addEventListener(type, fn) {
      const list = listeners.get(type) || [];
      list.push(fn);
      listeners.set(type, list);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type) || [];
      listeners.set(type, list.filter(entry => entry !== fn));
    },
    dispatch(type, event = {}) {
      let prevented = false;
      const ev = {
        type,
        target: this,
        defaultPrevented: false,
        preventDefault() { prevented = true; this.defaultPrevented = true; },
        ...event,
      };
      for (const fn of [...(listeners.get(type) || [])]) fn(ev);
      return { event: ev, prevented };
    },
  };
  return el;
}

function setupVideoViewer({ initialTime = 0, duration = 120 } = {}) {
  const doc = { createElement: tag => makeElement(tag) };
  const video = makeElement('video', { width: 400, height: 300 });
  video.ownerDocument = doc;
  video.duration = duration;
  const scope = makeElement('div', { width: 800, height: 600 });
  const viewer = createVideoViewerElement(video, { initialTime });
  const stage = viewer.querySelector('.image-viewer-stage');
  stage.clientWidth = 800;
  stage.clientHeight = 600;
  stage.getBoundingClientRect = () => ({ left: 0, top: 0, width: 800, height: 600 });
  scope.append(viewer);
  const progressEvents = [];
  const playback = mountMediaPlayback(video, {
    initialTime,
    onProgress: (time, opts) => progressEvents.push({ time, ...opts }),
  });
  const controller = mountVideoViewer(viewer, { scope, playback });
  return { scope, viewer, stage, video, playback, controller, progressEvents };
}

test('formatMediaTime formats seconds cleanly with optional hours', () => {
  assert.equal(formatMediaTime(0), '0:00');
  assert.equal(formatMediaTime(65.9), '1:05');
  assert.equal(formatMediaTime(3661), '1:01:01');
  assert.equal(formatMediaTime(NaN), '0:00');
  assert.equal(formatMediaTime(-5), '0:00');
});

test('mountMediaPlayback preserves pending restore before metadata, retries when seek is deferred, and resets on ended', () => {
  const audio = makeElement('audio');
  const reports = [];
  const playback = mountMediaPlayback(audio, {
    initialTime: 42.5,
    onProgress: (time, opts) => reports.push({ time, ...opts }),
  });

  // Before loadedmetadata, getPosition keeps 42.5 and initial timeupdate(0) does not overwrite it.
  assert.equal(playback.getPosition(), 42.5);
  audio.dispatch('timeupdate');
  assert.equal(playback.getPosition(), 42.5);
  assert.equal(reports.length, 0);

  // Simulate Safari deferring seek on loadedmetadata (currentTime setter ignored until canplay).
  let allowSeek = false;
  let internalTime = 0;
  Object.defineProperty(audio, 'currentTime', {
    get() { return internalTime; },
    set(val) { if (allowSeek) internalTime = val; },
    configurable: true,
  });
  audio.readyState = 1;
  audio.duration = 180;
  audio.dispatch('loadedmetadata');
  assert.equal(internalTime, 0);
  assert.equal(playback.getPosition(), 42.5);

  // Once canplay fires and seeking works, position restores to 42.5.
  allowSeek = true;
  audio.readyState = 3;
  audio.dispatch('canplay');
  assert.equal(internalTime, 42.5);
  assert.equal(playback.getPosition(), 42.5);

  // Advancing playback and pausing saves immediately.
  internalTime = 77.25;
  audio.dispatch('pause');
  assert.equal(reports.at(-1).time, 77.25);
  assert.equal(reports.at(-1).immediate, true);

  // Reaching the end resets saved progress to 0.
  audio.ended = true;
  internalTime = 180;
  audio.dispatch('ended');
  assert.equal(playback.getPosition(), 0);
  assert.equal(reports.at(-1).time, 0);

  // Teardown after destroy must not overwrite saved progress.
  playback.destroy();
  const count = reports.length;
  audio.dispatch('pause');
  assert.equal(reports.length, count);
});

test('video viewer scopes zoom and pan to the video element while keeping playback controls accessible', () => {
  const { scope, viewer, stage, video, playback, controller } = setupVideoViewer({ initialTime: 30, duration: 120 });

  // Before metadata loads, current time displays restored timestamp without flashing 0:00.
  assert.equal(viewer.querySelector('[data-video-current]').textContent, '0:30');
  assert.equal(viewer.querySelector('[data-video-duration]').textContent, '2:00');

  // Trackpad pinch (ctrlKey + wheel) anywhere in preview prevents browser zoom and scales only <video>.
  const pinch = scope.dispatch('wheel', { target: scope, ctrlKey: true, deltaY: -60, deltaMode: 0, clientX: 400, clientY: 300 });
  assert.equal(pinch.prevented, true);
  assert.ok(controller.getState().scale > 1.5);
  assert.match(video.style.transform, /scale\(/);
  assert.equal(viewer.dataset.zoomed, 'true');

  // Zoom controls stay outside the stage and are never transformed.
  const controls = viewer.querySelector('.video-controls');
  assert.equal(controls.style.transform, '');

  // Ctrl + / - / 0 still zooms the video even when focus is on the seek range slider.
  const seek = viewer.querySelector('[data-video-seek]');
  const zoomInKey = new Event('keydown', { cancelable: true });
  Object.assign(zoomInKey, { key: '+', ctrlKey: true });
  Object.defineProperty(zoomInKey, 'target', { value: seek });
  globalThis.window.dispatchEvent(zoomInKey);
  assert.equal(zoomInKey.defaultPrevented, true);

  const resetKey = new Event('keydown', { cancelable: true });
  Object.assign(resetKey, { key: '0', ctrlKey: true });
  Object.defineProperty(resetKey, 'target', { value: seek });
  globalThis.window.dispatchEvent(resetKey);
  assert.equal(resetKey.defaultPrevented, true);
  assert.equal(controller.getState().scale, MIN_SCALE);

  // Double-clicking stage zooms to 2.5x without toggling playback.
  stage.dispatch('pointerdown', { pointerId: 1, pointerType: 'mouse', button: 0, clientX: 400, clientY: 300 });
  stage.dispatch('pointerup', { pointerId: 1, pointerType: 'mouse', button: 0, detail: 1, clientX: 400, clientY: 300 });
  stage.dispatch('pointerdown', { pointerId: 1, pointerType: 'mouse', button: 0, clientX: 400, clientY: 300 });
  stage.dispatch('pointerup', { pointerId: 1, pointerType: 'mouse', button: 0, detail: 2, clientX: 400, clientY: 300 });
  stage.dispatch('dblclick', { clientX: 400, clientY: 300, timeStamp: 1000 });
  assert.equal(controller.getState().scale, 2.5);
  assert.equal(video.playCalls, 0);

  // Play, seek, mute, and volume controls work while zoomed in.
  const toggleBtn = viewer.querySelector('[data-video-toggle]');
  toggleBtn.dispatch('click');
  assert.equal(video.paused, false);
  assert.equal(toggleBtn.getAttribute('aria-label'), '暂停');

  video.readyState = 1;
  video.dispatch('loadedmetadata');
  assert.equal(video.currentTime, 30);
  assert.equal(seek.disabled, false);

  seek.value = '500';
  seek.dispatch('input');
  assert.equal(video.currentTime, 60);
  assert.equal(playback.getPosition(), 60);
  assert.equal(viewer.querySelector('[data-video-current]').textContent, '1:00');

  const muteBtn = viewer.querySelector('[data-video-mute]');
  muteBtn.dispatch('click');
  assert.equal(video.muted, true);
  assert.equal(muteBtn.getAttribute('aria-label'), '取消静音');

  const zoomIn = viewer.querySelector('[data-zoom-in]');
  for (let i = 0; i < 20; i++) zoomIn.dispatch('click');
  assert.equal(controller.getState().scale, MAX_SCALE);

  controller.destroy();
  playback.destroy();
});
