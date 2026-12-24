import assert from 'node:assert/strict';
import { test } from 'node:test';

const preferences = new Map([['nexus-language', 'zh-CN']]);
globalThis.localStorage = { getItem: key => preferences.get(key), setItem: (key, value) => preferences.set(key, value) };
globalThis.window = new EventTarget();
globalThis.document = {
  readyState: 'loading',
  addEventListener() {},
  querySelector() { return null; },
  querySelectorAll() { return []; },
  documentElement: { dataset: {} },
};

const { agentList, renderItem, sortAgents, titleOf } = await import('../src/nexus/static/views.js');
const { setLanguage } = await import('../src/nexus/static/i18n.js');

test('imageView renders image title, path, preview, and download instead of session record fallback', () => {
  const html = renderItem(
    { id: 'img-1', type: 'imageView', path: '/tmp/shots/screen 1.png' },
    new Map(),
    { machineId: 'local', imageVersion: 'v1' },
  );
  assert.doesNotMatch(html, /会话记录/);
  assert.match(html, /<span class="tool-title">查看图片 screen 1\.png<\/span>/);
  assert.match(html, /class="tool-image-path">\/tmp\/shots\/screen 1\.png<\/span>/);
  assert.match(html, /data-download-machine="local"/);
  assert.match(html, /data-download-path="\/tmp\/shots\/screen 1\.png"/);
  assert.match(html, /data-preview-image/);
  assert.match(html, /\/api\/machines\/local\/files\/download\?path=%2Ftmp%2Fshots%2Fscreen\+1\.png&amp;preview=true&amp;v=v1/);

  setLanguage('en');
  const enHtml = renderItem(
    { id: 'img-1', type: 'imageView', path: '/tmp/shots/screen 1.png' },
    new Map(),
    { machineId: 'local', imageVersion: 'v1' },
  );
  assert.match(enHtml, /<span class="tool-title">Viewed image screen 1\.png<\/span>/);
  setLanguage('zh-CN');
});

test('imageView resolves relative paths with cwd and degrades cleanly without machineId', () => {
  const relativeHtml = renderItem(
    { id: 'img-2', type: 'imageView', path: 'captures/ui.webp' },
    new Map(),
    { machineId: 'box-1', cwd: '/home/user/project', imageVersion: 'v2' },
  );
  assert.match(relativeHtml, /<span class="tool-title">查看图片 ui\.webp<\/span>/);
  assert.match(relativeHtml, /data-download-path="\/home\/user\/project\/captures\/ui\.webp"/);
  assert.match(relativeHtml, /path=%2Fhome%2Fuser%2Fproject%2Fcaptures%2Fui\.webp/);

  const noMachineHtml = renderItem(
    { id: 'img-3', type: 'imageView', path: 'captures/ui.webp' },
    new Map(),
    {},
  );
  assert.match(noMachineHtml, /<span class="tool-title">查看图片 ui\.webp<\/span>/);
  assert.match(noMachineHtml, /class="tool-image-path">captures\/ui\.webp<\/span>/);
  assert.doesNotMatch(noMachineHtml, /data-preview-image/);
  assert.doesNotMatch(noMachineHtml, /data-download-path/);
});

test('imageGeneration renders generated image preview, saved path, revised prompt, and failures', () => {
  const html = renderItem(
    {
      id: 'gen-1',
      type: 'imageGeneration',
      status: 'completed',
      savedPath: '/tmp/out/art.png',
      result: 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
      revisedPrompt: 'Minimalist blue square',
    },
    new Map(),
    { machineId: 'local', imageVersion: 'v3' },
  );
  assert.doesNotMatch(html, /会话记录/);
  assert.match(html, /<span class="tool-title">生成图片 art\.png<\/span>/);
  assert.match(html, /src="data:image\/png;base64,iVBORw0KGgo/);
  assert.match(html, /class="tool-image-prompt">Minimalist blue square<\/div>/);
  assert.match(html, /data-download-path="\/tmp\/out\/art\.png"/);

  const failedHtml = renderItem(
    {
      id: 'gen-2',
      type: 'imageGeneration',
      status: 'failed',
      failure: { message: 'Safety check failed' },
    },
    new Map(),
    { machineId: 'local' },
  );
  assert.match(failedHtml, /<span class="tool-title">生成图片<\/span>/);
  assert.match(failedHtml, /Safety check failed/);
});

test('titleOf uses subagent path or nickname instead of New session fallback', () => {
  assert.equal(
    titleOf({
      id: 'sub-1',
      name: null,
      preview: '',
      source: { subAgent: { thread_spawn: { agent_path: '/root/tokens', agent_nickname: 'Boole' } } },
    }),
    '/root/tokens',
  );
  assert.equal(titleOf({ id: 'sub-2', agentNickname: 'Kepler', preview: '' }), 'Kepler');
  assert.equal(titleOf({ id: 'root-1', name: 'Main task', agentPath: '/root' }), 'Main task');
});

test('sortAgents and agentList group running agents above others and mark current selection', () => {
  const agents = [
    { id: 'old', isRoot: false, depth: 1, agentPath: '/root/old', agentNickname: 'Old', running: false, status: { type: 'notLoaded' }, recencyAt: 100 },
    { id: 'run-2', isRoot: false, depth: 2, agentPath: '/root/beta/sub', agentNickname: 'Gamma', running: true, status: { type: 'active', activeFlags: [] }, createdAt: 200 },
    { id: 'root', isRoot: true, depth: 0, agentPath: '/root', name: 'Root task', running: false, status: { type: 'idle' }, recencyAt: 300 },
    { id: 'run-1', isRoot: false, depth: 1, agentPath: '/root/alpha', agentNickname: 'Alpha', running: true, status: { type: 'active', activeFlags: ['waitingOnApproval'] }, createdAt: 150 },
    { id: 'recent', isRoot: false, depth: 1, agentPath: '/root/recent', agentNickname: 'Delta', running: false, status: { type: 'idle' }, recencyAt: 400 },
  ];

  const ordered = sortAgents(agents);
  assert.deepEqual(ordered.map(item => item.id), ['run-1', 'run-2', 'root', 'recent', 'old']);

  const html = agentList(agents, 'run-1');
  assert.match(html, /data-agent-group="running".*运行中.*2.*data-agent-group="other".*其他.*3/s);
  assert.match(html, /data-select-agent="run-1" aria-current="true"/);
  assert.match(html, /等待审批/);
  assert.match(html, /\/root\/beta\/sub/);
  assert.match(html, /Root task/);
  assert.match(html, /未运行/);

  setLanguage('en');
  const enHtml = agentList(agents, 'root');
  assert.match(enHtml, /Running/);
  assert.match(enHtml, /Other/);
  assert.match(enHtml, /data-select-agent="root" aria-current="true"/);
  setLanguage('zh-CN');
});
