import { t } from './i18n.js';

// Fallback labels for errors without a native message.
const causes = {
  serverOverloaded: '模型容量不足',
  flexUnavailable: 'Flex 服务暂不可用',
  policyCapacityUnavailable: '当前请求的模型容量不足',
  usageLimitExceeded: '账号用量已达上限',
  rateLimitExceeded: '模型请求过于频繁',
  sessionBudgetExceeded: '会话预算已用尽',
  contextWindowExceeded: '上下文已达上限',
  modelNotFound: '所选模型不可用',
  unauthorized: '账号认证已失效，请重新登录',
  internalServerError: '模型服务出错',
  httpConnectionFailed: '模型服务连接失败',
  responseStreamConnectionFailed: '模型服务连接失败',
  responseStreamDisconnected: '模型响应中断',
  responseTooManyFailedAttempts: '模型请求重试次数已用尽',
  activeTurnNotSteerable: '当前操作完成后才能发送消息',
  threadRollbackFailed: '恢复会话历史失败',
  sandboxError: '执行环境出错',
  inferenceHookDenied: '工作区规则拒绝了此次模型请求',
  cyberPolicy: '此次请求受到安全策略限制',
  misalignmentPolicyViolation: '此次请求受到安全策略限制',
  tooManyDenials: '操作多次被拒绝，执行已停止',
};

function errorInfo(error) {
  const detail = error?.detail || error?.errorDetail || error;
  if (typeof detail === 'string') return { message: detail };
  return detail || {};
}

export function errorDetail(error) {
  const detail = errorInfo(error);
  return [...new Set([detail.message, detail.additionalDetails].filter(Boolean))].join('\n');
}

export function errorText(error, { retrying = false } = {}) {
  const detail = errorInfo(error);
  if (detail.errors) return detail.errors.map(item =>
    `${item.botId ? `${item.botId}: ` : ''}${errorText(item.errorDetail || item.error || item)}`).join('\n');
  const info = detail.codexErrorInfo || detail.data?.codexErrorInfo;
  const original = (info || retrying) && errorDetail(detail);
  if (original) return original;
  const code = typeof info === 'string' ? info : info && Object.keys(info)[0];
  const status = detail.statusCode || (typeof info === 'object' && info?.[code]?.httpStatusCode);
  let message = causes[code];
  if (!message && status) message = ({
    429: '模型请求过于频繁', 500: '模型服务出错', 502: '模型服务连接失败',
    503: '模型服务暂不可用', 504: '模型服务响应超时',
  })[status];
  let text = message ? t(message) : detail.messageTemplate
    ? t(detail.messageTemplate, ...detail.messageValues)
    : t(detail.message || (retrying ? '模型请求失败' : '操作失败'));
  if (retrying) text = t('{0}，等待自动重试', text);
  return text;
}

// Keep the original error on the node so a language switch can render it again.
export function setFeedback(node, error) {
  node.feedback = error;
  node.dataset.feedback = '';
  node.textContent = error ? errorText(error) : '';
  node.title = error ? errorDetail(error) : '';
}
window.addEventListener('nexus:languagechange', () => {
  document.querySelectorAll('[data-feedback]').forEach(node => setFeedback(node, node.feedback));
});

const machineStates = {
  connected: '已连接', connecting: '正在连接机器', reconnecting: '正在重连机器',
  disconnected: '机器未连接', error: '机器连接失败',
};
export const machineLabel = machine => t(machineStates[machine?.status] || '机器状态未知');
export const connectionLabel = (online, machine) => !online ? t('正在连接 Nexus')
  : machine?.status && machine.status !== 'connected' ? machineLabel(machine) : '';

export function waitingLabel(thread) {
  const flags = thread?.status?.activeFlags || [];
  if (flags.includes('waitingOnApproval')) return t('等待审批');
  if (flags.includes('waitingOnUserInput')) return t('等待回答');
  return '';
}

const turnRunning = turn => ['inProgress', 'active', 'running'].includes(turn?.status);
export function conversationFeedback({ thread, turns = [], retrying, settings = {}, online = true, machine } = {}) {
  const connection = connectionLabel(online, machine);
  if (connection) return { phase: 'connection', label: connection };
  if (thread?.archived) return { phase: 'archived', label: t('已归档') };
  if (retrying) return { phase: 'retrying', label: errorText(retrying, { retrying: true }) };
  const waiting = waitingLabel(thread);
  if (waiting) return { phase: 'waiting', label: waiting };
  if (settings.agentControl?.execution === 'stopping') return { phase: 'stopping', label: t('正在停止代理树') };
  if (settings.agentControl?.execution === 'paused') return { phase: 'paused', label: t('已暂停') };
  const turn = turns.at(-1);
  if (settings.activeSubagents > 0 && !turnRunning(turn)) return { phase: 'subagents', label: t('子代理运行中') };
  const status = typeof thread?.status === 'string' ? thread.status : thread?.status?.type;
  if (status === 'active' || turnRunning(turn)) return { phase: 'running', label: t('运行中') };
  if (status === 'systemError' || turn?.status === 'failed') return { phase: 'failed', label: t('运行失败') };
  if (turn?.status === 'interrupted') return { phase: 'interrupted', label: t('已中断') };
  return { phase: 'idle', label: t(({ idle: '就绪', notLoaded: '未运行' })[status] || '状态未知') };
}

export const conversationStatus = context => conversationFeedback(context).label;

export function activityLabel(context) {
  const status = conversationFeedback(context);
  if (status.phase !== 'running') return status.label;
  const turn = [...(context.turns || [])].reverse().find(turnRunning);
  const item = [...(turn?.items || [])].reverse().find(item => item._active
    ?? (['inProgress', 'running'].includes(item.status)
      || (['contextCompaction', 'toolCallCompaction'].includes(item.type) && item.completedAtMs == null)));
  if (!item) return t('正在处理');
  const label = ({
    reasoning: '思考中', agentMessage: '正在回复', contextCompaction: '正在压缩上下文',
    toolCallCompaction: '正在压缩工具返回', commandExecution: '正在执行命令',
    fileChange: '正在修改文件', webSearch: '正在搜索网页',
    imageView: '正在查看图片', imageGeneration: '正在生成图片',
  })[item.type];
  if (label) return t(label);
  if (item.type === 'collabAgentToolCall') return t(({
    wait: '正在等待子代理', spawnAgent: '正在启动子代理', resumeAgent: '正在恢复子代理',
    sendInput: '正在向子代理发送输入', closeAgent: '正在关闭子代理',
  })[item.tool] || '正在与子代理协作');
  return item.progressMessage || t('正在调用工具');
}

const outcomes = {
  completed: '已完成', failed: '执行失败', errored: '执行失败', declined: '已拒绝',
  cancelled: '已取消', interrupted: '已中断', shutdown: '已关闭', notFound: '未找到',
  pendingInit: '等待初始化', running: '运行中', inProgress: '运行中',
  started: '已启动', interacted: '已交互', active: '进行中', paused: '已暂停',
  blocked: '受阻', usageLimited: '用量已达上限', budgetLimited: '预算已用尽', complete: '已完成',
};
export const outcomeLabel = status => t(outcomes[status] || '状态未知');
