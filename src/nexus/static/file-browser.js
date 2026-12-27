import { errorText, setFeedback } from './feedback.js';
import { t } from './i18n.js';
import { api, query, responseError } from './api.js';
import {
  collectDroppedItems, filePreviewUrl, fileUrl, isExternalFileDrag,
  localFilePath, localFileReference, newImageVersion, snapshotDroppedEntries, startFileDrag, uploadDirectoryItems,
} from './files.js';
import { icon } from './icons.js';
import { h } from './views.js';
import { markdown, wrapPreviewImage, previewImageFromEvent } from './markdown.js';
import { createImageViewerElement, mountImageViewer } from './image-viewer.js';
import { createVideoViewerElement, mountMediaPlayback, mountVideoViewer } from './media-viewer.js';
import { mountMermaid } from './mermaid.js';
import { setupMachineFilter } from './machine-filter.js';
import { copyText, showContextMenu } from './context-menu.js';
import { PDFPreview } from './pdf-viewer.js';
import { parseEmail, renderEmail } from './email-preview.js';

const $ = id => document.getElementById(id);
const imagePattern = /\.(png|jpe?g|webp|gif|bmp|svg|ico|avif)$/i;
const audioPattern = /\.(mp3|wav|ogg|m4a|aac|flac|opus|weba)$/i;
const videoPattern = /\.(mp4|webm|mov|m4v|ogv|mkv)$/i;
const htmlPattern = /\.html?$/i;
const markdownPattern = /\.(md|markdown|mdown)$/i;
const htmlSandbox = 'allow-scripts allow-forms allow-modals allow-popups allow-popups-to-escape-sandbox allow-downloads';
const maxTextPreviewSize = 2 * 1024 * 1024;
const maxBufferedMediaSize = 64 * 1024 * 1024;
const fileIcon = name => (
  imagePattern.test(name) ? 'image'
    : audioPattern.test(name) ? 'music'
      : videoPattern.test(name) ? 'video'
        : htmlPattern.test(name) ? 'globe'
          : 'file-code'
);
function htmlWithBase(html, baseUrl) {
  const tag = `<base href="${h(baseUrl)}">`;
  if (/<base\b/i.test(html)) return html;
  if (/<head\b[^>]*>/i.test(html)) return html.replace(/<head\b[^>]*>/i, match => `${match}${tag}`);
  return `${tag}${html}`;
}
const editorText = text => text.replace(/\r\n?/g, '\n');
const directoryName = path => {
  if (!path || path === '/') return '/';
  const trimmed = path.replace(/\/+$/, '');
  return trimmed.split('/').pop() || '/';
};
const positionStorageKey = 'nexus-file-positions';
const positionKey = (machineId, path) => JSON.stringify([machineId, path]);
const nonTextInputTypes = new Set([
  'button', 'checkbox', 'color', 'file', 'hidden', 'image', 'radio', 'range', 'reset', 'submit',
]);

function isOtherEditable(node) {
  if (!node) return false;
  if (node.matches?.('.files-editor') || node.closest?.('.files-editor')) return false;
  if (node.isContentEditable) return true;
  const editable = node.closest?.('input, textarea, [contenteditable]');
  if (!editable) return false;
  if (editable.matches?.('input')) {
    return !nonTextInputTypes.has((editable.type || 'text').toLowerCase());
  }
  if (editable.matches?.('[contenteditable]')) {
    return editable.getAttribute?.('contenteditable') !== 'false';
  }
  return true;
}

function selectElementContents(element) {
  const selection = window.getSelection?.();
  if (!selection || typeof document.createRange !== 'function') return false;
  const range = document.createRange();
  range.selectNodeContents(element);
  selection.removeAllRanges();
  selection.addRange(range);
  return true;
}

export class FileBrowser {
  constructor({ onNavigate, onBack, onOpenNavigation, onOpenTerminal, openModal, closeModal, openImage, toast }) {
    this.onNavigate = onNavigate;
    this.toast = toast;
    this.onOpenTerminal = onOpenTerminal;
    this.openModal = openModal;
    this.closeModal = closeModal;
    this.openImage = openImage;
    this.paths = new Map();
    this.histories = new Map();
    this.positions = new Map();
    try { this.positions = new Map(JSON.parse(localStorage.getItem(positionStorageKey) || '[]')); }
    catch { /* Start with no saved reading positions. */ }
    this.entries = [];
    this.navigation = 0;
    this.objectUrl = null;
    this.draggingOut = false;
    this.dropTarget = null;
    this.draggedElement = null;
    this.uploadQueue = [];
    this.uploading = false;
    this.uploadAbort = null;
    this.uploadShowTimer = null;
    this.setupContextMenu();
    this.setupDragAndDrop();
    $('files-open-nav').addEventListener('click', onOpenNavigation);
    this.machineFilter = setupMachineFilter(([machine]) => {
      this.open({ machines: this.machines, machineId: machine.id });
    }, { id: 'files-machine-filter', multiple: false });
    $('files-directory-form').addEventListener('submit', event => {
      event.preventDefault();
      this.browse(this.resolveAddressInput($('files-directory').value));
    });
    $('files-back').addEventListener('click', () => this.travel(-1));
    $('files-forward').addEventListener('click', () => this.travel(1));
    $('files-parent').addEventListener('click', () => this.browse(this.parent));
    $('files-refresh').addEventListener('click', () => this.loadEntries());
    $('files-search').addEventListener('input', () => {
      $('clear-files-search').hidden = !$('files-search').value;
      clearTimeout(this.searchTimer);
      this.searchTimer = setTimeout(() => this.loadEntries(), 250);
    });
    $('files-search-mode').addEventListener('change', () => {
      clearTimeout(this.searchTimer);
      this.loadEntries();
    });
    $('clear-files-search').addEventListener('click', () => {
      clearTimeout(this.searchTimer);
      $('files-search').value = '';
      $('clear-files-search').hidden = true;
      $('files-search').focus();
      this.loadEntries();
    });
    $('files-list').addEventListener('click', event => {
      if (Date.now() < this.suppressClickUntil) { event.preventDefault(); return; }
      const entry = event.target.closest('[data-file-index]');
      if (!entry) return;
      const file = this.entries[Number(entry.dataset.fileIndex)];
      if (file.isDirectory) this.browse(file.path);
      else this.preview(file);
    });
    $('files-preview-back').addEventListener('click', onBack);
    $('files-preview-mode').addEventListener('click', () => {
      this.setTextMode(!this.source, this.editing);
    });
    $('files-edit').addEventListener('click', () => {
      this.draft = editorText(this.text);
      this.editReturnSource = Boolean(this.source);
      this.editorSelection = { start: 0, end: 0 };
      const content = $('files-preview-content');
      const entry = this.currentEntry;
      if (entry && content.classList.contains('files-text')) {
        entry.editorScroll = { top: content.scrollTop || 0, left: content.scrollLeft || 0 };
      }
      this.setTextMode(true, true);
    });
    $('files-save').addEventListener('click', () => this.save());
    $('files-cancel').addEventListener('click', () => {
      if (!this.canLeave()) return;
      $('files-edit-error').hidden = true;
      const editor = $('files-preview-content').querySelector('.files-editor');
      const editorScroll = editor ? { top: editor.scrollTop || 0, left: editor.scrollLeft || 0 } : null;
      const returnSource = Boolean(this.editReturnSource);
      const entry = this.currentEntry;
      const returningTextView = returnSource || (
        this.file
        && !markdownPattern.test(this.file.name)
        && !(this.htmlUrl && htmlPattern.test(this.file.name))
        && !this.email
      );
      if (entry && editorScroll && returningTextView) {
        entry[returnSource ? 'sourceScroll' : 'previewScroll'] = editorScroll;
      }
      this.setTextMode(returnSource);
      $('files-preview-content').focus?.({ preventScroll: true });
    });
    for (const container of [$('files-list'), $('files-preview-content')]) {
      container.addEventListener('scroll', () => this.rememberPosition(), { capture: true, passive: true });
      for (const type of ['wheel', 'touchstart', 'pointerdown', 'keydown']) {
        container.addEventListener(type, () => { this.positionRestore = null; }, { passive: true });
      }
    }
    const flushPosition = () => {
      this.rememberPosition();
      this.persistPositions();
    };
    window.addEventListener('pagehide', flushPosition);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'hidden') flushPosition();
    });
    $('files-preview-content').addEventListener('input', event => {
      if (!event.target.matches('.files-editor')) return;
      this.draft = event.target.value;
      this.updateEditorControls();
    });
    $('files-preview-content').addEventListener('keydown', event => {
      this.handleEditorKeydown(event);
    });
    document.addEventListener('keydown', event => {
      this.handleKeydown(event);
    });
    window.addEventListener('beforeunload', event => {
      flushPosition();
      if (!this.dirty && !this.saving) return;
      event.preventDefault();
      event.returnValue = '';
    });
    $('files-preview-content').addEventListener('click', event => {
      if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      const image = previewImageFromEvent(event);
      if (image && this.openImage) {
        event.preventDefault();
        this.openImage(image.currentSrc || image.src, { alt: image.alt });
        return;
      }
      const anchor = event.target.closest('a[href^="#"]:not([data-file-path])');
      if (anchor) {
        event.preventDefault();
        document.getElementById(anchor.getAttribute('href').slice(1))?.scrollIntoView();
        return;
      }
      const link = event.target.closest('a[data-file-path]');
      if (!link) return;
      event.preventDefault();
      const path = link.dataset.filePath;
      this.openPath(path);
    });
  }

  handleEditorKeydown(event) {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
    const editor = event.target;
    if (event.key !== 'Tab' || !editor?.matches?.('.files-editor')) return;
    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || editor.readOnly || editor.disabled) return;
    event.preventDefault();
    let inserted = false;
    try {
      inserted = typeof document.execCommand === 'function' && document.execCommand('insertText', false, '\t');
    } catch {
      inserted = false;
    }
    if (!inserted) {
      editor.setRangeText('\t', editor.selectionStart, editor.selectionEnd, 'end');
      editor.dispatchEvent(new Event('input', { bubbles: true }));
    }
  }

  handleKeydown(event) {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
    if ($('files-workspace').hidden) return;
    if (document.querySelector?.('dialog[open]')) return;
    const mod = (event.ctrlKey !== event.metaKey) && !event.altKey && !event.shiftKey;
    if (!mod) return;
    const key = (event.key || '').toLowerCase();
    if (key === 's') {
      if (!this.editing) return;
      event.preventDefault();
      this.save();
      return;
    }
    if (key === 'a') {
      this.handleSelectAll(event);
    }
  }

  handleSelectAll(event) {
    const target = event.target?.closest ? event.target : document.activeElement;
    if (isOtherEditable(target)) return false;
    if (target?.matches?.('.files-editor') || document.activeElement?.matches?.('.files-editor')) return false;
    const content = $('files-preview-content');
    const editor = content.querySelector('.files-editor');
    if (editor) {
      event.preventDefault();
      const { scrollTop, scrollLeft } = editor;
      editor.focus?.({ preventScroll: true });
      if (typeof editor.setSelectionRange === 'function') {
        editor.setSelectionRange(0, editor.value.length);
      } else {
        editor.select?.();
      }
      if (scrollTop !== undefined) editor.scrollTop = scrollTop;
      if (scrollLeft !== undefined) editor.scrollLeft = scrollLeft;
      return true;
    }
    event.preventDefault();
    if (content.classList.contains('files-text')) {
      return selectElementContents(content.querySelector('pre') || content);
    }
    if (content.classList.contains('files-markdown')) {
      return selectElementContents(content);
    }
    const previewError = content.querySelector('.files-preview-error');
    if (previewError) {
      return selectElementContents(previewError);
    }
    return false;
  }

  setupContextMenu() {
    const list = $('files-list');
    const cancel = () => { clearTimeout(this.longPress); this.longPress = null; };
    let closeMenu;
    let touchMenuOpened = false;
    const entryAt = target => {
      const row = target.closest('[data-file-entry]');
      return row && this.entries[Number(row.dataset.fileEntry)];
    };
    const show = (event, x = event.clientX, y = event.clientY) => {
      cancel();
      const { target } = event;
      const file = entryAt(target);
      const { machineId, path } = this;
      const items = [];
      if (file) {
        if (file.isDirectory) items.push(['terminal', t("打开终端"), async () => {
          try { await this.onOpenTerminal(machineId, file.path); }
          catch (error) { this.toast(error, true); }
        }]);
        items.push(
          ['copy', t("复制地址"), async () => {
            try {
              await copyText(file.path);
              this.toast("地址已复制");
            } catch (error) {
              this.toast(error, true);
            }
          }],
          ['pencil', t("重命名"), () => this.rename(file)],
        );
      } else if (path && this.paths.get(machineId) === path && !this.loading) {
        items.push(
          ['folder', t("新建文件夹"), () => this.create(machineId, path, true)],
          ['file-code', t("新建文件"), () => this.create(machineId, path, false)],
        );
      }
      if (!items.length) return false;
      closeMenu = showContextMenu({ target, x, y }, items);
      return true;
    };
    list.addEventListener('contextmenu', event => {
      event.preventDefault();
      show(event);
    });
    list.addEventListener('pointerdown', event => {
      cancel();
      if (event.pointerType === 'mouse') return;
      touchMenuOpened = false;
      const { clientX, clientY } = event;
      this.pressPosition = { clientX, clientY };
      this.longPress = setTimeout(() => {
        if (!show(event)) return;
        if (event.pointerType === 'touch') touchMenuOpened = true;
        else this.suppressClickUntil = Date.now() + 1000;
      }, 500);
    });
    list.addEventListener('pointermove', event => {
      if (this.longPress && Math.hypot(event.clientX - this.pressPosition.clientX, event.clientY - this.pressPosition.clientY) > 10) cancel();
    });
    for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) list.addEventListener(type, cancel);
    list.addEventListener('touchend', event => {
      if (touchMenuOpened) event.preventDefault();
      touchMenuOpened = false;
    }, { passive: false });
    list.addEventListener('scroll', () => { cancel(); closeMenu?.(); }, { passive: true });
    list.addEventListener('keydown', event => {
      if (event.key !== 'ContextMenu' && !(event.shiftKey && event.key === 'F10')) return;
      event.preventDefault();
      const bounds = event.target.getBoundingClientRect();
      show(event, bounds.left + 20, event.target === list ? bounds.top + 20 : bounds.bottom);
    });
  }

  setupDragAndDrop() {
    const workspace = $('files-workspace');
    const list = $('files-list');
    const previewToolbar = $('files-preview-toolbar');
    const previewContent = $('files-preview-content');

    const beginFileDrag = (event, file, { useCustomGhost = true, draggedElement = null } = {}) => {
      if (!file || file.isDirectory || !this.machineId) return;
      clearTimeout(this.longPress);
      this.longPress = null;
      this.draggingOut = true;
      this.clearDropTarget();
      startFileDrag(event.dataTransfer, this.machineId, file);
      if (useCustomGhost && event.dataTransfer?.setDragImage && document.body) {
        const ghost = document.createElement('div');
        ghost.className = 'files-drag-ghost';
        ghost.innerHTML = `${icon(fileIcon(file.name))}<span>${h(file.name)}</span>`;
        document.body.append(ghost);
        event.dataTransfer.setDragImage(ghost, 18, 18);
        requestAnimationFrame(() => ghost.remove());
      }
      if (draggedElement) {
        draggedElement.classList.add('dragging');
        this.draggedElement = draggedElement;
      }
    };

    const endFileDrag = () => {
      this.draggingOut = false;
      this.draggedElement?.classList.remove('dragging');
      this.draggedElement = null;
      this.clearDropTarget();
    };

    list.addEventListener('dragstart', event => {
      const row = event.target.closest?.('[data-file-entry]');
      const file = row && this.entries[Number(row.dataset.fileEntry)];
      if (!file || file.isDirectory) {
        event.preventDefault();
        return;
      }
      beginFileDrag(event, file, { useCustomGhost: true, draggedElement: row });
    });

    previewToolbar.addEventListener('dragstart', event => {
      if (!this.file) return;
      if (!event.target.closest?.('#files-preview-name, #files-preview-download')) return;
      beginFileDrag(event, this.file, { useCustomGhost: true });
    });

    previewContent.addEventListener('dragstart', event => {
      if (!this.file) return;
      if (event.target.closest?.('.files-image img')) {
        beginFileDrag(event, this.file, { useCustomGhost: false });
      } else if (event.target.closest?.('button[data-download-path]')) {
        beginFileDrag(event, this.file, { useCustomGhost: true });
      }
    });

    workspace.addEventListener('dragend', endFileDrag);
    window.addEventListener('dragend', endFileDrag);

    workspace.addEventListener('dragenter', event => {
      if (!isExternalFileDrag(event.dataTransfer, this.draggingOut)) return;
      event.preventDefault();
      const target = this.resolveDropTarget(event.target);
      if (target) this.setDropTarget(target);
    });

    workspace.addEventListener('dragover', event => {
      if (!isExternalFileDrag(event.dataTransfer, this.draggingOut)) return;
      event.preventDefault();
      const target = this.resolveDropTarget(event.target);
      if (target) {
        if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
        this.setDropTarget(target);
      } else {
        if (event.dataTransfer) event.dataTransfer.dropEffect = 'none';
        this.clearDropTarget();
      }
    });

    workspace.addEventListener('dragleave', event => {
      if (!workspace.contains?.(event.relatedTarget)) this.clearDropTarget();
    });

    workspace.addEventListener('drop', event => {
      if (!isExternalFileDrag(event.dataTransfer, this.draggingOut)) return;
      event.preventDefault();
      const target = this.resolveDropTarget(event.target);
      this.clearDropTarget();
      if (!target) return;
      const snapshot = snapshotDroppedEntries(event.dataTransfer);
      void this.handleDrop(this.machineId, target.directory, snapshot);
    });

    const showCancel = () => this.onCancelUpload?.();
    const cancelHandler = event => {
      if (event.target.closest?.('.files-upload-cancel')) showCancel();
    };
    $('files-upload-status')?.addEventListener('click', cancelHandler);

    document.addEventListener('dragenter', event => {
      if (workspace.hidden || !isExternalFileDrag(event.dataTransfer, this.draggingOut)) return;
      workspace.classList.add('drag-active');
    });
    document.addEventListener('dragleave', event => {
      if (!event.relatedTarget) this.clearDropTarget();
    });
    document.addEventListener('drop', () => this.clearDropTarget());

    window.addEventListener('blur', () => this.clearDropTarget());
    window.addEventListener('keydown', event => {
      if (event.key === 'Escape') this.clearDropTarget();
    });
  }

  resolveDropTarget(targetNode) {
    if (!this.machineId || !this.path) return null;
    const row = targetNode?.closest?.('[data-file-entry]');
    if (row) {
      const entry = this.entries[Number(row.dataset.fileEntry)];
      if (entry?.isDirectory) {
        return { directory: entry.path, name: entry.name, element: row, kind: 'folder' };
      }
    }
    const parentButton = targetNode?.closest?.('#files-parent');
    if (parentButton && !parentButton.disabled && this.parent && this.parent !== this.path) {
      return { directory: this.parent, name: directoryName(this.parent), element: parentButton, kind: 'parent' };
    }
    return { directory: this.path, name: directoryName(this.path), element: $('files-list'), kind: 'list' };
  }

  setDropTarget(target) {
    const previous = this.dropTarget;
    if (previous && previous.directory === target.directory && previous.element === target.element && previous.kind === target.kind) {
      return;
    }
    if (previous) {
      previous.element?.classList.remove('drop-target', 'drag-over');
    }
    $('files-workspace').classList.add('drag-active');
    if (target.kind === 'list') {
      $('files-list').classList.add('drag-over');
    } else {
      $('files-list').classList.remove('drag-over');
      target.element?.classList.add('drop-target');
    }
    const indicator = $('files-drop-indicator');
    if (indicator) {
      indicator.innerHTML = `${icon('upload')}<span>${h(t("上传到 {0}", target.name))}</span>`;
      indicator.hidden = false;
    }
    this.dropTarget = target;
  }

  clearDropTarget() {
    if (this.dropTarget) {
      this.dropTarget.element?.classList.remove('drop-target', 'drag-over');
      this.dropTarget = null;
    }
    $('files-list').classList.remove('drag-over');
    $('files-workspace').classList.remove('drag-active');
    const indicator = $('files-drop-indicator');
    if (indicator) indicator.hidden = true;
  }

  async handleDrop(machineId, directory, snapshot) {
    let payload;
    try {
      payload = await collectDroppedItems(snapshot);
    } catch {
      this.toast("无法读取拖入的文件", true);
      return;
    }
    if (!payload.files.length && !payload.directories.length) return;
    this.uploadQueue.push({ machineId, directory, payload, overwrite: false });
    if (!this.uploading) void this.drainUploadQueue();
  }

  async drainUploadQueue() {
    if (this.uploading) return;
    this.uploading = true;
    try {
      while (this.uploadQueue.length) {
        const job = this.uploadQueue.shift();
        await this.performUpload(job.machineId, job.directory, job.payload, job.overwrite);
      }
    } finally {
      this.uploading = false;
    }
  }

  showUploadStatus(label, percent, onCancel) {
    this.onCancelUpload = onCancel;
    const status = $('files-upload-status');
    if (!status) return;
    if (status.hidden || !status.querySelector('.files-upload-bar')) {
      status.innerHTML = `<div class="files-upload-row"><span class="files-upload-label"></span><span class="files-upload-percent"></span><button type="button" class="icon-button small files-upload-cancel" aria-label="${t("取消上传")}" data-tooltip="${t("取消上传")}" data-i18n-aria-label="取消上传" data-i18n-data-tooltip="取消上传">${icon('x')}</button></div><div class="files-upload-track"><div class="files-upload-bar"></div></div>`;
      status.hidden = false;
    }
    const labelNode = status.querySelector('.files-upload-label');
    const percentNode = status.querySelector('.files-upload-percent');
    const barNode = status.querySelector('.files-upload-bar');
    if (labelNode) labelNode.textContent = label;
    if (percentNode) percentNode.textContent = `${percent}%`;
    if (barNode) barNode.style.width = `${percent}%`;
  }

  hideUploadStatus() {
    clearTimeout(this.uploadShowTimer);
    this.uploadShowTimer = null;
    this.onCancelUpload = null;
    const status = $('files-upload-status');
    if (status) status.hidden = true;
  }

  async performUpload(machineId, directory, payload, overwrite = false) {
    const fileCount = payload.files.length;
    const dirCount = payload.directories.length;
    const itemLabel = fileCount === 1 && !dirCount
      ? payload.files[0].file.name
      : fileCount > 0 ? t("{0} 个文件", fileCount) : t("{0} 个文件夹", dirCount);
    const statusLabel = t("正在上传 {0}", itemLabel);
    const controller = new AbortController();
    this.uploadAbort = controller;
    let progressPercent = 0;
    let statusVisible = false;
    this.uploadShowTimer = setTimeout(() => {
      statusVisible = true;
      this.showUploadStatus(statusLabel, progressPercent, () => controller.abort());
    }, 150);

    try {
      const result = await uploadDirectoryItems(machineId, directory, {
        files: payload.files,
        directories: payload.directories,
        overwrite,
        signal: controller.signal,
        onProgress: ({ loaded, total }) => {
          if (!total) return;
          progressPercent = Math.min(100, Math.round((loaded / total) * 100));
          if (statusVisible) this.showUploadStatus(statusLabel, progressPercent, () => controller.abort());
        },
      });
      this.hideUploadStatus();
      const viewingTarget = this.machineId === machineId && (
        this.path === directory || (this.path && directory.startsWith(`${this.path === '/' ? '' : this.path}/`))
      );
      if (viewingTarget) {
        const overwrittenCurrent = Boolean(
          this.file?.path && result?.files?.some(item => item.path === this.file.path),
        );
        await this.navigate(
          { path: this.path, file: this.file?.path || null },
          { reload: true, refreshPreview: overwrittenCurrent },
        );
      }
      if (fileCount === 1 && !dirCount) {
        this.toast({ messageTemplate: '已上传 {0}', messageValues: [payload.files[0].file.name] });
      } else if (fileCount > 0) {
        this.toast({ messageTemplate: '已上传 {0} 个文件', messageValues: [fileCount] });
      } else {
        this.toast({ messageTemplate: '已上传 {0} 个文件夹', messageValues: [dirCount] });
      }
    } catch (error) {
      this.hideUploadStatus();
      if (error?.name === 'AbortError') return;
      if (error?.status === 409 && !overwrite && this.openModal) {
        this.openModal({
          title: t("文件已存在"),
          submitLabel: t("覆盖"),
          body: `<p class="files-conflict-message">${h(errorText(error))}</p>`,
          onSubmit: () => {
            this.closeModal();
            this.uploadQueue.unshift({ machineId, directory, payload, overwrite: true });
            if (!this.uploading) void this.drainUploadQueue();
          },
        });
        return;
      }
      this.toast(error, true);
    } finally {
      if (this.uploadAbort === controller) this.uploadAbort = null;
    }
  }

  create(machineId, directory, isDirectory) {
    this.openModal({
      title: isDirectory ? t("新建文件夹") : t("新建文件"), submitLabel: t("新建"),
      body: `<label class="field"><span data-i18n="名称">${t("名称")}</span><input name="name" required autocomplete="off" autofocus></label>`,
      onSubmit: async form => {
        await api(`/machines/${encodeURIComponent(machineId)}/files/create`, {
          method: 'POST', body: { directory, name: form.get('name'), isDirectory },
        });
        if (this.machineId === machineId && this.path === directory) await this.loadEntries();
        this.closeModal();
      },
    });
  }

  rename(file) {
    const machineId = this.machineId;
    this.openModal({
      title: t("重命名"), submitLabel: t("重命名"),
      body: `<label class="field"><span data-i18n="名称">${t("名称")}</span><input name="name" value="${h(file.name)}" required autocomplete="off" autofocus></label>`,
      afterRender: () => {
        const input = document.querySelector('#modal-body input');
        input.focus();
        input.setSelectionRange(0, !file.isDirectory && file.name.lastIndexOf('.') > 0 ? file.name.lastIndexOf('.') : file.name.length);
      },
      onSubmit: async form => {
        const result = await api(`/machines/${encodeURIComponent(machineId)}/files/rename`, {
          method: 'POST', body: { path: file.path, name: form.get('name') },
        });
        this.rememberPosition();
        const replace = path => path === file.path || path?.startsWith(`${file.path}/`) ? result.path + path.slice(file.path.length) : path;
        for (const [key, position] of [...this.positions]) {
          const [machine, path] = JSON.parse(key);
          if (machine !== machineId || replace(path) === path) continue;
          this.positions.delete(key);
          this.positions.set(positionKey(machineId, replace(path)), position);
        }
        this.persistPositions();
        const history = this.histories.get(machineId);
        if (history) {
          for (const entry of history.entries) {
            entry.path = replace(entry.path);
            entry.file = replace(entry.file);
          }
        }
        if (this.machineId === machineId && this.file && replace(this.file.path) !== this.file.path) {
          this.file = { ...this.file, path: replace(this.file.path), name: form.get('name') };
          $('files-preview-name').dataset.tooltip = this.file.path;
          $('files-preview-download').dataset.downloadPath = this.file.path;
          this.htmlUrl = htmlPattern.test(this.file.name)
            ? (await this.createHtmlPreviewSession(machineId, this.file.path))
            : null;
          this.updateOpenInBrowser();
          if (this.editable || this.htmlUrl) { this.renderText(); this.restorePosition(); }
          else this.updateEditorControls();
        }
        if (this.machineId === machineId) await this.loadEntries();
        this.closeModal();
      },
    });
  }

  route() {
    this.onNavigate({ machineId: this.machineId, path: this.path, file: this.file?.path });
  }

  get dirty() {
    return this.editing && this.draft !== editorText(this.text);
  }

  canLeave() {
    if (this.saving) {
      this.toast("正在保存文件");
      return false;
    }
    return !this.dirty || window.confirm(t("放弃当前文件未保存的修改？"));
  }

  updateEditorControls() {
    $('files-edit').hidden = !this.editable || this.editing;
    $('files-save').hidden = !this.editing;
    $('files-cancel').hidden = !this.editing;
    $('files-save').disabled = this.saving || !this.dirty;
    $('files-save').textContent = this.saving ? t("保存中…") : t("保存");
    $('files-cancel').disabled = Boolean(this.saving);
    $('files-preview-mode').disabled = Boolean(this.saving);
    $('files-preview-name').textContent = `${this.file?.name || ''}${this.dirty ? ' *' : ''}`;
  }

  async save() {
    if (!this.dirty || this.saving) return;
    const content = this.text.includes('\r\n') ? this.draft.replace(/\n/g, '\r\n')
      : this.text.includes('\r') && !this.text.includes('\n') ? this.draft.replace(/\n/g, '\r') : this.draft;
    const editor = $('files-preview-content').querySelector('.files-editor');
    const active = document.activeElement;
    const restoreFocus = Boolean(editor && (!active || active === document.body || active === editor || active === $('files-save')));
    this.saving = true;
    this.updateEditorControls();
    if (editor) editor.readOnly = true;
    try {
      await api(`/machines/${encodeURIComponent(this.machineId)}/files/text`, {
        method: 'PUT', body: { path: this.file.path, content, originalContent: this.text },
      });
      this.text = content;
      this.email = await parseEmail(this.file.name, content);
      $('files-edit-error').hidden = true;
      this.toast("文件已保存");
    } catch (error) {
      setFeedback($('files-edit-error'), error);
      $('files-edit-error').hidden = false;
    } finally {
      this.saving = false;
      if (editor) editor.readOnly = false;
      this.updateEditorControls();
      const after = document.activeElement;
      if (restoreFocus && this.editing && editor?.isConnected && (!after || after === document.body || after === $('files-save'))) {
        editor.focus?.({ preventScroll: true });
      }
    }
  }

  async open({ machines, machineId, path, file }) {
    this.machines = machines;
    machineId = machineId || this.machineId || machines[0]?.id;
    const machine = machines.find(item => item.id === machineId);
    if (!machine) return;
    if (!this.histories.has(machineId)) this.histories.set(machineId, { entries: [], index: -1 });
    const history = this.histories.get(machineId);
    const current = history.entries[history.index];
    const destination = path || file ? { path: path || file.slice(0, file.lastIndexOf('/')) || '/', file: file || null }
      : current || { path: machine.projects?.[0] || '~', file: null };
    if (this.machineId !== machineId) {
      if (!this.canLeave()) {
        this.machineFilter.update(machines, this.machineId);
        this.route();
        return;
      }
      this.rememberPosition();
      this.resetPreview();
      this.machineId = machineId;
      this.path = null;
      this.parent = null;
      this.entries = [];
      $('files-directory').value = destination.path;
    }
    this.machineFilter.update(machines, machineId);
    return this.navigate(destination, { reload: true });
  }

  resolveAddressInput(value) {
    const trimmed = (value || '').trim();
    if (!trimmed) return '';
    if (/^(?:sandbox|file):/i.test(trimmed)) {
      const normalized = localFileReference(trimmed);
      if (normalized) return normalized;
    }
    if (trimmed.startsWith('/') || trimmed === '~' || trimmed.startsWith('~/')) return trimmed;
    if (this.path) {
      const resolved = localFilePath(`${this.path.replace(/\/+$/, '')}/`, trimmed);
      if (resolved) return resolved;
    }
    return trimmed;
  }

  browse(path) {
    return this.navigate({ path, file: null });
  }

  preview(file) {
    return this.navigate({ path: this.path, file: file.path }, { reload: file.path === this.file?.path });
  }

  openPath(path) {
    return this.navigate({ path: path.slice(0, path.lastIndexOf('/')) || '/', file: path }, { reload: path === this.file?.path });
  }

  loadEntries() {
    return this.navigate({ path: this.path, file: this.file?.path || null }, { reload: true });
  }

  rememberMediaPosition({ immediate = false } = {}) {
    if ($('files-workspace').hidden || !this.file || !this.mediaPlayback) return;
    const entry = this.currentEntry;
    if (!entry || entry.path !== this.path || entry.file !== this.file.path) return;
    const mediaTime = this.mediaPlayback.getPosition();
    if (!Number.isFinite(mediaTime)) return;
    entry.mediaTime = mediaTime;
    const key = positionKey(this.machineId, this.file.path);
    this.positions.set(key, { ...this.positions.get(key), mediaTime });
    if (immediate) {
      this.persistPositions();
    } else {
      clearTimeout(this.positionTimer);
      this.positionTimer = setTimeout(() => this.persistPositions(), 150);
    }
  }

  rememberPosition() {
    if ($('files-workspace').hidden) return;
    if (this.positionRestore) {
      this.rememberMediaPosition();
      return;
    }
    const entry = this.currentEntry;
    if (!entry || entry.path !== this.path || entry.file !== (this.file?.path || null)) return;
    if ($('files-browser').getClientRects().length) {
      entry.listScroll = { top: $('files-list').scrollTop, left: $('files-list').scrollLeft };
      this.positions.set(positionKey(this.machineId, this.path), { listScroll: entry.listScroll });
    }
    const content = $('files-preview-content').querySelector('.files-editor') || $('files-preview-content');
    if (this.file) {
      const mediaTime = this.mediaPlayback?.getPosition();
      if (Number.isFinite(mediaTime)) entry.mediaTime = mediaTime;
      const hasPreviewRect = Boolean(content.getClientRects().length);
      if (hasPreviewRect) {
        entry[this.scrollKey] = { top: content.scrollTop, left: content.scrollLeft };
      }
      if (!this.editing && (hasPreviewRect || Number.isFinite(mediaTime))) {
        entry.source = Boolean(this.source);
        if (this.pdfPreview?.position) entry.pdfPosition = this.pdfPreview.position;
        this.positions.set(positionKey(this.machineId, this.file.path), {
          source: entry.source, previewScroll: entry.previewScroll, sourceScroll: entry.sourceScroll,
          pdfPosition: entry.pdfPosition, mediaTime: entry.mediaTime,
        });
      }
    }
    clearTimeout(this.positionTimer);
    this.positionTimer = setTimeout(() => this.persistPositions(), 150);
  }

  persistPositions() {
    clearTimeout(this.positionTimer);
    try { localStorage.setItem(positionStorageKey, JSON.stringify([...this.positions])); }
    catch { /* Keep reading positions in memory when storage is unavailable. */ }
  }

  get scrollKey() {
    return this.editing && this.source ? 'editorScroll' : this.source ? 'sourceScroll' : 'previewScroll';
  }

  get currentEntry() {
    const history = this.histories.get(this.machineId);
    return history?.entries[history.index];
  }

  setTextMode(source, editing = false) {
    const editor = $('files-preview-content').querySelector('.files-editor');
    if (editor && Number.isFinite(editor.selectionStart) && Number.isFinite(editor.selectionEnd)) {
      this.editorSelection = { start: editor.selectionStart, end: editor.selectionEnd };
    }
    this.rememberPosition();
    this.source = source;
    this.editing = editing;
    this.renderText();
    this.restorePosition();
  }

  restorePosition(entry = this.currentEntry, generation = this.navigation) {
    const container = $('files-preview-content');
    const content = container.querySelector('.files-editor') || container;
    const listScroll = { top: 0, left: 0, ...entry.listScroll };
    const previewScroll = { top: 0, left: 0, ...entry[this.scrollKey] };
    const restore = () => {
      if (generation !== this.navigation || this.positionRestore !== restore) return;
      if (entry.listScroll) {
        $('files-list').scrollTo(listScroll);
      } else if (this.file) {
        $('files-list').querySelector('.files-entry.selected')?.scrollIntoView?.({ block: 'nearest' });
      } else {
        $('files-list').scrollTo(listScroll);
      }
      content.scrollTo(previewScroll);
    };
    this.positionRestore = restore;
    restore();
    requestAnimationFrame(restore);
    Promise.allSettled([
      document.fonts.ready, this.previewReady,
      ...[...container.querySelectorAll('img')].map(image => image.decode().then(restore)),
    ]).then(() => requestAnimationFrame(() => {
      restore();
      if (generation !== this.navigation || this.positionRestore !== restore) return;
      this.positionRestore = null;
      this.rememberPosition();
    }));
  }

  travel(direction) {
    const history = this.histories.get(this.machineId);
    const index = history.index + direction;
    const entry = history.entries[index];
    if (entry) return this.navigate(entry, { index, direction });
  }

  updateNavigation() {
    const history = this.histories.get(this.machineId);
    $('files-back').disabled = this.loading || !history || history.index <= 0;
    $('files-forward').disabled = this.loading || !history || history.index >= history.entries.length - 1;
    $('files-parent').disabled = this.loading || !this.parent || this.path === this.parent;
  }

  async navigate(destination, { index, direction = 0, reload = false, refreshPreview = true } = {}) {
    clearTimeout(this.searchTimer);
    const generation = ++this.navigation;
    this.abort?.abort();
    const abort = this.abort = new AbortController();
    const machineId = this.machineId;
    const history = this.histories.get(machineId);
    let location = { ...destination };
    this.loading = true;
    this.updateNavigation();
    const draft = $('files-directory').value;
    let preview;
    $('files-refresh').classList.add('refreshing');
    $('files-workspace').setAttribute('aria-busy', 'true');
    try {
      let directory;
      let file;
      let forceListReload = reload;
      while (true) {
        try {
          directory = forceListReload || location.path !== this.path || !this.paths.has(machineId)
            ? await api(`/machines/${encodeURIComponent(machineId)}/files${query({
              path: location.path, searchTerm: $('files-search').value.trim(), mode: $('files-search-mode').value,
            })}`)
            : { path: this.path, parent: this.parent, entries: this.entries };
          if (generation !== this.navigation) return false;
          if (location.file === directory.path || location.file === `${directory.path}/`) location.file = null;
          file = location.file && (directory.entries.find(item => item.path === location.file)
            || { name: location.file.split('/').pop(), path: location.file });
          if (file?.isDirectory) {
            location = { path: file.path, file: null };
            continue;
          }
          location.path = directory.path;
          break;
        } catch (error) {
          if (generation !== this.navigation) return false;
          if (!direction && !location.file && error.detail?.data?.isFile) {
            const targetFile = error.detail.data.path;
            if (!this.entries.some(item => item.path === targetFile)) forceListReload = true;
            location = { path: error.detail.data.parent, file: targetFile };
            continue;
          }
          if (!direction || error.detail?.code !== 'directory_not_found') throw error;
          history.entries.splice(index, 1);
          if (index < history.index) history.index -= 1;
          if (direction < 0) index -= 1;
          if (!history.entries[index]) throw error;
          location = { ...history.entries[index] };
        }
      }
      const replacePreview = this.path !== location.path || (this.file?.path || null) !== location.file || Boolean(direction) || (reload && refreshPreview && !this.editing);
      if (file && replacePreview) {
        try { preview = await this.readPreview(machineId, file, abort.signal); }
        catch (error) { preview = { kind: 'error', message: error }; }
      }
      if (generation !== this.navigation) return false;
      if (replacePreview && !this.canLeave()) {
        $('files-directory').value = this.path;
        this.route();
        return false;
      }
      this.rememberPosition();
      const current = history.entries[history.index];
      if (direction) {
        history.index = index;
      } else if (current?.path !== location.path || current?.file !== location.file) {
        history.entries.splice(history.index + 1);
        history.entries.push({
          ...this.positions.get(positionKey(machineId, location.file)),
          path: location.path, file: location.file,
          listScroll: current?.path === location.path ? current.listScroll
            : this.positions.get(positionKey(machineId, location.path))?.listScroll,
        });
        history.index = history.entries.length - 1;
      }
      const entry = history.entries[history.index];
      this.path = location.path;
      this.parent = directory.parent;
      this.paths.set(this.machineId, this.path);
      this.entries = directory.entries;
      if (replacePreview) {
        this.resetPreview();
        if (file) this.renderPreview(file, preview, Boolean(entry.source));
      }
      if ($('files-directory').value === draft) $('files-directory').value = this.path;
      $('files-error').hidden = true;
      this.renderEntries();
      if (replacePreview && file && !this.editing) {
        const content = $('files-preview-content');
        const active = document.activeElement;
        if ((!active || active === document.body)
          && (content.classList.contains('files-text') || content.classList.contains('files-markdown'))) {
          content.focus?.({ preventScroll: true });
        }
      }
      this.route();
      this.restorePosition(entry, generation);
      return true;
    } catch (error) {
      if (generation !== this.navigation) return false;
      setFeedback($('files-error'), error);
      $('files-error').hidden = false;
      return false;
    } finally {
      if (preview?.objectUrl && preview.objectUrl !== this.objectUrl) URL.revokeObjectURL(preview.objectUrl);
      if (generation === this.navigation) {
        this.loading = false;
        $('files-refresh').classList.remove('refreshing');
        $('files-workspace').removeAttribute('aria-busy');
        this.updateNavigation();
      }
    }
  }

  renderEntries() {
    const entries = this.entries.map((file, index) => ({ file, index }));
    $('files-list').innerHTML = entries.length ? entries.map(({ file, index }) => `<div data-file-entry="${index}"${file.isDirectory ? '' : ' draggable="true"'} class="files-entry ${this.file?.path === file.path ? 'selected' : ''}${this.dropTarget?.kind === 'folder' && this.dropTarget.directory === file.path ? ' drop-target' : ''}"><button type="button" class="files-entry-open" data-file-index="${index}" data-tooltip="${h(file.path)}">${icon(file.isDirectory ? 'folder' : fileIcon(file.name))}<span>${h(file.name)}</span>${file.isDirectory ? icon('chevron-right') : ''}</button>${file.isDirectory ? '' : `<button type="button" class="icon-button small files-entry-download" data-download-machine="${h(this.machineId)}" data-download-path="${h(file.path)}" aria-label="${t("下载 {0}", h(file.name))}" data-tooltip="${t("下载")}" data-i18n-data-tooltip="下载">${icon('download')}</button>`}</div>`).join('') : `<div class="list-empty" data-i18n="暂无文件">${t("暂无文件")}</div>`;
  }

  pauseMedia() {
    for (const media of $('files-preview-content').querySelectorAll('audio, video')) {
      media.pause();
    }
  }

  hide() {
    this.rememberPosition();
    this.pauseMedia();
    this.clearDropTarget();
  }

  resetPreview() {
    this.file = null;
    this.mediaPlayback?.destroy();
    this.mediaPlayback = null;
    for (const media of $('files-preview-content').querySelectorAll('audio, video')) {
      media.pause();
      media.removeAttribute('src');
      media.load();
    }
    this.pdfPreview?.destroy();
    this.pdfPreview = null;
    this.imageViewer?.destroy();
    this.imageViewer = null;
    this.positionRestore = null;
    this.previewReady = null;
    if (this.objectUrl) URL.revokeObjectURL(this.objectUrl);
    this.objectUrl = null;
    this.email = null;
    this.htmlUrl = null;
    this.text = '';
    this.draft = '';
    this.editing = false;
    this.editable = false;
    this.editReturnSource = false;
    this.editorSelection = null;
    $('files-workspace').classList.remove('previewing');
    $('files-preview-toolbar').hidden = true;
    $('files-preview-name').draggable = false;
    $('files-preview-download').draggable = false;
    $('files-edit-error').hidden = true;
    this.updateOpenInBrowser();
    this.updateEditorControls();
    $('files-preview-content').className = 'files-preview-content';
    $('files-preview-content').innerHTML = `<div class="files-empty">${icon('file-code')}<span data-i18n="选择文件">${t("选择文件")}</span></div>`;
  }

  updateOpenInBrowser() {
    const link = $('files-preview-open');
    if (!link) return;
    if (this.htmlUrl) {
      link.href = this.htmlUrl;
      link.hidden = false;
    } else {
      link.removeAttribute('href');
      link.hidden = true;
    }
  }

  async createHtmlPreviewSession(machineId, path) {
    try {
      const result = await api(`/machines/${encodeURIComponent(machineId)}/files/preview-session`, {
        method: 'POST', body: { path },
      });
      return result?.url || null;
    } catch {
      return null;
    }
  }

  async readPreview(machineId, file, signal) {
    const isImage = imagePattern.test(file.name);
    const isAudio = audioPattern.test(file.name);
    const isVideo = videoPattern.test(file.name);
    const isHtml = htmlPattern.test(file.name);
    const isPdf = /\.pdf$/i.test(file.name);
    if (isAudio || isVideo) {
      const kind = isAudio ? 'audio' : 'video';
      const src = fileUrl(machineId, file.path, true);
      const isSsh = this.machines?.find(item => item.id === machineId)?.transport === 'ssh';
      if (isSsh) {
        if (file.size > maxBufferedMediaSize) return { kind: 'download' };
        const response = await fetch(src, { signal, cache: 'no-store' });
        if (!response.ok) throw await responseError(response);
        if (Number(response.headers.get('Content-Length')) > maxBufferedMediaSize) {
          await response.body?.cancel?.().catch(() => {});
          return { kind: 'download' };
        }
        const blob = await response.blob();
        if (!blob.size) return { kind: 'download' };
        const objectUrl = URL.createObjectURL(blob);
        return { kind, src: objectUrl, objectUrl };
      }
      const response = await fetch(src, { headers: { Range: 'bytes=0-0' }, signal, cache: 'no-store' });
      if (response.status === 416) return { kind: 'download' };
      if (!response.ok) throw await responseError(response);
      await response.body?.cancel?.().catch(() => {});
      return { kind, src };
    }
    if (!isImage && !isPdf && file.size > maxTextPreviewSize) {
      if (isHtml) {
        const htmlUrl = await this.createHtmlPreviewSession(machineId, file.path);
        if (htmlUrl) return { kind: 'text', text: null, email: null, htmlUrl };
      }
      return { kind: 'download', message: t("文件超过 2 MiB") };
    }
    const response = await fetch(fileUrl(machineId, file.path, isImage), { signal, cache: 'no-store' });
    if (!response.ok) throw await responseError(response);
    if (!isImage && !isPdf && Number(response.headers.get('Content-Length')) > maxTextPreviewSize) {
      await response.body?.cancel?.().catch(() => {});
      if (isHtml) {
        const htmlUrl = await this.createHtmlPreviewSession(machineId, file.path);
        if (htmlUrl) return { kind: 'text', text: null, email: null, htmlUrl };
      }
      return { kind: 'download', message: t("文件超过 2 MiB") };
    }
    if (isImage) {
      const objectUrl = URL.createObjectURL(await response.blob());
      try {
        const image = new Image();
        image.alt = file.name;
        image.src = objectUrl;
        await image.decode();
        return { kind: 'image', image, objectUrl };
      } catch {
        URL.revokeObjectURL(objectUrl);
        return { kind: 'download' };
      }
    }
    if (isPdf) return { kind: 'pdf', blob: await response.blob() };
    const bytes = await response.arrayBuffer();
    const email = await parseEmail(file.name, bytes);
    const htmlUrl = isHtml ? await this.createHtmlPreviewSession(machineId, file.path) : null;
    let text;
    try { text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes); }
    catch { text = null; }
    if (text?.includes('\0')) text = null;
    return text === null && !email && !htmlUrl ? { kind: 'download' } : { kind: 'text', text, email, htmlUrl };
  }

  renderPreview(file, preview, source) {
    this.file = file;
    this.source = source;
    $('files-workspace').classList.add('previewing');
    $('files-preview-toolbar').hidden = false;
    $('files-preview-name').textContent = file.name;
    $('files-preview-name').dataset.tooltip = file.path;
    $('files-preview-name').draggable = true;
    $('files-preview-download').draggable = true;
    Object.assign($('files-preview-download').dataset, { downloadMachine: this.machineId, downloadPath: file.path });
    $('files-preview-mode').hidden = true;
    const content = $('files-preview-content');
    content.className = 'files-preview-content';
    if (preview.kind === 'image') {
      this.objectUrl = preview.objectUrl;
      content.className = 'files-preview-content files-image-preview';
      const viewer = createImageViewerElement(preview.image, { className: 'files-image' });
      content.replaceChildren(viewer);
      this.imageViewer = mountImageViewer(viewer, { scope: content, captureKeyboard: false, allowUnzoomedDrag: true });
    } else if (preview.kind === 'audio' || preview.kind === 'video') {
      this.objectUrl = preview.objectUrl || null;
      this.renderMedia(file, preview.kind, preview.src);
    } else if (preview.kind === 'pdf') {
      this.pdfPreview = new PDFPreview({
        blob: preview.blob, name: file.name, position: this.currentEntry.pdfPosition,
        onChange: () => this.rememberPosition(),
        onDownload: () => $('files-preview-download').click(),
      });
      this.previewReady = this.pdfPreview.ready;
      content.replaceChildren(this.pdfPreview.frame);
    } else if (preview.kind === 'text') {
      this.text = preview.text ?? '';
      this.editable = preview.text !== null;
      this.email = preview.email;
      this.htmlUrl = preview.htmlUrl || null;
      this.updateOpenInBrowser();
      if (!this.editable) this.source = false;
      this.renderText();
    } else if (preview.kind === 'download') {
      this.renderDownload(preview.message ? errorText(preview.message) : this.file.name);
    } else {
      content.innerHTML = `<div class="files-preview-error" role="alert">${h(errorText(preview.message))}</div>`;
    }
  }

  renderMedia(file, kind, src) {
    const content = $('files-preview-content');
    const entry = this.currentEntry;
    const savedTime = entry?.file === file.path && Number.isFinite(entry.mediaTime)
      ? entry.mediaTime
      : this.positions.get(positionKey(this.machineId, file.path))?.mediaTime;
    const media = document.createElement(kind);
    media.preload = 'metadata';
    media.src = src;
    media.addEventListener('error', () => {
      if (this.file !== file || !media.isConnected) return;
      this.mediaPlayback?.destroy();
      this.mediaPlayback = null;
      this.imageViewer?.destroy();
      this.imageViewer = null;
      this.renderDownload(file.name);
    }, { once: true });
    if (kind === 'audio') {
      media.controls = true;
      const wrapper = document.createElement('div');
      wrapper.className = 'files-media files-audio';
      const card = document.createElement('div');
      card.className = 'files-audio-card';
      card.innerHTML = `${icon('music')}<span class="files-audio-name">${h(file.name)}</span>`;
      card.append(media);
      wrapper.append(card);
      content.replaceChildren(wrapper);
      this.mediaPlayback = mountMediaPlayback(media, {
        initialTime: savedTime,
        onProgress: (_, { immediate }) => this.rememberMediaPosition({ immediate }),
      });
    } else {
      media.playsInline = true;
      content.className = 'files-preview-content files-image-preview files-video-preview';
      const viewer = createVideoViewerElement(media, { initialTime: savedTime });
      content.replaceChildren(viewer);
      this.mediaPlayback = mountMediaPlayback(media, {
        initialTime: savedTime,
        onProgress: (_, { immediate }) => this.rememberMediaPosition({ immediate }),
      });
      this.imageViewer = mountVideoViewer(viewer, { scope: content, playback: this.mediaPlayback });
    }
  }

  renderDownload(message = this.file.name) {
    const content = $('files-preview-content');
    content.className = 'files-preview-content';
    content.innerHTML = `<div class="files-empty">${icon(fileIcon(this.file.name))}<span>${h(message)}</span><button type="button" class="button subtle" draggable="true" data-download-machine="${h(this.machineId)}" data-download-path="${h(this.file.path)}">${t("{0}下载文件", icon('download'))}</button></div>`;
  }

  renderText() {
    this.previewReady = null;
    const content = $('files-preview-content');
    const isMarkdown = markdownPattern.test(this.file.name);
    const isHtml = Boolean(this.htmlUrl) && htmlPattern.test(this.file.name);
    const rendered = (isMarkdown || isHtml) && !this.source;
    const text = this.editing ? this.draft : this.text;
    $('files-preview-mode').hidden = !this.editable || (!isMarkdown && !isHtml && (!this.email || this.editing));
    $('files-preview-mode').textContent = this.source ? t("预览") : this.editing ? t("编辑") : t("源码");
    $('files-preview-mode').setAttribute('aria-pressed', String(this.source));
    this.updateOpenInBrowser();
    this.updateEditorControls();
    if (this.email && !this.source) return renderEmail(content, this.email);
    if (isHtml && !this.source) {
      content.className = 'files-preview-content files-html-preview';
      const frame = document.createElement('iframe');
      frame.className = 'files-html';
      frame.title = this.file.name;
      frame.setAttribute('sandbox', htmlSandbox);
      frame.referrerPolicy = 'no-referrer';
      if (this.dirty) {
        const origin = globalThis.location?.origin || 'http://localhost';
        frame.srcdoc = htmlWithBase(text, new URL(this.htmlUrl, origin).href);
      } else {
        frame.src = `${this.htmlUrl}${query({ v: newImageVersion() })}`;
      }
      content.replaceChildren(frame);
      return;
    }
    if (this.editing && !rendered) {
      content.className = 'files-preview-content files-editing';
      content.innerHTML = `<textarea class="files-editor" aria-label="${t("文件内容")}" spellcheck="false" autocapitalize="off" autocomplete="off" wrap="off" data-i18n-aria-label="文件内容"></textarea>`;
      const editor = content.querySelector('textarea');
      editor.value = text;
      const start = Math.min(this.editorSelection?.start ?? 0, text.length);
      const end = Math.min(this.editorSelection?.end ?? start, text.length);
      editor.setSelectionRange?.(start, end);
      editor.focus({ preventScroll: true });
      return;
    }
    content.className = `files-preview-content ${rendered ? 'markdown files-markdown' : 'files-text'}`;
    content.innerHTML = rendered ? markdown(text) : `<pre>${h(text)}</pre>`;
    if (!rendered) return;
    this.previewReady = mountMermaid(content);
    for (const image of content.querySelectorAll('img[src]')) {
      const source = image.getAttribute('src');
      const path = localFilePath(this.file.path, source);
      if (path) image.src = fileUrl(this.machineId, path, true);
      wrapPreviewImage(image);
    }
    for (const link of content.querySelectorAll('a[href]')) {
      const href = link.getAttribute('href');
      const path = localFilePath(this.file.path, href);
      if (path) {
        link.dataset.filePath = path;
        link.href = filePreviewUrl(this.machineId, path);
      } else { link.target = '_blank'; link.rel = 'noopener noreferrer'; }
    }
  }
}
