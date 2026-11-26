import { t } from './i18n.js?v=158';
import { api, query } from './api.js?v=158';

let imageVersionSequence = 0;
export const newImageVersion = () => `${Date.now()}-${++imageVersionSequence}`;

export const fileUrl = (machineId, path, preview = false, imageVersion) => `/api/machines/${encodeURIComponent(machineId)}/files/download${query({ path, ...(preview ? { preview: true, v: imageVersion ?? newImageVersion() } : {}) })}`;

export async function downloadFile(machineId, path) {
  const name = path.split('/').pop();
  let handle;
  if (window.showSaveFilePicker) {
    try {
      handle = await window.showSaveFilePicker({ id: 'nexus-download', suggestedName: name, startIn: 'downloads' });
    } catch (error) {
      if (error.name === 'AbortError') return false;
      throw error;
    }
  }
  const response = await fetch(fileUrl(machineId, path), { cache: 'no-store' });
  if (!response.ok) {
    const payload = await response.json();
    throw new Error(payload.error?.message || t("无法读取文件"));
  }
  if (handle) {
    const writable = await handle.createWritable();
    await response.body.pipeTo(writable);
    return true;
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
  return false;
}

export function setupFileDownloads(toast) {
  document.addEventListener('click', async event => {
    const button = event.target.closest('button[data-download-path]');
    if (!button || button.disabled) return;
    button.disabled = true;
    try {
      if (await downloadFile(button.dataset.downloadMachine, button.dataset.downloadPath)) toast(t("文件已保存"));
    } catch (error) {
      toast(error.message, true);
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
