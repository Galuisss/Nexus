import assert from 'node:assert/strict';
import { test } from 'node:test';

const preferences = new Map([['nexus-language', 'zh-CN']]);
globalThis.localStorage = { getItem: key => preferences.get(key), setItem: (key, value) => preferences.set(key, value) };
globalThis.window = Object.assign(new EventTarget(), {
  confirm: () => true,
});
globalThis.requestAnimationFrame = cb => { cb(); return 0; };
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });

function makeNode(tag = 'div') {
  const listeners = new Map();
  const classes = new Set();
  const node = {
    tagName: tag.toUpperCase(),
    className: '',
    innerHTML: '',
    textContent: '',
    value: '',
    hidden: false,
    disabled: false,
    controls: false,
    preload: '',
    playsInline: false,
    src: '',
    srcdoc: '',
    href: '',
    title: '',
    draggable: false,
    referrerPolicy: '',
    style: {},
    attributes: new Map(),
    isConnected: true,
    paused: false,
    loadCalls: 0,
    pauseCalls: 0,
    dataset: {},
    children: [],
    parentElement: null,
    classList: {
      add(...items) { items.forEach(item => classes.add(item)); },
      remove(...items) { items.forEach(item => classes.delete(item)); },
      contains(item) { return classes.has(item); },
    },
    addEventListener(type, fn, opts) {
      const list = listeners.get(type) || [];
      list.push({ fn, once: Boolean(opts?.once) });
      listeners.set(type, list);
    },
    dispatch(type, event = {}) {
      const list = listeners.get(type) || [];
      listeners.set(type, list.filter(entry => !entry.once));
      for (const entry of list) entry.fn(event);
    },
    append(...items) {
      for (const item of items) {
        if (item && typeof item === 'object') item.parentElement = this;
        this.children.push(item);
      }
    },
    remove() {
      if (!this.parentElement) return;
      this.parentElement.children = this.parentElement.children.filter(child => child !== this);
      this.parentElement = null;
    },
    contains(other) {
      if (other === this) return true;
      return (this.children || []).some(child => child === other || child.contains?.(other));
    },
    closest() { return null; },
    replaceChildren(...items) { this.children = [...items]; this.innerHTML = ''; },
    setAttribute(name, value) { this.attributes.set(name, String(value)); },
    getAttribute(name) { return this.attributes.get(name) ?? null; },
    removeAttribute(name) {
      this.attributes.delete(name);
      if (name === 'src') this.src = '';
      if (name === 'href') this.href = '';
    },
    pause() { this.paused = true; this.pauseCalls += 1; },
    load() { this.loadCalls += 1; },
    getClientRects() { return []; },
    scrollTo() {},
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
    querySelectorAll(selector) {
      const tags = selector.split(',').map(part => part.trim().toUpperCase());
      const matches = [];
      const walk = current => {
        for (const child of current.children || []) {
          if (tags.includes(child.tagName)) matches.push(child);
          walk(child);
        }
      };
      walk(this);
      return matches;
    },
  };
  return node;
}

const elements = new Map();
const getEl = id => {
  if (!elements.has(id)) elements.set(id, makeNode('div'));
  return elements.get(id);
};

globalThis.document = {
  readyState: 'complete',
  fonts: { ready: Promise.resolve() },
  documentElement: { dataset: {} },
  body: makeNode('body'),
  addEventListener() {},
  getElementById: getEl,
  querySelector() { return null; },
  querySelectorAll() { return []; },
  createElement: makeNode,
};

const { FileBrowser } = await import('../src/nexus/static/file-browser.js');

function createBrowser() {
  elements.clear();
  const browser = Object.create(FileBrowser.prototype);
  browser.machineId = 'local';
  browser.machines = [{ id: 'local', transport: 'local' }, { id: 'remote', transport: 'ssh' }];
  browser.histories = new Map([['local', { entries: [{ path: '/tmp', file: null }], index: 0 }]]);
  browser.positions = new Map();
  browser.paths = new Map([['local', '/tmp']]);
  browser.entries = [];
  browser.navigation = 1;
  browser.objectUrl = null;
  browser.file = null;
  browser.email = null;
  browser.text = '';
  browser.draft = '';
  browser.editing = false;
  browser.editable = false;
  browser.saving = false;
  browser.path = '/tmp';
  browser.parent = '/';
  browser.draggingOut = false;
  browser.dropTarget = null;
  browser.draggedElement = null;
  browser.uploadQueue = [];
  browser.uploading = false;
  browser.uploadAbort = null;
  browser.uploadShowTimer = null;
  browser.onNavigate = () => {};
  browser.toasts = [];
  browser.toast = (message, error = false) => browser.toasts.push({ message, error });
  browser.modals = [];
  browser.openModal = options => browser.modals.push(options);
  browser.closeModal = () => { browser.modalClosed = true; };
  return browser;
}

test('renderPreview shows download view with filename for unsupported binary files', () => {
  const browser = createBrowser();
  const file = { name: 'archive.zip', path: '/tmp/archive.zip', size: 1024 };
  browser.renderPreview(file, { kind: 'download' }, false);

  assert.equal(getEl('files-workspace').classList.contains('previewing'), true);
  assert.equal(getEl('files-preview-toolbar').hidden, false);
  assert.equal(getEl('files-preview-name').textContent, 'archive.zip');
  assert.equal(getEl('files-preview-download').dataset.downloadPath, '/tmp/archive.zip');
  const html = getEl('files-preview-content').innerHTML;
  assert.match(html, /<span>archive\.zip<\/span>/);
  assert.doesNotMatch(html, /操作失败/);
  assert.match(html, /data-download-path="\/tmp\/archive\.zip"/);
  assert.match(html, /下载文件/);
});

test('renderPreview formats oversized download message and preview errors without throwing', () => {
  const browser = createBrowser();
  const big = { name: 'dump.bin', path: '/tmp/dump.bin', size: 5 * 1024 * 1024 };
  browser.renderPreview(big, { kind: 'download', message: '文件超过 2 MiB' }, false);
  assert.match(getEl('files-preview-content').innerHTML, /文件超过 2 MiB/);
  assert.match(getEl('files-preview-content').innerHTML, /data-download-path="\/tmp\/dump\.bin"/);

  browser.renderPreview(
    { name: 'missing.bin', path: '/tmp/missing.bin' },
    { kind: 'error', message: new Error('找不到文件') },
    false,
  );
  assert.match(getEl('files-preview-content').innerHTML, /files-preview-error/);
  assert.match(getEl('files-preview-content').innerHTML, /找不到文件/);
});

test('readPreview streams local audio/video with Range probe and buffers SSH media', async () => {
  const browser = createBrowser();
  const requests = [];
  globalThis.fetch = async (url, init = {}) => {
    requests.push({ url, init });
    if (String(url).includes('/machines/local/')) {
      return new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/100' } });
    }
    return new Response(new Uint8Array([1, 2, 3, 4]), {
      status: 200,
      headers: { 'Content-Length': '4', 'Content-Type': 'audio/mpeg' },
    });
  };

  const localVideo = await browser.readPreview('local', { name: 'clip.mp4', path: '/tmp/clip.mp4', size: 100 });
  assert.equal(localVideo.kind, 'video');
  assert.match(localVideo.src, /\/api\/machines\/local\/files\/download\?path=%2Ftmp%2Fclip\.mp4&preview=true/);
  assert.equal(requests[0].init.headers.Range, 'bytes=0-0');

  const sshAudio = await browser.readPreview('remote', { name: 'song.mp3', path: '/tmp/song.mp3', size: 4 });
  assert.equal(sshAudio.kind, 'audio');
  assert.match(sshAudio.src, /^blob:/);
  assert.equal(sshAudio.objectUrl, sshAudio.src);
  URL.revokeObjectURL(sshAudio.objectUrl);

  globalThis.fetch = async () => new Response('', { status: 416 });
  const emptyAudio = await browser.readPreview('local', { name: 'empty.mp3', path: '/tmp/empty.mp3', size: 0 });
  assert.deepEqual(emptyAudio, { kind: 'download' });
});

test('audio/video preview plays with controls, pauses on hide, and falls back to download on error', () => {
  const browser = createBrowser();
  const audioFile = { name: 'track.mp3', path: '/tmp/track.mp3' };
  browser.renderPreview(audioFile, { kind: 'audio', src: '/api/machines/local/files/download?path=%2Ftmp%2Ftrack.mp3&preview=true' }, false);

  const audio = getEl('files-preview-content').querySelector('audio');
  assert.ok(audio);
  assert.equal(audio.controls, true);
  assert.equal(audio.preload, 'metadata');
  assert.match(audio.src, /track\.mp3/);

  browser.hide();
  assert.equal(audio.pauseCalls, 1);

  audio.dispatch('error');
  assert.match(getEl('files-preview-content').innerHTML, /data-download-path="\/tmp\/track\.mp3"/);
  assert.match(getEl('files-preview-content').innerHTML, /下载文件/);

  const videoFile = { name: 'movie.mp4', path: '/tmp/movie.mp4' };
  browser.renderPreview(videoFile, { kind: 'video', src: '/api/machines/local/files/download?path=%2Ftmp%2Fmovie.mp4&preview=true' }, false);
  const video = getEl('files-preview-content').querySelector('video');
  assert.ok(video);
  assert.equal(video.controls, true);
  assert.equal(video.playsInline, true);

  browser.resetPreview();
  assert.equal(video.pauseCalls, 1);
  assert.equal(video.src, '');
  assert.equal(video.loadCalls, 1);
});

test('HTML preview renders in sandboxed iframe without allow-same-origin, supports open-in-browser and live draft', async () => {
  const browser = createBrowser();
  globalThis.fetch = async (url, init = {}) => {
    if (String(url).includes('/files/preview-session') && init.method === 'POST') {
      return new Response(JSON.stringify({
        url: '/api/preview/tok123/pages/index.html',
        root: '/tmp/proj',
        path: '/tmp/proj/pages/index.html',
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    return new Response('<html><head></head><body><h1>Hi</h1></body></html>', {
      status: 200,
      headers: { 'Content-Type': 'text/html; charset=utf-8' },
    });
  };

  const file = { name: 'index.html', path: '/tmp/proj/pages/index.html', size: 49 };
  const preview = await browser.readPreview('local', file);
  assert.equal(preview.kind, 'text');
  assert.equal(preview.htmlUrl, '/api/preview/tok123/pages/index.html');

  browser.renderPreview(file, preview, false);
  const frame = getEl('files-preview-content').querySelector('iframe');
  assert.ok(frame);
  const sandbox = frame.getAttribute('sandbox');
  assert.match(sandbox, /\ballow-scripts\b/);
  assert.doesNotMatch(sandbox, /\ballow-same-origin\b/);
  assert.equal(frame.referrerPolicy, 'no-referrer');
  assert.match(frame.src, /^\/api\/preview\/tok123\/pages\/index\.html\?v=/);
  assert.equal(getEl('files-preview-open').hidden, false);
  assert.equal(getEl('files-preview-open').href, '/api/preview/tok123/pages/index.html');
  assert.equal(getEl('files-preview-mode').hidden, false);

  // Switch to source edit, modify draft, and switch back to live draft preview.
  browser.draft = '<html><head></head><body><h1>Edited</h1></body></html>';
  browser.editing = true;
  browser.source = false;
  browser.renderText();
  const draftFrame = getEl('files-preview-content').querySelector('iframe');
  assert.ok(draftFrame);
  assert.match(draftFrame.srcdoc, /<base href="http:\/\/localhost\/api\/preview\/tok123\/pages\/index\.html">/);
  assert.match(draftFrame.srcdoc, /Edited/);

  browser.resetPreview();
  assert.equal(getEl('files-preview-open').hidden, true);
  assert.equal(getEl('files-preview-open').href, '');
});

test('renderEntries marks only files draggable and drag-out populates DownloadURL without activating drop zone', () => {
  const browser = createBrowser();
  browser.entries = [
    { name: 'docs', path: '/tmp/docs', isDirectory: true },
    { name: 'report.pdf', path: '/tmp/report.pdf', isDirectory: false, mimeType: 'application/pdf' },
  ];
  browser.renderEntries();
  const listHtml = getEl('files-list').innerHTML;
  assert.match(listHtml, /data-file-entry="0" class="files-entry/);
  assert.match(listHtml, /data-file-entry="1" draggable="true" class="files-entry/);

  browser.setupDragAndDrop();

  const fileRow = makeNode('div');
  fileRow.dataset.fileEntry = '1';
  fileRow.closest = selector => (selector === '[data-file-entry]' ? fileRow : null);
  const stored = new Map();
  let dragImageSet = false;
  const dataTransfer = {
    effectAllowed: '',
    types: ['Files'],
    setData(type, value) { stored.set(type, value); },
    setDragImage() { dragImageSet = true; },
  };
  getEl('files-list').dispatch('dragstart', { target: fileRow, dataTransfer, preventDefault() {} });

  assert.equal(browser.draggingOut, true);
  assert.equal(fileRow.classList.contains('dragging'), true);
  assert.equal(dragImageSet, true);
  assert.equal(dataTransfer.effectAllowed, 'copy');
  assert.match(stored.get('DownloadURL'), /^application\/pdf:report\.pdf:http:\/\/localhost\/api\/machines\/local\/files\/download\?path=%2Ftmp%2Freport\.pdf$/);

  // While dragging a file out of Nexus, hovering over the workspace must not trigger the upload drop zone.
  let prevented = false;
  getEl('files-workspace').dispatch('dragover', {
    target: getEl('files-list'),
    dataTransfer: { types: ['Files'], items: [{ kind: 'file' }] },
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, false);
  assert.equal(getEl('files-workspace').classList.contains('drag-active'), false);

  getEl('files-workspace').dispatch('dragend', {});
  assert.equal(browser.draggingOut, false);
  assert.equal(fileRow.classList.contains('dragging'), false);
});

test('external file drag highlights list or hovered folder, uploads dropped files without preview flicker, and handles 409 overwrite', async () => {
  const browser = createBrowser();
  browser.entries = [
    { name: 'docs', path: '/tmp/docs', isDirectory: true },
    { name: 'open.txt', path: '/tmp/open.txt', isDirectory: false },
  ];
  browser.file = browser.entries[1];
  browser.setupDragAndDrop();

  const folderRow = makeNode('div');
  folderRow.dataset.fileEntry = '0';
  folderRow.closest = selector => (selector === '[data-file-entry]' ? folderRow : null);

  const dragData = { types: ['Files'], items: [{ kind: 'file' }], dropEffect: '' };
  getEl('files-workspace').dispatch('dragover', {
    target: folderRow,
    dataTransfer: dragData,
    preventDefault() {},
  });
  assert.equal(dragData.dropEffect, 'copy');
  assert.equal(getEl('files-workspace').classList.contains('drag-active'), true);
  assert.equal(folderRow.classList.contains('drop-target'), true);
  assert.equal(getEl('files-drop-indicator').hidden, false);
  assert.match(getEl('files-drop-indicator').innerHTML, /上传到 docs/);

  // Dropping onto the folder uploads into /tmp/docs and refreshes without replacing unrelated preview.
  const uploads = [];
  const navigates = [];
  browser.navigate = async (dest, opts) => { navigates.push({ dest, opts }); return true; };
  globalThis.fetch = async (url, init) => {
    uploads.push({ url, body: init.body });
    return new Response(JSON.stringify({
      machineId: 'local',
      directory: '/tmp/docs',
      files: [{ name: 'hello.txt', path: '/tmp/docs/hello.txt' }],
    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  };

  getEl('files-workspace').dispatch('drop', {
    target: folderRow,
    dataTransfer: {
      types: ['Files'],
      files: [new File(['hello'], 'hello.txt')],
    },
    preventDefault() {},
  });
  await new Promise(resolve => setTimeout(resolve, 10));

  assert.equal(getEl('files-workspace').classList.contains('drag-active'), false);
  assert.equal(folderRow.classList.contains('drop-target'), false);
  assert.equal(uploads.length, 1);
  assert.equal(uploads[0].body.get('directory'), '/tmp/docs');
  assert.equal(navigates.length, 1);
  assert.equal(navigates[0].opts.refreshPreview, false);
  assert.deepEqual(browser.toasts.at(-1), {
    message: { messageTemplate: '已上传 {0}', messageValues: ['hello.txt'] },
    error: false,
  });

  // Dropping a conflicting file (409) opens overwrite confirmation and retries with overwrite=true.
  let attempt = 0;
  globalThis.fetch = async (url, init) => {
    attempt += 1;
    if (attempt === 1) {
      return new Response(JSON.stringify({
        error: { message: '文件已存在：/tmp/open.txt', messageTemplate: '文件已存在：{0}', messageValues: ['/tmp/open.txt'] },
      }), { status: 409, headers: { 'Content-Type': 'application/json' } });
    }
    uploads.push({ url, body: init.body });
    return new Response(JSON.stringify({
      machineId: 'local',
      directory: '/tmp',
      files: [{ name: 'open.txt', path: '/tmp/open.txt' }],
    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  };

  await browser.handleDrop('local', '/tmp', { entries: [], files: [new File(['v2'], 'open.txt')] });
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(browser.modals.length, 1);
  assert.equal(browser.modals[0].submitLabel, '覆盖');

  browser.modals[0].onSubmit();
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(browser.modalClosed, true);
  assert.equal(uploads.at(-1).body.get('overwrite'), 'true');
  assert.equal(navigates.at(-1).opts.refreshPreview, true);
});
