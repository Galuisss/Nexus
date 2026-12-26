import assert from 'node:assert/strict';
import { test } from 'node:test';

const preferences = new Map([['nexus-language', 'zh-CN']]);
globalThis.localStorage = { getItem: key => preferences.get(key), setItem: (key, value) => preferences.set(key, value) };
globalThis.window = new EventTarget();
globalThis.document = {
  readyState: 'complete',
  addEventListener() {},
  getElementById() { return null; },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  documentElement: { dataset: {} },
};

const { createImageViewerElement, mountImageViewer, MIN_SCALE, MAX_SCALE } = await import('../src/nexus/static/image-viewer.js');

function makeElement(tag, { width = 0, height = 0, rect = null } = {}) {
  const listeners = new Map();
  const classes = new Set();
  const attrs = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    parentNode: null,
    children: [],
    dataset: {},
    style: {},
    disabled: false,
    draggable: false,
    textContent: '',
    clientWidth: width,
    clientHeight: height,
    offsetWidth: width,
    offsetHeight: height,
    isConnected: true,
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
        if (token === '[data-zoom-out]') return 'zoomOut' in this.dataset;
        if (token === '[data-zoom-reset]') return 'zoomReset' in this.dataset;
        if (token === '[data-zoom-in]') return 'zoomIn' in this.dataset;
        if (token === '[hidden]') return Boolean(this.hidden);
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

function setupViewer(options = {}) {
  const doc = { createElement: tag => makeElement(tag) };
  const image = makeElement('img', { width: 400, height: 300 });
  image.ownerDocument = doc;
  const scope = makeElement('dialog', { width: 800, height: 600 });
  const viewer = createImageViewerElement(image);
  const stage = viewer.querySelector('.image-viewer-stage');
  stage.clientWidth = 800;
  stage.clientHeight = 600;
  stage.getBoundingClientRect = () => ({ left: 0, top: 0, width: 800, height: 600 });
  scope.append(viewer);
  const controller = mountImageViewer(viewer, { scope, ...options });
  return { scope, viewer, stage, image, controller };
}

test('wheel, trackpad pinch, touchmove, and Safari gesture events prevent app zoom and scale only the image', () => {
  const { scope, viewer, stage, image, controller } = setupViewer({ captureKeyboard: true });

  // Trackpad pinch (ctrlKey + wheel) anywhere inside modal prevents browser zoom and zooms image.
  const pinch = scope.dispatch('wheel', { target: scope, ctrlKey: true, deltaY: -50, deltaMode: 0, clientX: 500, clientY: 300 });
  assert.equal(pinch.prevented, true);
  const s1 = controller.getState();
  assert.ok(s1.scale > 1.5 && s1.scale < 2.0, `unexpected scale: ${s1.scale}`);
  assert.match(image.style.transform, /scale\(/);
  assert.equal(viewer.dataset.zoomed, 'true');

  // Two-finger touchmove prevents native page pinch zoom.
  const tm = scope.dispatch('touchmove', { target: scope, touches: [{ clientX: 100, clientY: 100 }, { clientX: 200, clientY: 200 }] });
  assert.equal(tm.prevented, true);

  // Safari gesturestart/gesturechange prevents native page zoom and scales image.
  const gs = scope.dispatch('gesturestart', { target: stage });
  assert.equal(gs.prevented, true);
  const gc = scope.dispatch('gesturechange', { target: stage, scale: 1.5, clientX: 400, clientY: 300 });
  assert.equal(gc.prevented, true);
  assert.ok(controller.getState().scale > s1.scale);

  // Zooming out clamps cleanly back to MIN_SCALE and resets transform.
  for (let i = 0; i < 20; i++) {
    scope.dispatch('wheel', { target: stage, deltaY: 200, deltaMode: 0, clientX: 400, clientY: 300 });
  }
  assert.deepEqual(controller.getState(), { scale: MIN_SCALE, tx: 0, ty: 0 });
  assert.equal(image.style.transform, '');
  assert.equal(viewer.dataset.zoomed, 'false');

  controller.destroy();
});

test('two-finger pointer pinch, pan clamping, double-click, controls, and keyboard shortcuts stay scoped to the image', () => {
  const { viewer, stage, image, controller } = setupViewer({ captureKeyboard: true, allowUnzoomedDrag: true });

  // At 1x with allowUnzoomedDrag, file drag-out remains enabled.
  assert.equal(image.draggable, true);

  // Two-finger pointer pinch from 100px apart to 250px apart -> 2.5x zoom.
  stage.dispatch('pointerdown', { pointerId: 1, pointerType: 'touch', clientX: 350, clientY: 300 });
  stage.dispatch('pointerdown', { pointerId: 2, pointerType: 'touch', clientX: 450, clientY: 300 });
  stage.dispatch('pointermove', { pointerId: 1, pointerType: 'touch', clientX: 275, clientY: 300 });
  stage.dispatch('pointermove', { pointerId: 2, pointerType: 'touch', clientX: 525, clientY: 300 });
  assert.ok(Math.abs(controller.getState().scale - 2.5) < 0.05);
  assert.equal(image.draggable, false);

  // Lift one finger and drag with remaining finger -> pans within bounds.
  stage.dispatch('pointerup', { pointerId: 2, pointerType: 'touch', clientX: 525, clientY: 300 });
  stage.dispatch('pointermove', { pointerId: 1, pointerType: 'touch', clientX: 1275, clientY: 1300 });
  stage.dispatch('pointerup', { pointerId: 1, pointerType: 'touch', clientX: 1275, clientY: 1300 });
  const panned = controller.getState();
  // Base image 400x300 at 2.5x = 1000x750 inside 800x600 stage -> maxTx = 100, maxTy = 75.
  assert.ok(Math.abs(panned.tx - 100) < 0.5, `expected clamped tx=100, got ${panned.tx}`);
  assert.ok(Math.abs(panned.ty - 75) < 0.5, `expected clamped ty=75, got ${panned.ty}`);

  // Ctrl + 0 resets zoom and prevents browser zoom shortcut.
  const resetEvent = new Event('keydown', { cancelable: true });
  Object.assign(resetEvent, { key: '0', ctrlKey: true });
  globalThis.window.dispatchEvent(resetEvent);
  assert.equal(resetEvent.defaultPrevented, true);
  assert.equal(controller.getState().scale, MIN_SCALE);
  assert.equal(image.draggable, true);

  // Double-click zooms in to 2.5x, second double-click resets to 1x.
  stage.dispatch('dblclick', { clientX: 400, clientY: 300, timeStamp: 1000 });
  assert.equal(controller.getState().scale, 2.5);
  stage.dispatch('dblclick', { clientX: 400, clientY: 300, timeStamp: 1500 });
  assert.equal(controller.getState().scale, MIN_SCALE);

  // Zoom-in button clamps at MAX_SCALE and updates label.
  const zoomIn = viewer.querySelector('[data-zoom-in]');
  const zoomReset = viewer.querySelector('[data-zoom-reset]');
  for (let i = 0; i < 20; i++) zoomIn.dispatch('click');
  assert.equal(controller.getState().scale, MAX_SCALE);
  assert.equal(zoomIn.disabled, true);
  assert.equal(zoomReset.textContent, '800%');

  // After destroy, keyboard shortcuts are no longer intercepted.
  controller.destroy();
  const afterDestroy = new Event('keydown', { cancelable: true });
  Object.assign(afterDestroy, { key: '+', ctrlKey: true });
  globalThis.window.dispatchEvent(afterDestroy);
  assert.equal(afterDestroy.defaultPrevented, false);
});
