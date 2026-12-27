import assert from 'node:assert/strict';
import { test } from 'node:test';

function makeElement(id = '') {
  const classes = new Set();
  return {
    id,
    hidden: false,
    disabled: false,
    innerHTML: '',
    textContent: '',
    dataset: {},
    style: {},
    classList: {
      add: (...names) => names.forEach(name => classes.add(name)),
      remove: (...names) => names.forEach(name => classes.delete(name)),
      toggle: (name, force) => (force ?? !classes.has(name) ? classes.add(name) : classes.delete(name)),
      contains: name => classes.has(name),
    },
    addEventListener() {},
    setAttribute() {},
    getAttribute() { return ''; },
    removeAttribute() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    append() {},
    remove() {},
    matches() { return false; },
    contains() { return false; },
    hidePopover() {},
  };
}

const elements = new Map();
const getEl = id => {
  if (!elements.has(id)) elements.set(id, makeElement(id));
  return elements.get(id);
};

const storage = new Map([['nexus-language', 'zh-CN']]);
globalThis.localStorage = {
  getItem: key => storage.get(key) ?? null,
  setItem: (key, value) => storage.set(key, String(value)),
  removeItem: key => storage.delete(key),
};
globalThis.window = Object.assign(new EventTarget(), {
  visualViewport: new EventTarget(),
});
globalThis.location = { protocol: 'http:', host: '127.0.0.1:8765' };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.ResizeObserver = class { observe() {} };
globalThis.MutationObserver = class { observe() {} };
globalThis.document = {
  readyState: 'loading',
  hidden: false,
  body: makeElement('body'),
  documentElement: { dataset: {} },
  addEventListener() {},
  getElementById: getEl,
  createElement: tag => makeElement(tag),
  querySelector() { return null; },
  querySelectorAll() { return []; },
};

const { TerminalBrowser } = await import('../src/nexus/static/terminals.js');

function createBrowser(initialItems) {
  let items = initialItems.map(item => ({ ...item }));
  const requests = [];
  globalThis.fetch = async (url, options = {}) => {
    requests.push({ url, method: options.method || 'GET' });
    if (options.method === 'DELETE') {
      const id = decodeURIComponent(url.split('/').pop());
      items = items.filter(item => item.id !== id);
      return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    if (url.endsWith('/terminals')) {
      return new Response(JSON.stringify({ data: items }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    throw new Error(`Unexpected fetch: ${options.method || 'GET'} ${url}`);
  };
  const navigated = [];
  const toasts = [];
  const browser = new TerminalBrowser({
    toast: (msg, isError) => toasts.push({ msg, isError }),
    onNavigate: id => navigated.push(id),
    onOpen: () => {},
    onOpenNavigation: () => {},
    onOpenThread: () => {},
  });
  browser.visible = true;
  browser.items = items.map(item => ({ ...item }));
  return { browser, navigated, requests, toasts };
}

test('deleting the active terminal clears selection instead of entering the next terminal', async () => {
  const { browser, navigated } = createBrowser([
    { id: 't1', name: '终端 1', machineId: 'local', cwd: '/a', status: 'running' },
    { id: 't2', name: '终端 2', machineId: 'local', cwd: '/b', status: 'running' },
  ]);
  browser.selected = 't1';
  localStorage.setItem('nexus-terminal', 't1');
  getEl('terminals-workspace').classList.add('terminal-selected');
  let selectedNext = null;
  browser.select = id => { selectedNext = id; };

  await browser.remove('t1');

  assert.equal(browser.selected, null);
  assert.equal(selectedNext, null);
  assert.equal(localStorage.getItem('nexus-terminal'), null);
  assert.equal(getEl('terminal-view').hidden, true);
  assert.equal(getEl('terminal-empty').hidden, false);
  assert.equal(getEl('terminals-workspace').classList.contains('terminal-selected'), false);
  assert.deepEqual(navigated, [null]);
});

test('deleting a terminal from the list with none selected does not enter another terminal', async () => {
  const { browser } = createBrowser([
    { id: 't1', name: '终端 1', machineId: 'local', cwd: '/a', status: 'running' },
    { id: 't2', name: '终端 2', machineId: 'local', cwd: '/b', status: 'running' },
  ]);
  browser.selected = null;
  let selectedNext = null;
  browser.select = id => { selectedNext = id; };

  await browser.remove('t2');

  assert.equal(browser.selected, null);
  assert.equal(selectedNext, null);
  assert.deepEqual(browser.items.map(item => item.id), ['t1']);
});

test('deleting a different terminal keeps the current terminal selected', async () => {
  const { browser } = createBrowser([
    { id: 't1', name: '终端 1', machineId: 'local', cwd: '/a', status: 'running' },
    { id: 't2', name: '终端 2', machineId: 'local', cwd: '/b', status: 'running' },
  ]);
  browser.selected = 't1';
  localStorage.setItem('nexus-terminal', 't1');
  let selectedNext = null;
  browser.select = id => { selectedNext = id; };

  await browser.remove('t2');

  assert.equal(browser.selected, 't1');
  assert.equal(selectedNext, null);
  assert.equal(localStorage.getItem('nexus-terminal'), 't1');
  assert.deepEqual(browser.items.map(item => item.id), ['t1']);
});
