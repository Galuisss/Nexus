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
    get className() { return [...classes].join(' '); },
    set className(value) {
      classes.clear();
      String(value || '').split(/\s+/).filter(Boolean).forEach(item => classes.add(item));
    },
    innerHTML: '',
    textContent: '',
    value: '',
    type: '',
    hidden: false,
    disabled: false,
    readOnly: false,
    controls: false,
    preload: '',
    playsInline: false,
    src: '',
    srcdoc: '',
    href: '',
    title: '',
    draggable: false,
    referrerPolicy: '',
    scrollTop: 0,
    scrollLeft: 0,
    selectionStart: 0,
    selectionEnd: 0,
    focusCalls: 0,
    lastFocusOptions: null,
    style: {
      setProperty(name, value) { this[name] = String(value); },
      getPropertyValue(name) { return this[name] || ''; },
    },
    clientWidth: 800,
    clientHeight: 600,
    offsetWidth: 400,
    offsetHeight: 300,
    attributes: new Map(),
    isConnected: true,
    paused: true,
    ended: false,
    seeking: false,
    muted: false,
    volume: 1,
    currentTime: 0,
    duration: NaN,
    readyState: 0,
    loadCalls: 0,
    pauseCalls: 0,
    playCalls: 0,
    dataset: {},
    children: [],
    parentElement: null,
    get parentNode() { return this.parentElement; },
    set parentNode(value) { this.parentElement = value; },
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
    get firstElementChild() { return this.children[0] || null; },
    matches(selector) {
      return selector.split(',').some(part => {
        const token = part.trim();
        if (!token) return false;
        if (token.startsWith('.')) return classes.has(token.slice(1));
        const dataMatch = token.match(/^\[data-([a-z-]+)\]$/);
        if (dataMatch) {
          const camel = dataMatch[1].replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
          return camel in this.dataset;
        }
        if (token === '[hidden]') return Boolean(this.hidden);
        if (token === '[contenteditable]') return this.attributes.has('contenteditable');
        return token.toUpperCase() === this.tagName;
      });
    },
    showPopover() { this._popoverOpen = true; },
    hidePopover() { this._popoverOpen = false; },
    focus(options) {
      this.focusCalls += 1;
      this.lastFocusOptions = options ?? null;
      globalThis.document.activeElement = this;
    },
    setSelectionRange(start, end) {
      this.selectionStart = start;
      this.selectionEnd = end;
    },
    select() {
      this.selectionStart = 0;
      this.selectionEnd = this.value.length;
    },
    setRangeText(replacement, start, end) {
      this.value = this.value.slice(0, start) + replacement + this.value.slice(end);
      this.selectionStart = this.selectionEnd = start + replacement.length;
    },
    addEventListener(type, fn, opts) {
      const list = listeners.get(type) || [];
      list.push({ fn, once: Boolean(opts?.once) });
      listeners.set(type, list);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type) || [];
      listeners.set(type, list.filter(entry => entry.fn !== fn));
    },
    getBoundingClientRect() { return { left: 0, top: 0, width: this.clientWidth, height: this.clientHeight }; },
    dispatchEvent(event) {
      this.dispatch(event.type, event);
      return true;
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
    closest(selector) {
      let current = this;
      while (current) {
        if (current.matches?.(selector)) return current;
        current = current.parentElement;
      }
      return null;
    },
    replaceChildren(...items) {
      for (const item of items) {
        if (item && typeof item === 'object') item.parentElement = this;
      }
      this.children = [...items];
      this.innerHTML = '';
    },
    setAttribute(name, value) { this.attributes.set(name, String(value)); },
    getAttribute(name) { return this.attributes.get(name) ?? null; },
    removeAttribute(name) {
      this.attributes.delete(name);
      if (name === 'src') this.src = '';
      if (name === 'href') this.href = '';
    },
    play() { this.paused = false; this.ended = false; this.playCalls += 1; return Promise.resolve(); },
    pause() { this.paused = true; this.pauseCalls += 1; },
    load() { this.loadCalls += 1; },
    getClientRects() { return []; },
    scrollTo() {},
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
    querySelectorAll(selector) {
      const matches = [];
      const walk = current => {
        for (const child of current.children || []) {
          if (child?.matches?.(selector)) matches.push(child);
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
  removeEventListener() {},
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
  assert.equal(video.controls, false);
  assert.equal(video.playsInline, true);
  assert.ok(getEl('files-preview-content').querySelector('.files-video-viewer'));
  assert.ok(getEl('files-preview-content').querySelector('[data-video-toggle]'));

  browser.resetPreview();
  assert.equal(video.pauseCalls, 1);
  assert.equal(video.src, '');
  assert.equal(video.loadCalls, 1);
});

test('audio and video previews persist and restore playback progress across navigation, hide, reload, and rename', async () => {
  preferences.delete('nexus-file-positions');
  const browser = createBrowser();
  const audioFile = { name: 'podcast.mp3', path: '/tmp/podcast.mp3' };
  const videoFile = { name: 'demo.mp4', path: '/tmp/demo.mp4' };

  // Open audio, advance playback, and hide/leave Files.
  browser.histories.get('local').entries = [{ path: '/tmp', file: audioFile.path }];
  browser.histories.get('local').index = 0;
  browser.renderPreview(audioFile, { kind: 'audio', src: '/api/audio' }, false);
  const audio1 = getEl('files-preview-content').querySelector('audio');
  audio1.readyState = 1;
  audio1.duration = 300;
  audio1.currentTime = 48.5;
  audio1.dispatch('pause');
  browser.hide();
  assert.equal(browser.positions.get(JSON.stringify(['local', audioFile.path]))?.mediaTime, 48.5);
  assert.equal(JSON.parse(preferences.get('nexus-file-positions')).find(([k]) => k === JSON.stringify(['local', audioFile.path]))[1].mediaTime, 48.5);

  // Switch away to video, advance playback, and persist.
  browser.resetPreview();
  browser.histories.get('local').entries.push({ path: '/tmp', file: videoFile.path });
  browser.histories.get('local').index = 1;
  browser.renderPreview(videoFile, { kind: 'video', src: '/api/video' }, false);
  const video1 = getEl('files-preview-content').querySelector('video');
  video1.readyState = 1;
  video1.duration = 200;
  video1.currentTime = 92.25;
  video1.dispatch('seeked');
  browser.rememberPosition();
  browser.persistPositions();
  assert.equal(browser.positions.get(JSON.stringify(['local', videoFile.path]))?.mediaTime, 92.25);

  // Reopen audio in a fresh browser loaded from localStorage: restores 48.5 on loadedmetadata.
  const reloaded = createBrowser();
  reloaded.positions = new Map(JSON.parse(preferences.get('nexus-file-positions')));
  reloaded.histories.get('local').entries = [{
    ...reloaded.positions.get(JSON.stringify(['local', audioFile.path])),
    path: '/tmp',
    file: audioFile.path,
  }];
  reloaded.histories.get('local').index = 0;
  reloaded.renderPreview(audioFile, { kind: 'audio', src: '/api/audio' }, false);
  // Calling rememberPosition before loadedmetadata must not clobber saved progress back to 0.
  reloaded.rememberPosition();
  assert.equal(reloaded.positions.get(JSON.stringify(['local', audioFile.path]))?.mediaTime, 48.5);
  const audio2 = getEl('files-preview-content').querySelector('audio');
  audio2.readyState = 1;
  audio2.duration = 300;
  audio2.dispatch('loadedmetadata');
  assert.equal(audio2.currentTime, 48.5);

  // Reopen video in the reloaded browser: restores 92.25 on loadedmetadata and zoom stays scoped to video.
  reloaded.resetPreview();
  reloaded.histories.get('local').entries.push({
    ...reloaded.positions.get(JSON.stringify(['local', videoFile.path])),
    path: '/tmp',
    file: videoFile.path,
  });
  reloaded.histories.get('local').index = 1;
  reloaded.renderPreview(videoFile, { kind: 'video', src: '/api/video' }, false);
  const video2 = getEl('files-preview-content').querySelector('video');
  video2.readyState = 1;
  video2.duration = 200;
  video2.dispatch('loadedmetadata');
  assert.equal(video2.currentTime, 92.25);

  // Trackpad pinch zooms only the video element.
  let prevented = false;
  getEl('files-preview-content').dispatch('wheel', {
    target: getEl('files-preview-content'),
    ctrlKey: true,
    deltaY: -50,
    deltaMode: 0,
    clientX: 400,
    clientY: 300,
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, true);
  assert.match(video2.style.transform, /scale\(/);

  // Finishing playback resets saved progress to 0.
  video2.ended = true;
  video2.currentTime = 200;
  video2.dispatch('ended');
  assert.equal(reloaded.positions.get(JSON.stringify(['local', videoFile.path]))?.mediaTime, 0);

  reloaded.resetPreview();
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

test('entering a file path in the address bar opens its parent directory and previews the file', async () => {
  const browser = createBrowser();
  browser.path = '/home';
  browser.paths.set('local', '/home');
  browser.entries = [];

  assert.equal(browser.resolveAddressInput(' /tmp/notes.md '), '/tmp/notes.md');
  assert.equal(browser.resolveAddressInput('~/notes.md'), '~/notes.md');
  assert.equal(browser.resolveAddressInput('sub/readme.md'), '/home/sub/readme.md');
  assert.equal(browser.resolveAddressInput('file:///tmp/notes.md'), '/tmp/notes.md');

  getEl('files-directory').value = '/tmp/notes.txt';
  const calls = [];
  globalThis.fetch = async url => {
    calls.push(String(url));
    if (String(url).includes('/files?path=%2Ftmp%2Fnotes.txt')) {
      return new Response(JSON.stringify({
        error: {
          message: 'Not a directory',
          code: 'directory_not_found',
          data: { isFile: true, path: '/tmp/notes.txt', parent: '/tmp' },
        },
      }), { status: 404, headers: { 'Content-Type': 'application/json' } });
    }
    if (String(url).includes('/files?path=%2Ftmp')) {
      return new Response(JSON.stringify({
        machineId: 'local',
        path: '/tmp',
        parent: '/',
        entries: [
          { name: 'docs', path: '/tmp/docs', isDirectory: true },
          { name: 'notes.txt', path: '/tmp/notes.txt', isDirectory: false, size: 10 },
        ],
      }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    if (String(url).includes('/files/download?path=%2Ftmp%2Fnotes.txt')) {
      return new Response('Hello notes', {
        status: 200,
        headers: { 'Content-Type': 'text/plain; charset=utf-8' },
      });
    }
    throw new Error(`Unexpected fetch: ${url}`);
  };

  const ok = await browser.browse('/tmp/notes.txt');
  assert.equal(ok, true);
  assert.equal(browser.path, '/tmp');
  assert.equal(browser.file?.path, '/tmp/notes.txt');
  assert.equal(getEl('files-directory').value, '/tmp');
  assert.equal(getEl('files-preview-name').textContent, 'notes.txt');
  assert.equal(getEl('files-workspace').classList.contains('previewing'), true);
  assert.equal(getEl('files-error').hidden, true);
  assert.ok(calls.some(url => url.includes('/files/download?path=%2Ftmp%2Fnotes.txt')));
});

test('context menu adds Copy path for both folders and files', async () => {
  const browser = createBrowser();
  browser.entries = [
    { name: 'docs', path: '/tmp/docs', isDirectory: true },
    { name: 'notes.md', path: '/tmp/notes.md', isDirectory: false },
  ];
  browser.setupContextMenu();

  const copied = [];
  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: { clipboard: { writeText: async text => copied.push(text) } },
  });
  globalThis.innerWidth = 1280;
  globalThis.innerHeight = 800;

  // Folder context menu: Open terminal, Copy path, Rename.
  const folderRow = makeNode('div');
  folderRow.dataset.fileEntry = '0';
  folderRow.closest = selector => (selector === '[data-file-entry]' ? folderRow : null);
  getEl('files-list').dispatch('contextmenu', {
    target: folderRow, clientX: 50, clientY: 50, preventDefault() {},
  });
  const menu = globalThis.document.body.children.find(node => node.className.includes('context-menu'));
  assert.ok(menu);
  const folderLabels = menu.children.map(btn => btn.children.at(-1));
  assert.deepEqual(folderLabels, ['打开终端', '复制地址', '重命名']);
  menu.children[1].dispatch('click', {});
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(copied.at(-1), '/tmp/docs');
  assert.deepEqual(browser.toasts.at(-1), { message: '地址已复制', error: false });

  // File context menu: Copy path, Rename.
  const fileRow = makeNode('div');
  fileRow.dataset.fileEntry = '1';
  fileRow.closest = selector => (selector === '[data-file-entry]' ? fileRow : null);
  getEl('files-list').dispatch('contextmenu', {
    target: fileRow, clientX: 60, clientY: 60, preventDefault() {},
  });
  const fileLabels = menu.children.map(btn => btn.children.at(-1));
  assert.deepEqual(fileLabels, ['复制地址', '重命名']);
  menu.children[0].dispatch('click', {});
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(copied.at(-1), '/tmp/notes.md');
  assert.deepEqual(browser.toasts.at(-1), { message: '地址已复制', error: false });
});

test('Ctrl+A selects only file text in text, markdown, and editor views without hijacking other inputs or modals', () => {
  const browser = createBrowser();
  getEl('files-workspace').hidden = false;

  const selectedRanges = [];
  const selection = {
    removeAllRanges() { selectedRanges.length = 0; },
    addRange(range) { selectedRanges.push(range); },
  };
  globalThis.window.getSelection = () => selection;
  globalThis.document.createRange = () => ({
    node: null,
    selectNodeContents(node) { this.node = node; },
  });
  globalThis.document.activeElement = globalThis.document.body;

  // Plain text view: selects only <pre> inside #files-preview-content.
  const content = getEl('files-preview-content');
  const pre = makeNode('pre');
  pre.textContent = 'line 1\nline 2';
  content.className = 'files-preview-content files-text';
  content.replaceChildren(pre);

  let prevented = false;
  browser.handleKeydown({
    key: 'a',
    ctrlKey: true,
    metaKey: false,
    altKey: false,
    shiftKey: false,
    target: globalThis.document.body,
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, true);
  assert.equal(selectedRanges.length, 1);
  assert.equal(selectedRanges[0].node, pre);

  // Markdown view: selects only #files-preview-content.
  selectedRanges.length = 0;
  content.className = 'files-preview-content markdown files-markdown';
  content.replaceChildren(makeNode('p'));
  prevented = false;
  browser.handleKeydown({
    key: 'A',
    ctrlKey: false,
    metaKey: true,
    altKey: false,
    shiftKey: false,
    target: globalThis.document.body,
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, true);
  assert.equal(selectedRanges.length, 1);
  assert.equal(selectedRanges[0].node, content);

  // Editing mode when focus dropped outside textarea (e.g. after Save): focuses editor and selects all editor text without scroll jump.
  const editor = makeNode('textarea');
  editor.className = 'files-editor';
  editor.value = 'alpha\nbeta\ngamma';
  editor.scrollTop = 120;
  editor.scrollLeft = 15;
  content.className = 'files-preview-content files-editing';
  content.replaceChildren(editor);
  globalThis.document.activeElement = globalThis.document.body;

  prevented = false;
  browser.handleKeydown({
    key: 'a',
    ctrlKey: true,
    metaKey: false,
    altKey: false,
    shiftKey: false,
    target: globalThis.document.body,
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, true);
  assert.equal(globalThis.document.activeElement, editor);
  assert.deepEqual(editor.lastFocusOptions, { preventScroll: true });
  assert.equal(editor.selectionStart, 0);
  assert.equal(editor.selectionEnd, editor.value.length);
  assert.equal(editor.scrollTop, 120);
  assert.equal(editor.scrollLeft, 15);

  // When focus is already inside .files-editor, let browser native select-all handle it.
  prevented = false;
  browser.handleKeydown({
    key: 'a',
    ctrlKey: true,
    metaKey: false,
    altKey: false,
    shiftKey: false,
    target: editor,
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, false);

  // When focus is inside another input (search/address bar), never intercept Ctrl+A.
  const searchInput = makeNode('input');
  searchInput.type = 'search';
  globalThis.document.activeElement = searchInput;
  prevented = false;
  browser.handleKeydown({
    key: 'a',
    ctrlKey: true,
    metaKey: false,
    altKey: false,
    shiftKey: false,
    target: searchInput,
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, false);

  // Non-text preview (e.g. image/empty): preventDefault so Ctrl+A does not select the entire app chrome.
  selectedRanges.length = 0;
  content.className = 'files-preview-content';
  content.replaceChildren(makeNode('div'));
  globalThis.document.activeElement = globalThis.document.body;
  prevented = false;
  browser.handleKeydown({
    key: 'a',
    ctrlKey: true,
    metaKey: false,
    altKey: false,
    shiftKey: false,
    target: globalThis.document.body,
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, true);
  assert.equal(selectedRanges.length, 0);

  // When a modal dialog is open, do not intercept Ctrl+A or Ctrl+S.
  const prevQuerySelector = globalThis.document.querySelector;
  globalThis.document.querySelector = sel => (sel === 'dialog[open]' ? makeNode('dialog') : null);
  try {
    let saved = false;
    browser.editing = true;
    browser.save = () => { saved = true; };
    prevented = false;
    browser.handleKeydown({
      key: 'a',
      ctrlKey: true,
      metaKey: false,
      altKey: false,
      shiftKey: false,
      target: globalThis.document.body,
      preventDefault() { prevented = true; },
    });
    assert.equal(prevented, false);

    browser.handleKeydown({
      key: 's',
      ctrlKey: true,
      metaKey: false,
      altKey: false,
      shiftKey: false,
      target: globalThis.document.body,
      preventDefault() { prevented = true; },
    });
    assert.equal(prevented, false);
    assert.equal(saved, false);
  } finally {
    globalThis.document.querySelector = prevQuerySelector;
  }
});

test('Tab in editor ignores modifiers/Shift/readOnly and uses execCommand to preserve undo history', () => {
  const browser = createBrowser();
  const editor = makeNode('textarea');
  editor.className = 'files-editor';
  editor.value = 'hello';
  editor.setSelectionRange(2, 2);

  // Ctrl+Tab, Alt+Tab, Shift+Tab must not insert a tab or preventDefault.
  for (const mods of [
    { ctrlKey: true },
    { metaKey: true },
    { altKey: true },
    { shiftKey: true },
  ]) {
    let prevented = false;
    browser.handleEditorKeydown({
      key: 'Tab',
      target: editor,
      ...mods,
      preventDefault() { prevented = true; },
    });
    assert.equal(prevented, false);
    assert.equal(editor.value, 'hello');
  }

  // Read-only editor (during save) must not mutate value on Tab.
  editor.readOnly = true;
  let prevented = false;
  browser.handleEditorKeydown({
    key: 'Tab',
    target: editor,
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, false);
  assert.equal(editor.value, 'hello');
  editor.readOnly = false;

  // Uses document.execCommand('insertText') when supported so native undo stack stays intact.
  const commands = [];
  globalThis.document.execCommand = (cmd, ui, val) => {
    commands.push([cmd, ui, val]);
    editor.setRangeText(val, editor.selectionStart, editor.selectionEnd);
    return true;
  };
  try {
    prevented = false;
    browser.handleEditorKeydown({
      key: 'Tab',
      target: editor,
      preventDefault() { prevented = true; },
    });
    assert.equal(prevented, true);
    assert.deepEqual(commands, [['insertText', false, '\t']]);
    assert.equal(editor.value, 'he\tllo');
  } finally {
    delete globalThis.document.execCommand;
  }

  // Falls back to setRangeText + input event when execCommand is unavailable.
  let inputFired = false;
  editor.addEventListener('input', () => { inputFired = true; });
  prevented = false;
  browser.handleEditorKeydown({
    key: 'Tab',
    target: editor,
    preventDefault() { prevented = true; },
  });
  assert.equal(prevented, true);
  assert.equal(inputFired, true);
  assert.equal(editor.value, 'he\t\tllo');
});

test('save restores focus to editor when Save button disabled focus onto body', async () => {
  const browser = createBrowser();
  browser.file = { name: 'notes.txt', path: '/tmp/notes.txt' };
  browser.text = 'old';
  browser.draft = 'new';
  browser.editing = true;
  browser.editable = true;

  const editor = makeNode('textarea');
  editor.className = 'files-editor';
  editor.value = 'new';
  getEl('files-preview-content').replaceChildren(editor);

  // Simulate user clicking #files-save: activeElement is #files-save, then disabled drops focus to body.
  globalThis.document.activeElement = getEl('files-save');
  globalThis.fetch = async () => {
    globalThis.document.activeElement = globalThis.document.body;
    return new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  };

  await browser.save();
  assert.equal(browser.text, 'new');
  assert.equal(globalThis.document.activeElement, editor);
  assert.deepEqual(editor.lastFocusOptions, { preventScroll: true });
});
