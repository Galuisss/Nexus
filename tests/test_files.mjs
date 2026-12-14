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

test('downloadFile uses native Blob download without invoking showSaveFilePicker', async () => {
  clickedLinks.length = 0;
  let pickerCalled = false;
  globalThis.window.showSaveFilePicker = async () => {
    pickerCalled = true;
    throw new Error('should not call showSaveFilePicker');
  };
  globalThis.fetch = async () => new Response('pdf-contents', {
    status: 200,
    headers: { 'Content-Length': '12' },
  });

  const saved = await downloadFile('local', '/tmp/paper.pdf');
  assert.equal(saved, false);
  assert.equal(pickerCalled, false);
  assert.equal(clickedLinks.length, 1);
  assert.equal(clickedLinks[0].download, 'paper.pdf');
  assert.match(clickedLinks[0].href, /^blob:/);
});

test('downloadFile allows gzip-encoded responses whose decoded blob size differs from Content-Length', async () => {
  clickedLinks.length = 0;
  globalThis.fetch = async () => new Response('decoded-pdf-contents-longer-than-compressed-length', {
    status: 200,
    headers: { 'Content-Encoding': 'gzip', 'Content-Length': '20' },
  });

  const saved = await downloadFile('local', '/tmp/paper.pdf');
  assert.equal(saved, false);
  assert.equal(clickedLinks.length, 1);
  assert.equal(clickedLinks[0].download, 'paper.pdf');
  assert.match(clickedLinks[0].href, /^blob:/);
});

test('downloadFile rejects truncated responses instead of saving empty or partial files', async () => {
  clickedLinks.length = 0;
  globalThis.fetch = async () => new Response('', {
    status: 200,
    headers: { 'Content-Length': '374241' },
  });

  await assert.rejects(() => downloadFile('local', '/tmp/paper.pdf'), /文件下载不完整/);
  assert.equal(clickedLinks.length, 0);
});

test('downloadFile hands off large files directly to native URL download', async () => {
  clickedLinks.length = 0;
  let cancelled = false;
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    headers: new Headers({ 'Content-Length': String(100 * 1024 * 1024) }),
    body: { async cancel() { cancelled = true; } },
  });

  const saved = await downloadFile('local', '/tmp/archive.tar.gz');
  assert.equal(saved, false);
  assert.equal(cancelled, true);
  assert.equal(clickedLinks.length, 1);
  assert.equal(clickedLinks[0].download, 'archive.tar.gz');
  assert.equal(clickedLinks[0].href, '/api/machines/local/files/download?path=%2Ftmp%2Farchive.tar.gz');
});

test('downloadFile throws HTTP errors without triggering a browser download', async () => {
  clickedLinks.length = 0;
  globalThis.fetch = async () => new Response(JSON.stringify({ error: { message: '找不到文件' } }), {
    status: 404,
    headers: { 'Content-Type': 'application/json' },
  });

  await assert.rejects(() => downloadFile('local', '/tmp/missing.txt'), /找不到文件/);
  assert.equal(clickedLinks.length, 0);
});
