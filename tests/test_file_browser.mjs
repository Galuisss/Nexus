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
    referrerPolicy: '',
    attributes: new Map(),
    isConnected: true,
    paused: false,
    loadCalls: 0,
    pauseCalls: 0,
    dataset: {},
    children: [],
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
    append(...items) { this.children.push(...items); },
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
