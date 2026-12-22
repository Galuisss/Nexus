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

const { downloadFile, localFilePath, localFileReference } = await import('../src/nexus/static/files.js');
await import('../src/nexus/static/markdown.js');
const { marked } = await import('../src/nexus/static/vendor/marked.js');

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

test('localFileReference and localFilePath normalize sandbox and local file URIs', () => {
  assert.equal(
    localFileReference('sandbox:/home/vector/circuits-web/fugue-guide.pdf'),
    '/home/vector/circuits-web/fugue-guide.pdf',
  );
  assert.equal(
    localFileReference('sandbox:///home/vector/circuits-web/fugue-guide.pdf'),
    '/home/vector/circuits-web/fugue-guide.pdf',
  );
  assert.equal(
    localFileReference('sandbox://home/vector/circuits-web/fugue-guide.pdf'),
    '/home/vector/circuits-web/fugue-guide.pdf',
  );
  assert.equal(localFileReference('sandbox:docs/fugue-guide.pdf'), 'docs/fugue-guide.pdf');
  assert.equal(
    localFileReference('sandbox:/home/vector/app.py:42:5'),
    '/home/vector/app.py',
  );
  assert.equal(
    localFileReference('file:///home/vector/Downloads/follow-up.eml'),
    '/home/vector/Downloads/follow-up.eml',
  );
  assert.equal(
    localFileReference('file://localhost/home/vector/notes.md#L10-L20'),
    '/home/vector/notes.md#L10-L20',
  );
  assert.equal(
    localFileReference('file:/home/vector/notes.md:10'),
    '/home/vector/notes.md',
  );

  assert.equal(
    localFilePath('/home/vector/circuits-web/', 'sandbox:/home/vector/circuits-web/fugue-guide.pdf'),
    '/home/vector/circuits-web/fugue-guide.pdf',
  );
  assert.equal(
    localFilePath('/home/vector/circuits-web/', 'sandbox:docs/fugue-guide.pdf'),
    '/home/vector/circuits-web/docs/fugue-guide.pdf',
  );
  assert.equal(
    localFilePath('/home/vector/circuits-web/', 'file:///home/vector/Downloads/follow-up.eml#L1'),
    '/home/vector/Downloads/follow-up.eml',
  );

  for (const rejected of [
    null,
    '',
    'sandbox:',
    'sandbox://',
    'file://',
    'file://localhost',
    'file://remote.example/share/notes.md',
    'sandbox:javascript:alert(1)',
    'sandbox:https://example.com/a.pdf',
    'sandbox:file:///etc/passwd',
    'https://example.com/a.pdf',
    'mailto:user@example.com',
    '#section-1',
    '//cdn.example.com/a.pdf',
  ]) {
    assert.equal(localFileReference(rejected), null, `expected null for ${String(rejected)}`);
    assert.equal(localFilePath('/home/vector/', rejected), null, `expected null path for ${String(rejected)}`);
  }
});

test('markdown normalizes sandbox and file URI links and images before sanitization', () => {
  const html = marked.parse([
    '[下载 PDF](sandbox:/home/vector/circuits-web/fugue-guide.pdf)',
    '[完整证明](file:///home/vector/math/proof.md)',
    '![示意图](sandbox:/home/vector/circuits-web/diagram.png)',
    '[外部链接](https://example.com/paper.pdf)',
  ].join('\n\n'));
  assert.match(html, /<a href="\/home\/vector\/circuits-web\/fugue-guide\.pdf">下载 PDF<\/a>/);
  assert.match(html, /<a href="\/home\/vector\/math\/proof\.md">完整证明<\/a>/);
  assert.match(html, /<img src="\/home\/vector\/circuits-web\/diagram\.png" alt="示意图">/);
  assert.match(html, /<a href="https:\/\/example\.com\/paper\.pdf">外部链接<\/a>/);
});
