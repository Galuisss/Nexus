import { t } from './i18n.js';
import { ApiError, api, query, responseError } from './api.js';

export const NEXUS_FILE_DRAG_TYPE = 'application/x-nexus-file';

const extensionMimeTypes = {
  png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp',
  gif: 'image/gif', bmp: 'image/bmp', svg: 'image/svg+xml', ico: 'image/x-icon', avif: 'image/avif',
  mp3: 'audio/mpeg', wav: 'audio/wav', ogg: 'audio/ogg', m4a: 'audio/mp4',
  aac: 'audio/aac', flac: 'audio/flac', opus: 'audio/opus', weba: 'audio/webm',
  mp4: 'video/mp4', webm: 'video/webm', mov: 'video/quicktime', m4v: 'video/mp4', ogv: 'video/ogg', mkv: 'video/x-matroska',
  pdf: 'application/pdf', zip: 'application/zip', gz: 'application/gzip', tar: 'application/x-tar',
  json: 'application/json', xml: 'application/xml', csv: 'text/csv',
  html: 'text/html', htm: 'text/html', css: 'text/css', js: 'text/javascript', mjs: 'text/javascript',
  md: 'text/markdown', markdown: 'text/markdown', txt: 'text/plain', log: 'text/plain',
  eml: 'message/rfc822', yaml: 'application/yaml', yml: 'application/yaml',
};

export function fileMimeType(name = '') {
  const dot = name.lastIndexOf('.');
  const ext = dot > 0 ? name.slice(dot + 1).toLowerCase() : '';
  return extensionMimeTypes[ext] || 'application/octet-stream';
}

function cleanMimeType(mimeType, name) {
  const clean = typeof mimeType === 'string' ? mimeType.split(';')[0].trim().toLowerCase() : '';
  return /^[^:\s/;]+\/[^:\s/;]+$/.test(clean) ? clean : fileMimeType(name);
}

export function downloadDragPayload(machineId, file, baseUrl = globalThis.location?.href || 'http://localhost') {
  const rawName = file?.name || file?.path?.split('/').pop() || 'download';
  const filename = rawName.replace(/[:/\\\r\n\0]+/g, '_').trim() || 'download';
  const mimeType = cleanMimeType(file?.mimeType, rawName);
  const url = new URL(fileUrl(machineId, file.path), baseUrl).href;
  return { mimeType, filename, url, downloadUrl: `${mimeType}:${filename}:${url}` };
}

export function startFileDrag(dataTransfer, machineId, file, baseUrl) {
  if (!dataTransfer || !machineId || !file?.path || file.isDirectory) return null;
  const payload = downloadDragPayload(machineId, file, baseUrl);
  dataTransfer.effectAllowed = 'copy';
  try { dataTransfer.setData('DownloadURL', payload.downloadUrl); }
  catch { /* Non-Chromium browsers may reject DownloadURL. */ }
  try {
    dataTransfer.setData(NEXUS_FILE_DRAG_TYPE, JSON.stringify({
      machineId, path: file.path, name: file.name || payload.filename,
    }));
  } catch { /* Ignore custom drag tag errors. */ }
  return payload;
}

export function isExternalFileDrag(dataTransfer, internalDragging = false) {
  if (internalDragging || !dataTransfer) return false;
  const types = [...(dataTransfer.types || [])];
  if (types.includes(NEXUS_FILE_DRAG_TYPE)) return false;
  if (dataTransfer.items?.length) return [...dataTransfer.items].some(item => item.kind === 'file');
  return types.includes('Files');
}

export function snapshotDroppedEntries(dataTransfer) {
  const entries = [];
  const files = [];
  if (dataTransfer?.items?.length) {
    for (const item of dataTransfer.items) {
      if (item.kind !== 'file') continue;
      const entry = typeof item.webkitGetAsEntry === 'function' ? item.webkitGetAsEntry() : null;
      if (entry) {
        entries.push(entry);
        continue;
      }
      const file = typeof item.getAsFile === 'function' ? item.getAsFile() : null;
      if (file) files.push(file);
    }
  } else if (dataTransfer?.files?.length) {
    files.push(...dataTransfer.files);
  }
  return { entries, files };
}

function readEntryFile(entry) {
  return new Promise((resolve, reject) => entry.file(resolve, reject));
}

function readAllDirectoryEntries(directoryEntry) {
  const reader = directoryEntry.createReader();
  const collected = [];
  return new Promise((resolve, reject) => {
    const readBatch = () => {
      reader.readEntries(batch => {
        if (!batch.length) {
          resolve(collected);
          return;
        }
        collected.push(...batch);
        readBatch();
      }, reject);
    };
    readBatch();
  });
}

async function traverseEntry(entry, prefix, files, directories) {
  const relativePath = prefix ? `${prefix}/${entry.name}` : entry.name;
  if (entry.isFile) {
    const file = await readEntryFile(entry);
    files.push({ file, relativePath });
    return;
  }
  if (entry.isDirectory) {
    const children = await readAllDirectoryEntries(entry);
    if (!children.length) {
      directories.push(relativePath);
      return;
    }
    for (const child of children) {
      await traverseEntry(child, relativePath, files, directories);
    }
  }
}

export async function collectDroppedItems(snapshot) {
  const files = [];
  const directories = [];
  let hasFolders = false;
  for (const entry of snapshot?.entries || []) {
    if (entry.isDirectory) hasFolders = true;
    await traverseEntry(entry, '', files, directories);
  }
  for (const file of snapshot?.files || []) {
    const relativePath = (file.webkitRelativePath || file.name || '').replace(/^\/+|\/+$/g, '');
    if (!relativePath) continue;
    if (relativePath.includes('/')) hasFolders = true;
    files.push({ file, relativePath });
  }
  return { files, directories, hasFolders };
}

let imageVersionSequence = 0;
export const newImageVersion = () => `${Date.now()}-${++imageVersionSequence}`;

export const fileUrl = (machineId, path, preview = false, imageVersion) => `/api/machines/${encodeURIComponent(machineId)}/files/download${query({ path, ...(preview ? { preview: true, v: imageVersion ?? newImageVersion() } : {}) })}`;

const maxBufferedDownloadBytes = 64 * 1024 * 1024;

function triggerBrowserDownload(url, name, revoke = false) {
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  if (revoke) setTimeout(() => URL.revokeObjectURL(url), 60_000)?.unref?.();
}

function contentLengthOf(response) {
  const header = response.headers?.get?.('Content-Length');
  const length = header == null || header === '' ? NaN : Number(header);
  return Number.isFinite(length) && length >= 0 ? length : null;
}

export async function downloadFile(machineId, path) {
  const name = path.split('/').pop() || 'download';
  const targetUrl = fileUrl(machineId, path);
  const response = await fetch(targetUrl, { cache: 'no-store' });
  if (!response.ok) throw await responseError(response);
  const expectedLength = contentLengthOf(response);
  if (expectedLength != null && expectedLength > maxBufferedDownloadBytes) {
    await response.body?.cancel?.().catch(() => {});
    triggerBrowserDownload(targetUrl, name);
    return false;
  }
  const blob = await response.blob();
  const encoding = response.headers?.get?.('Content-Encoding');
  if (!encoding && expectedLength != null && blob.size !== expectedLength) {
    throw new Error(t("文件下载不完整，请重试"));
  }
  triggerBrowserDownload(URL.createObjectURL(blob), name, true);
  return false;
}

export function setupFileDownloads(toast) {
  document.addEventListener('click', async event => {
    const button = event.target.closest('button[data-download-path]');
    if (!button || button.disabled) return;
    button.disabled = true;
    try {
      if (await downloadFile(button.dataset.downloadMachine, button.dataset.downloadPath)) toast("文件已保存");
    } catch (error) {
      toast(error, true);
    } finally {
      button.disabled = false;
    }
  });
}

export function localFileReference(reference) {
  if (typeof reference !== 'string') return null;
  if (/^sandbox:/i.test(reference)) {
    reference = reference.replace(/^sandbox:(?:\/\/+(?=[^/]))?/i, match => (match.length > 8 ? '/' : ''));
  } else if (/^file:/i.test(reference)) {
    reference = reference.replace(/^file:(?:\/\/(?:localhost)?\/+|\/(?!\/))/i, '/');
  }
  reference = reference.replace(/^([^?#]*[/.][^?#]*?):\d+(?::\d+)?(?=$|[?#])/, '$1');
  return reference && !/^(?:[a-z][a-z\d+.-]*:|\/\/|#)/i.test(reference) ? reference : null;
}

export function localFilePath(base, reference) {
  reference = localFileReference(reference);
  if (!reference) return null;
  const encoded = base.split('/').map(encodeURIComponent).join('/');
  return decodeURIComponent(new URL(reference, `file://${encoded}`).pathname);
}

export const filePreviewUrl = (machineId, file) => `#files${query({ machineId, path: file.slice(0, file.lastIndexOf('/')) || '/', file })}`;

export async function uploadFiles(machineId, directory, files) {
  const body = new FormData();
  body.append('directory', directory);
  for (const file of files) body.append('files', file, file.name || t("图片.png"));
  return api(`/machines/${encodeURIComponent(machineId)}/files`, { method: 'POST', body, timeout: 600_000 });
}

function xhrError(xhr) {
  const contentType = xhr.getResponseHeader('Content-Type') || '';
  let payload = {};
  if (contentType.includes('application/json') && xhr.responseText) {
    try { payload = JSON.parse(xhr.responseText); }
    catch { return new ApiError('Nexus 返回了无效的响应，请刷新页面', 502); }
  }
  const error = payload.error || payload.detail;
  const messages = {
    400: '请求内容有误', 401: '请重新登录', 403: '没有权限执行此操作',
    404: '找不到请求的内容', 409: '内容已更新，请刷新后重试', 422: '请检查填写的内容',
    429: '请求过于频繁，请稍后重试', 500: 'Nexus 服务出错',
    502: 'Nexus 暂时无法完成请求', 503: 'Nexus 暂时无法完成请求', 504: '请求超时，请重试',
  };
  const detail = error && !Array.isArray(error) ? error : {
    message: messages[xhr.status] || '请求失败',
    additionalDetails: error ? JSON.stringify(error) : `HTTP ${xhr.status} ${xhr.statusText}`,
  };
  return new ApiError(typeof detail === 'string' ? detail : detail.message, xhr.status, detail);
}

export async function uploadDirectoryItems(
  machineId,
  directory,
  { files = [], directories = [], overwrite = false, onProgress, signal } = {},
) {
  const body = new FormData();
  body.append('directory', directory);
  if (overwrite) body.append('overwrite', 'true');
  const nested = directories.length > 0 || files.some(item => item.relativePath.includes('/'));
  for (const item of files) {
    const basename = item.relativePath.split('/').pop() || item.file.name || t("图片.png");
    body.append('files', item.file, basename);
    if (nested) body.append('relativePaths', item.relativePath);
  }
  for (const dir of directories) body.append('directories', dir);

  const path = `/machines/${encodeURIComponent(machineId)}/files`;
  if (typeof XMLHttpRequest !== 'function' || (!onProgress && !signal)) {
    return api(path, { method: 'POST', body, timeout: 600_000 });
  }
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const abort = () => xhr.abort();
    const cleanup = () => signal?.removeEventListener('abort', abort);
    if (signal?.aborted) {
      reject(Object.assign(new Error('Aborted'), { name: 'AbortError' }));
      return;
    }
    signal?.addEventListener('abort', abort, { once: true });
    xhr.open('POST', `/api${path}`);
    xhr.timeout = 600_000;
    xhr.upload?.addEventListener('progress', event => {
      if (event.lengthComputable) onProgress?.({ loaded: event.loaded, total: event.total });
    });
    xhr.addEventListener('load', () => {
      cleanup();
      if (xhr.status >= 200 && xhr.status < 300) {
        try { resolve(xhr.responseText ? JSON.parse(xhr.responseText) : {}); }
        catch { reject(new ApiError('Nexus 返回了无效的响应，请刷新页面', 502)); }
      } else {
        reject(xhrError(xhr));
      }
    });
    xhr.addEventListener('error', () => {
      cleanup();
      reject(new ApiError('无法连接 Nexus，请检查网络连接', 0));
    });
    xhr.addEventListener('timeout', () => {
      cleanup();
      reject(new ApiError('请求超时，请重试', 504));
    });
    xhr.addEventListener('abort', () => {
      cleanup();
      reject(Object.assign(new Error('Aborted'), { name: 'AbortError' }));
    });
    xhr.send(body);
  });
}

export function fileAttachment(machineId, file, kind = 'file') {
  const image = kind === 'image';
  return {
    name: file.name || file.path.split('/').pop(), path: file.path,
    ...(image ? { preview: fileUrl(machineId, file.path, true) } : {}),
    input: image ? { type: 'localImage', path: file.path } : { type: 'text', text: `Attached file: ${file.path}` },
  };
}
