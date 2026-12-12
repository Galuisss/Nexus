import { errorText } from './feedback.js';
export class ApiError extends Error {
  constructor(message, status, detail) {
    super(errorText(detail || { message }));
    this.status = status;
    this.detail = detail || { message };
  }
}

export async function responseError(response) {
  const payload = response.headers.get('Content-Type')?.includes('application/json')
    ? await response.json() : {};
  const error = payload.error || payload.detail;
  const messages = {
    400: '请求内容有误', 401: '请重新登录', 403: '没有权限执行此操作',
    404: '找不到请求的内容', 409: '内容已更新，请刷新后重试', 422: '请检查填写的内容',
    429: '请求过于频繁，请稍后重试', 500: 'Nexus 服务出错',
    502: 'Nexus 暂时无法完成请求', 503: 'Nexus 暂时无法完成请求', 504: '请求超时，请重试',
  };
  const detail = error && !Array.isArray(error) ? error : {
    message: messages[response.status] || '请求失败',
    additionalDetails: error ? JSON.stringify(error) : `HTTP ${response.status} ${response.statusText}`,
  };
  return new ApiError(typeof detail === 'string' ? detail : detail.message, response.status, detail);
}

export async function api(path, options = {}) {
  const { timeout = 30_000, ...request } = options;
  const signal = AbortSignal.timeout(timeout);
  const form = request.body instanceof FormData;
  try {
    const response = await fetch(`/api${path}`, {
      ...request, signal,
      headers: { ...(form ? {} : { 'Content-Type': 'application/json' }), ...request.headers },
      body: request.body === undefined ? undefined : form ? request.body : JSON.stringify(request.body),
    });
    if (!response.ok) throw await responseError(response);
    const payload = response.status === 204 ? {} : await response.json();
    return payload;
  } catch (error) {
    if (signal.aborted) throw new ApiError('请求超时，请重试', 504);
    if (error instanceof TypeError) throw new ApiError('无法连接 Nexus，请检查网络连接', 0);
    if (error instanceof SyntaxError) throw new ApiError('Nexus 返回了无效的响应，请刷新页面', 502);
    throw error;
  }
}

export function query(values) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(values)) {
    if (value !== undefined && value !== null && value !== '') params.set(key, value);
  }
  return params.size ? `?${params}` : '';
}

export function threadPath(machineId, threadId) {
  return `/machines/${encodeURIComponent(machineId)}/threads/${encodeURIComponent(threadId)}`;
}

export function openEvents(onEvent, onConnection = () => {}) {
  let source;
  let closed = false;
  let timer;
  let cursor;
  let views = '';
  let updatePending = false;
  let lastActivity = performance.now();
  let failures = 0;
  let streamError = false;
  let online;
  const staleAfter = 30_000;

  function report(reason, elapsed = 0) {
    const detail = {
      reason, failures, silent_ms: Math.max(0, performance.now() - lastActivity), elapsed_ms: elapsed,
    };
    console.info('Nexus connection', detail);
    fetch('/api/client-events', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(detail), signal: AbortSignal.timeout(2000),
    }).catch(() => {});
  }

  function setOnline(value) {
    if (online === value) return;
    online = value;
    onConnection(value);
  }

  function activity() {
    if (streamError || online === false) report('recovered');
    lastActivity = performance.now();
    failures = 0;
    streamError = false;
    setOnline(true);
  }

  function connect() {
    source?.close();
    const params = new URLSearchParams(views);
    params.set('scoped', '1');
    if (cursor) { params.set('after', cursor.id); params.set('epoch', cursor.epoch); }
    const current = source = new EventSource(`/api/events${params.size ? `?${params}` : ''}`);
    const active = () => !closed && source === current;
    current.addEventListener('cursor', event => {
      if (!active()) return;
      cursor = JSON.parse(event.data);
      activity();
    });
    current.addEventListener('heartbeat', () => { if (active()) activity(); });
    const receive = event => {
      if (!active()) return;
      const payload = JSON.parse(event.data);
      cursor = { id: payload.id, epoch: payload.epoch };
      activity();
      onEvent(payload);
    };
    current.addEventListener('nexus', receive);
    current.onmessage = receive;
    current.onopen = () => { if (active()) activity(); };
    current.onerror = () => {
      if (!active()) return;
      if (!streamError) report('stream-error');
      streamError = true;
    };
  }

  async function checkConnection() {
    const started = performance.now();
    try {
      if (source.readyState === EventSource.OPEN && started - lastActivity < 20_000) return;
      await api('/config', { cache: 'no-store', timeout: 5000 });
      if (closed) return;
      failures = 0;
      if (source.readyState === EventSource.CLOSED || performance.now() - lastActivity >= staleAfter) connect();
    } catch {
      if (closed) return;
      failures += 1;
      report('probe-failed', performance.now() - started);
      if (failures >= 2 && performance.now() - lastActivity >= staleAfter) {
        if (online !== false) report('disconnected');
        setOnline(false);
      }
    } finally {
      if (!closed) timer = setTimeout(checkConnection, 10000);
    }
  }

  connect();
  timer = setTimeout(checkConnection, 10000);
  return {
    setViews(threads) {
      const params = new URLSearchParams();
      for (const ref of [...new Set(threads.map(thread => `${thread.machineId}/${thread.threadId}`))].sort()) params.append('view', ref);
      const next = params.toString();
      if (next === views || closed) return;
      views = next;
      if (updatePending) return;
      updatePending = true;
      queueMicrotask(() => {
        updatePending = false;
        if (!closed) connect();
      });
    },
    close() {
      closed = true;
      clearTimeout(timer);
      source.close();
    },
  };
}
