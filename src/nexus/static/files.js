import { t } from './i18n.js';
import { api, query, responseError } from './api.js';

let imageVersionSequence = 0;
export const newImageVersion = () => `${Date.now()}-${++imageVersionSequence}`;

export const fileUrl = (machineId, path, preview = false, imageVersion) => `/api/machines/${encodeURIComponent(machineId)}/files/download${query({ path, ...(preview ? { preview: true, v: imageVersion ?? newImageVersion() } : {}) })}`;

const maxBufferedDownloadBytes = 64 * 1024 * 1024;
const handleWriteRetryDelays = [150, 500];

const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

function isHandleStateError(error) {
  return ['InvalidStateError', 'NoModificationAllowedError'].includes(error?.name)
    || /state cached in an interface object|state had changed since it was read from disk/i.test(error?.message || '');
}

function triggerBrowserDownload(url, name, revoke = false) {
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  if (revoke) setTimeout(() => URL.revokeObjectURL(url), 60_000)?.unref?.();
}

function shouldBufferDownload(response) {
  const header = response.headers?.get?.('Content-Length');
  const length = header == null || header === '' ? NaN : Number(header);
  return !response.body || (Number.isFinite(length) && length >= 0 && length <= maxBufferedDownloadBytes);
}

async function writeBlobToHandle(handle, blob, retryDelays = handleWriteRetryDelays) {
  let attempt = 0;
  while (true) {
    let writable;
    try {
      writable = await handle.createWritable();
      await writable.write(blob);
      await writable.close();
      return;
    } catch (error) {
      if (writable) await writable.abort().catch(() => {});
      if (!isHandleStateError(error) || attempt >= retryDelays.length) throw error;
      await wait(retryDelays[attempt++]);
    }
  }
}

export async function downloadFile(machineId, path, { retryDelays = handleWriteRetryDelays } = {}) {
  const name = path.split('/').pop() || 'download';
  const targetUrl = fileUrl(machineId, path);
  let handle;
  if (window.showSaveFilePicker) {
    try {
      handle = await window.showSaveFilePicker({ id: 'nexus-download', suggestedName: name, startIn: 'downloads' });
    } catch (error) {
      if (error.name === 'AbortError') return false;
      if (!isHandleStateError(error)) throw error;
    }
  }
  const response = await fetch(targetUrl, { cache: 'no-store' });
  if (!response.ok) throw await responseError(response);
  if (handle) {
    if (shouldBufferDownload(response)) {
      const blob = await response.blob();
      try {
        await writeBlobToHandle(handle, blob, retryDelays);
        return true;
      } catch (error) {
        if (!isHandleStateError(error)) throw error;
        triggerBrowserDownload(URL.createObjectURL(blob), name, true);
        return false;
      }
    }
    let writable;
    try {
      writable = await handle.createWritable();
      await response.body.pipeTo(writable);
      return true;
    } catch (error) {
      if (writable) await writable.abort().catch(() => {});
      await response.body?.cancel?.().catch(() => {});
      if (!isHandleStateError(error)) throw error;
      triggerBrowserDownload(targetUrl, name);
      return false;
    }
  }
  if (!shouldBufferDownload(response)) {
    await response.body?.cancel?.().catch(() => {});
    triggerBrowserDownload(targetUrl, name);
    return false;
  }
  triggerBrowserDownload(URL.createObjectURL(await response.blob()), name, true);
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

export function fileAttachment(machineId, file, kind = 'file') {
  const image = kind === 'image';
  return {
    name: file.name || file.path.split('/').pop(), path: file.path,
    ...(image ? { preview: fileUrl(machineId, file.path, true) } : {}),
    input: image ? { type: 'localImage', path: file.path } : { type: 'text', text: `Attached file: ${file.path}` },
  };
}
