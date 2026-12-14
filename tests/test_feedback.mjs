import assert from 'node:assert/strict';
import { test } from 'node:test';

// The feedback layer needs only language preferences, not a browser renderer.
const preferences = new Map([['nexus-language', 'zh-CN']]);
globalThis.localStorage = { getItem: key => preferences.get(key), setItem: (key, value) => preferences.set(key, value) };
globalThis.window = new EventTarget();
const feedbackNodes = [];
globalThis.document = {
  readyState: 'loading', addEventListener() {}, querySelector() { return null; },
  querySelectorAll(selector) { return selector === '[data-feedback]' ? feedbackNodes : []; },
  documentElement: { dataset: {} },
};
const feedback = await import('../src/nexus/static/feedback.js');
const { setLanguage } = await import('../src/nexus/static/i18n.js');
const { ApiError, responseError } = await import('../src/nexus/static/api.js');
const { ConversationController } = await import('../src/nexus/static/conversation-controller.js');

test('native messages remain verbatim and codes provide fallbacks', () => {
  const error = { codexErrorInfo: 'serverOverloaded', message: 'Selected model is at capacity.', statusCode: 429 };
  assert.equal(feedback.errorText(error, { retrying: true }), error.message);
  assert.equal(feedback.errorDetail(error), error.message);
  assert.equal(feedback.errorText({ codexErrorInfo: 'usageLimitExceeded' }), '账号用量已达上限');
  assert.equal(feedback.errorText({ codexErrorInfo: { responseStreamDisconnected: { httpStatusCode: 502 } } }), '模型响应中断');
  assert.equal(feedback.errorText({ statusCode: 504 }), '模型服务响应超时');
  assert.equal(feedback.errorText({ message: 'A new provider error' }), 'A new provider error');
});

test('capacity details survive a generic stream error and language changes', () => {
  const error = {
    message: 'Reconnecting... 1/5',
    codexErrorInfo: { responseStreamDisconnected: { httpStatusCode: null } },
    additionalDetails: 'Selected model is at capacity. Please try a different model.',
  };
  const expected = `${error.message}\n${error.additionalDetails}`;
  const context = { retrying: error };
  assert.equal(feedback.errorText(error, { retrying: true }), expected);
  assert.equal(feedback.conversationStatus(context), expected);
  assert.equal(feedback.activityLabel(context), expected);
  setLanguage('en');
  assert.equal(feedback.activityLabel(context), expected);
  setLanguage('zh-CN');
});

test('proxy retry errors preserve the upstream message without native error info', () => {
  const retrying = {
    turnId: 'turn', statusCode: 502,
    message: 'Our servers are currently overloaded. Please try again later.',
  };
  assert.equal(feedback.conversationStatus({ retrying }), retrying.message);
  assert.equal(feedback.activityLabel({ retrying }), retrying.message);
  setLanguage('en');
  assert.equal(feedback.activityLabel({ retrying }), retrying.message);
  setLanguage('zh-CN');
  assert.equal(feedback.errorText({ statusCode: 502 }, { retrying: true }), '模型服务连接失败，等待自动重试');
});

test('connection, approval, pause and activity share a consistent priority', () => {
  const context = { thread: { status: { type: 'active', activeFlags: [] } }, turns: [{ status: 'inProgress', items: [] }] };
  assert.equal(feedback.activityLabel(context), '正在处理');
  context.turns[0].items.push({ type: 'reasoning', _active: true });
  assert.equal(feedback.activityLabel(context), '思考中');
  context.turns[0].items.push({ type: 'imageView', path: '/tmp/shot.png', _active: true });
  assert.equal(feedback.activityLabel(context), '正在查看图片');
  setLanguage('en');
  assert.equal(feedback.activityLabel(context), 'Viewing image');
  context.turns[0].items.push({ type: 'imageGeneration', status: 'inProgress', _active: true });
  assert.equal(feedback.activityLabel(context), 'Generating image');
  setLanguage('zh-CN');
  assert.equal(feedback.activityLabel(context), '正在生成图片');
  context.thread.status.activeFlags.push('waitingOnApproval');
  assert.equal(feedback.conversationStatus(context), '等待审批');
  assert.equal(feedback.activityLabel(context), '等待审批');
  context.retrying = { codexErrorInfo: 'serverOverloaded' };
  assert.equal(feedback.activityLabel(context), '模型容量不足，等待自动重试');
  assert.equal(feedback.conversationStatus({ ...context, machine: { status: 'disconnected' } }), '机器未连接');
  assert.equal(feedback.activityLabel({ ...context, online: false }), '正在连接 Nexus');
  assert.equal(feedback.conversationStatus({ settings: { agentControl: { execution: 'paused' } } }), '已暂停');
  assert.equal(feedback.outcomeLabel('declined'), '已拒绝');
  assert.equal(feedback.outcomeLabel('cancelled'), '已取消');
  assert.equal(feedback.outcomeLabel('failed'), '执行失败');
});

test('native retry events survive command output, refresh and language changes', () => {
  const controller = new ConversationController({ onEvent() {}, onChange() {}, onError(error) { throw error; } });
  controller.select({ machineId: 'local', threadId: 'thread' });
  controller.buffering = false;
  let sequence = 0;
  const event = (method, params) => controller.handleEvent({ id: ++sequence, epoch: 'epoch', machineId: 'local', method,
    params: { threadId: 'thread', turnId: 'turn', ...params } });
  event('error', { willRetry: true, error: { codexErrorInfo: 'serverOverloaded', message: 'Capacity' } });
  event('item/commandExecution/outputDelta', { itemId: 'command', delta: 'output' });
  assert.equal(controller.retryLabel, 'Capacity');
  setLanguage('en');
  assert.equal(controller.retryLabel, 'Capacity');
  setLanguage('zh-CN');
  event('item/agentMessage/delta', { itemId: 'reply', delta: 'recovered' });
  assert.equal(controller.retryLabel, '');
});

test('API templates retain parameters, locale and raw details', async () => {
  const detail = { message: '名称已存在：demo', messageTemplate: '名称已存在：{0}', messageValues: ['demo'] };
  const error = new ApiError(detail.message, 409, detail);
  const node = { dataset: {} };
  feedbackNodes.push(node);
  feedback.setFeedback(node, error);
  assert.equal(node.textContent, '名称已存在：demo');
  setLanguage('en');
  assert.equal(node.textContent, 'Name already exists: demo');
  assert.equal(node.title, detail.message);
  const invalid = await responseError(new Response(JSON.stringify({ detail: [{ loc: ['body', 'name'], msg: 'required' }] }),
    { status: 422, headers: { 'Content-Type': 'application/json' } }));
  assert.equal(invalid.message, 'Check the entered values');
  const unavailable = await responseError(new Response('Gateway failure', { status: 503 }));
  assert.equal(unavailable.message, 'Nexus cannot complete this request right now');
  setLanguage('zh-CN');
});
