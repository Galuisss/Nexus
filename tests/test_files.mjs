import assert from 'node:assert/strict';
import { test } from 'node:test';

const preferences = new Map([['nexus-language', 'zh-CN']]);
globalThis.localStorage = { getItem: key => preferences.get(key), setItem: (key, value) => preferences.set(key, value) };
globalThis.window = new EventTarget();
const clickedLinks = [];
globalThis.document = {
  readyState: 'loading',
  addEventListener() {},
  querySelector() { return null; },
  querySelectorAll() { return []; },
  documentElement: { dataset: {} },
  createElement(tag) {
    return {
      tag,
      href: '',
      download: '',
      click() { clickedLinks.push({ href: this.href, download: this.download }); },
      remove() {},
    };
  },
  body: { append() {} },
};

const { downloadFile } = await import('../src/nexus/static/files.js');

function stateChangedError() {
  return new DOMException(
    'An operation that depends on state cached in an interface object was made but the state had changed since it was read from disk.',
    'InvalidStateError',
  );
}

test('downloadFile retries transient InvalidStateError on buffered handle writes and saves cleanly', async () => {
  clickedLinks.length = 0;
  let attempts = 0;
  let aborts = 0;
  let written = null;
  let closed = false;

  globalThis.window.showSaveFilePicker = async () => ({
    async createWritable() {
      attempts += 1;
      return {
        async write(data) { written = data; },
        async close() {
          if (attempts === 1) throw stateChangedError();
          closed = true;
        },
        async abort() { aborts += 1; },
      };
    },
  });
  globalThis.fetch = async () => new Response('hello world', {
    status: 200,
    headers: { 'Content-Length': '11' },
  });

  const saved = await downloadFile('local', '/tmp/report.txt', { retryDelays: [0, 0] });
  assert.equal(saved, true);
  assert.equal(attempts, 2);
  assert.equal(aborts, 1);
  assert.equal(closed, true);
  assert.equal(await written.text(), 'hello world');
  assert.equal(clickedLinks.length, 0);
});

test('downloadFile falls back to blob download when handle stays in InvalidStateError', async () => {
  clickedLinks.length = 0;
  let attempts = 0;
  let aborts = 0;

  globalThis.window.showSaveFilePicker = async () => ({
    async createWritable() {
      attempts += 1;
      return {
        async write() {},
        async close() { throw stateChangedError(); },
        async abort() { aborts += 1; },
      };
    },
  });
  globalThis.fetch = async () => new Response('image-bytes', {
    status: 200,
    headers: { 'Content-Length': '11' },
  });

  const saved = await downloadFile('local', '/tmp/photo.png', { retryDelays: [0, 0] });
  assert.equal(saved, false);
  assert.equal(attempts, 3);
  assert.equal(aborts, 3);
  assert.equal(clickedLinks.length, 1);
  assert.equal(clickedLinks[0].download, 'photo.png');
  assert.match(clickedLinks[0].href, /^blob:/);
});

test('downloadFile falls back to native URL download when large stream pipeTo hits InvalidStateError', async () => {
  clickedLinks.length = 0;
  let aborts = 0;

  globalThis.window.showSaveFilePicker = async () => ({
    async createWritable() {
      return new WritableStream({
        write() {},
        close() { throw stateChangedError(); },
        abort() { aborts += 1; },
      });
    },
  });
  globalThis.fetch = async () => new Response('streamed-large-body', {
    status: 200,
    headers: { 'Content-Length': String(100 * 1024 * 1024) },
  });

  const saved = await downloadFile('local', '/tmp/archive.tar.gz', { retryDelays: [0] });
  assert.equal(saved, false);
  assert.equal(clickedLinks.length, 1);
  assert.equal(clickedLinks[0].download, 'archive.tar.gz');
  assert.equal(clickedLinks[0].href, '/api/machines/local/files/download?path=%2Ftmp%2Farchive.tar.gz');
  assert.ok(aborts >= 0);
});

test('downloadFile returns false on user cancellation and throws HTTP errors without touching handle', async () => {
  clickedLinks.length = 0;
  globalThis.window.showSaveFilePicker = async () => {
    throw new DOMException('The user aborted a request.', 'AbortError');
  };
  let fetched = false;
  globalThis.fetch = async () => { fetched = true; return new Response('ok'); };
  assert.equal(await downloadFile('local', '/tmp/a.txt'), false);
  assert.equal(fetched, false);

  let opened = false;
  globalThis.window.showSaveFilePicker = async () => ({
    async createWritable() { opened = true; },
  });
  globalThis.fetch = async () => new Response(JSON.stringify({ error: { message: '找不到文件' } }), {
    status: 404,
    headers: { 'Content-Type': 'application/json' },
  });
  await assert.rejects(() => downloadFile('local', '/tmp/missing.txt'), /找不到文件/);
  assert.equal(opened, false);
});
