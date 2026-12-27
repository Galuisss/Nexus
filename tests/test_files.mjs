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

const {
  NEXUS_FILE_DRAG_TYPE,
  collectDroppedItems,
  downloadDragPayload,
  downloadFile,
  isExternalFileDrag,
  localFilePath,
  localFileReference,
  snapshotDroppedEntries,
  startFileDrag,
  uploadDirectoryItems,
} = await import('../src/nexus/static/files.js');
const {
  codeBlockText,
  copyCodeBlock,
  wrapPreviewImage,
  enhanceMarkdownImages,
  previewImageFromEvent,
} = await import('../src/nexus/static/markdown.js');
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

test('downloadDragPayload and startFileDrag format Chromium DownloadURL and internal tag', () => {
  const payload = downloadDragPayload(
    'remote',
    { name: '季度报告 2026:v1.pdf', path: '/srv/docs/季度报告 2026:v1.pdf' },
    'https://nexus.example/app/#files',
  );
  assert.equal(payload.mimeType, 'application/pdf');
  assert.equal(payload.filename, '季度报告 2026_v1.pdf');
  assert.equal(
    payload.url,
    'https://nexus.example/api/machines/remote/files/download?path=%2Fsrv%2Fdocs%2F%E5%AD%A3%E5%BA%A6%E6%8A%A5%E5%91%8A+2026%3Av1.pdf',
  );
  assert.equal(payload.downloadUrl, `application/pdf:季度报告 2026_v1.pdf:${payload.url}`);

  const withHeaderMime = downloadDragPayload(
    'local',
    { name: 'note.txt', path: '/tmp/note.txt', mimeType: 'text/plain; charset=utf-8' },
    'https://nexus.example/',
  );
  assert.equal(withHeaderMime.mimeType, 'text/plain');

  const stored = new Map();
  const dt = {
    effectAllowed: '',
    setData(type, value) { stored.set(type, value); },
  };
  startFileDrag(dt, 'local', { name: 'photo.png', path: '/tmp/photo.png' }, 'https://nexus.example/');
  assert.equal(dt.effectAllowed, 'copy');
  assert.equal(stored.get('DownloadURL'), 'image/png:photo.png:https://nexus.example/api/machines/local/files/download?path=%2Ftmp%2Fphoto.png');
  assert.deepEqual(JSON.parse(stored.get(NEXUS_FILE_DRAG_TYPE)), {
    machineId: 'local', path: '/tmp/photo.png', name: 'photo.png',
  });
  assert.equal(stored.has('text/uri-list'), false);
});

test('isExternalFileDrag distinguishes OS file drags from Nexus internal drags and text drags', () => {
  assert.equal(isExternalFileDrag({ types: ['Files'], items: [{ kind: 'file' }] }, false), true);
  assert.equal(isExternalFileDrag({ types: ['Files'] }, false), true);
  assert.equal(isExternalFileDrag({ types: ['Files'], items: [{ kind: 'file' }] }, true), false);
  assert.equal(isExternalFileDrag({ types: ['Files', NEXUS_FILE_DRAG_TYPE] }, false), false);
  assert.equal(isExternalFileDrag({ types: ['text/plain'], items: [{ kind: 'string' }] }, false), false);
});

test('snapshotDroppedEntries and collectDroppedItems recursively read multi-batch folders and empty directories', async () => {
  const makeFileEntry = (name, content) => ({
    name,
    isFile: true,
    isDirectory: false,
    file(resolve) { resolve(new File([content], name)); },
  });
  const makeDirEntry = (name, batches) => ({
    name,
    isFile: false,
    isDirectory: true,
    createReader() {
      let index = 0;
      return {
        readEntries(resolve) {
          resolve(batches[index++] || []);
        },
      };
    },
  });

  const folder = makeDirEntry('project', [
    [makeFileEntry('README.md', '# hi')],
    [
      makeDirEntry('src', [[makeFileEntry('index.js', 'console.log(1);')]]),
      makeDirEntry('empty', []),
    ],
  ]);
  const loose = makeFileEntry('standalone.txt', 'solo');
  const items = [
    { kind: 'file', webkitGetAsEntry: () => folder },
    { kind: 'file', webkitGetAsEntry: () => loose },
    { kind: 'string', webkitGetAsEntry: () => null },
  ];
  const dataTransfer = { items };
  const snapshot = snapshotDroppedEntries(dataTransfer);
  // Simulate browser clearing dataTransfer.items once drop handler yields.
  items.length = 0;

  const collected = await collectDroppedItems(snapshot);
  assert.equal(collected.hasFolders, true);
  assert.deepEqual(
    collected.files.map(item => item.relativePath),
    ['project/README.md', 'project/src/index.js', 'standalone.txt'],
  );
  assert.deepEqual(collected.directories, ['project/empty']);
});

test('uploadDirectoryItems sends flat or nested multipart payloads and reports progress', async () => {
  const requests = [];
  globalThis.fetch = async (url, init) => {
    requests.push({ url, body: init.body });
    return new Response(JSON.stringify({ files: [] }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  };

  await uploadDirectoryItems('local', '/tmp/dest', {
    files: [{ file: new File(['abc'], 'a.txt'), relativePath: 'a.txt' }],
  });
  assert.equal(requests[0].url, '/api/machines/local/files');
  assert.equal(requests[0].body.get('directory'), '/tmp/dest');
  assert.equal(requests[0].body.get('overwrite'), null);
  assert.deepEqual(requests[0].body.getAll('relativePaths'), []);

  await uploadDirectoryItems('local', '/tmp/dest', {
    files: [{ file: new File(['abc'], 'a.txt'), relativePath: 'sub/a.txt' }],
    directories: ['sub/empty'],
    overwrite: true,
  });
  assert.equal(requests[1].body.get('overwrite'), 'true');
  assert.deepEqual(requests[1].body.getAll('relativePaths'), ['sub/a.txt']);
  assert.deepEqual(requests[1].body.getAll('directories'), ['sub/empty']);
});

test('wrapPreviewImage and previewImageFromEvent enable click-to-zoom on standalone markdown images while skipping linked images', () => {
  function makeElement(tag, attrs = {}) {
    const attributes = new Map(Object.entries(attrs));
    const el = {
      tagName: tag.toUpperCase(),
      parentNode: null,
      children: [],
      dataset: {},
      className: '',
      type: '',
      ownerDocument: doc,
      getAttribute(name) {
        if (name === 'class') return this.className || null;
        return attributes.has(name) ? attributes.get(name) : null;
      },
      setAttribute(name, value) { attributes.set(name, String(value)); },
      hasAttribute(name) { return attributes.has(name); },
      append(...nodes) {
        for (const node of nodes) {
          if (node.parentNode) node.parentNode.children = node.parentNode.children.filter(c => c !== node);
          node.parentNode = this;
          this.children.push(node);
        }
      },
      replaceWith(replacement) {
        const parent = this.parentNode;
        if (!parent) return;
        const index = parent.children.indexOf(this);
        if (index >= 0) {
          parent.children.splice(index, 1, replacement);
          replacement.parentNode = parent;
          this.parentNode = null;
        }
      },
      matches(selector) {
        return selector.split(',').some(part => {
          const token = part.trim();
          if (token === '.markdown') return this.className.split(/\s+/).includes('markdown');
          if (token === 'img[src]') return this.tagName === 'IMG' && this.hasAttribute('src');
          if (token === '.markdown img[src]') return this.tagName === 'IMG' && this.hasAttribute('src') && Boolean(this.closest('.markdown'));
          if (token === 'a[href]') return this.tagName === 'A' && this.hasAttribute('href');
          if (token === 'button') return this.tagName === 'BUTTON';
          if (token === '[data-preview-image]') return 'previewImage' in this.dataset;
          if (token === '.visualization') return this.className.split(/\s+/).includes('visualization');
          if (token === '.mermaid-block') return this.className.split(/\s+/).includes('mermaid-block');
          return token.toUpperCase() === this.tagName;
        });
      },
      closest(selector) {
        for (let cur = this; cur; cur = cur.parentNode) if (cur.matches(selector)) return cur;
        return null;
      },
      querySelector(selector) {
        for (const child of this.children) {
          if (child.matches(selector)) return child;
          const found = child.querySelector(selector);
          if (found) return found;
        }
        return null;
      },
      querySelectorAll(selector) {
        const out = [];
        const walk = node => {
          for (const child of node.children) {
            if (child.matches(selector)) out.push(child);
            walk(child);
          }
        };
        walk(this);
        return out;
      },
    };
    return el;
  }
  const doc = { createElement: tag => makeElement(tag) };

  const root = makeElement('div');
  root.className = 'markdown';

  const standaloneP = makeElement('p');
  const standaloneImg = makeElement('img', { src: '/api/machines/local/files/download?path=grid.jpg&preview=true', alt: '效果图' });
  standaloneImg.src = standaloneImg.getAttribute('src');
  standaloneImg.alt = '效果图';
  standaloneP.append(standaloneImg);

  const link = makeElement('a', { href: 'https://example.com' });
  const linkedImg = makeElement('img', { src: 'https://example.com/badge.png', alt: 'badge' });
  linkedImg.src = linkedImg.getAttribute('src');
  link.append(linkedImg);

  const emptyImg = makeElement('img', { src: '   ' });
  root.append(standaloneP, link, emptyImg);

  enhanceMarkdownImages(root);

  assert.equal(standaloneP.children.length, 1);
  const button = standaloneP.children[0];
  assert.equal(button.tagName, 'BUTTON');
  assert.equal(button.type, 'button');
  assert.equal(button.className, 'markdown-image');
  assert.equal(button.dataset.previewImage, '');
  assert.equal(button.getAttribute('aria-label'), '预览图片');
  assert.equal(button.children[0], standaloneImg);

  // Linked image and blank-src image are left unwrapped.
  assert.equal(link.children[0], linkedImg);
  assert.equal(root.children[2], emptyImg);
  // Idempotent on second call.
  assert.equal(wrapPreviewImage(standaloneImg), null);

  // Event resolution works for wrapped images, unwrapped markdown images, and ignores linked images.
  assert.equal(previewImageFromEvent({ target: standaloneImg }), standaloneImg);
  assert.equal(previewImageFromEvent({ target: button }), standaloneImg);
  assert.equal(previewImageFromEvent({ target: linkedImg }), null);

  const rawMarkdownImg = makeElement('img', { src: '/tmp/raw.png' });
  const rawContainer = makeElement('div');
  rawContainer.className = 'markdown';
  rawContainer.append(rawMarkdownImg);
  assert.equal(previewImageFromEvent({ target: rawMarkdownImg }), rawMarkdownImg);
});

test('markdown wraps labeled and unlabeled code blocks with a copy button while keeping mermaid intact', () => {
  const html = marked.parse([
    '```python',
    'print("hello")',
    '```',
    '',
    '```',
    'plain block',
    '```',
    '',
    '    indented block',
    '',
    '```mermaid',
    'graph TD; A-->B;',
    '```',
  ].join('\n'));

  const copyButtons = html.match(/data-copy-code/g) || [];
  assert.equal(copyButtons.length, 3);
  assert.match(html, /<div class="code-block"><div class="code-block-header"><span class="code-language">python<\/span><button type="button" class="icon-button small code-copy" data-copy-code/);
  assert.match(html, /<div class="code-block"><div class="code-block-header"><span class="code-language"><\/span><button type="button" class="icon-button small code-copy" data-copy-code/);
  assert.match(html, /<div class="mermaid-block" data-mermaid-source="/);
  assert.doesNotMatch(html, /mermaid-block[\s\S]*data-copy-code/);
});

test('codeBlockText and copyCodeBlock copy code without trailing newline and restore icon cleanly', async () => {
  const classes = new Set(['icon-button', 'small', 'code-copy']);
  const attrs = new Map();
  const codeNode = { textContent: 'echo "hi"\necho "bye"\n' };
  const blockNode = {
    querySelector(selector) {
      return selector.includes('code') ? codeNode : null;
    },
  };
  const button = {
    dataset: { tooltip: '复制代码' },
    innerHTML: '',
    classList: {
      toggle(name, force) {
        if (force) classes.add(name);
        else classes.delete(name);
      },
    },
    setAttribute(name, value) { attrs.set(name, value); },
    closest(selector) { return selector === '.code-block' ? blockNode : null; },
  };

  assert.equal(codeBlockText(button), 'echo "hi"\necho "bye"');

  const copied = [];
  const toasts = [];
  const ok = await copyCodeBlock(button, {
    copy: async text => { copied.push(text); },
    toast: (message, isError = false) => toasts.push({ message, isError }),
    delay: 15,
  });
  assert.equal(ok, true);
  assert.deepEqual(copied, ['echo "hi"\necho "bye"']);
  assert.equal(classes.has('copied'), true);
  assert.equal(attrs.get('aria-label'), '已复制');
  assert.equal(button.dataset.tooltip, '已复制');
  assert.deepEqual(toasts, [{ message: '代码已复制', isError: false }]);

  await new Promise(resolve => setTimeout(resolve, 30));
  assert.equal(classes.has('copied'), false);
  assert.equal(attrs.get('aria-label'), '复制代码');
  assert.equal(button.dataset.tooltip, '复制代码');

  const failed = await copyCodeBlock(button, {
    copy: async () => { throw new Error('denied'); },
    toast: (message, isError = false) => toasts.push({ message, isError }),
    delay: 15,
  });
  assert.equal(failed, false);
  assert.deepEqual(toasts.at(-1), { message: '复制失败，请检查剪贴板权限', isError: true });
});
