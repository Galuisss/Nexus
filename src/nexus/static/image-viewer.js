import { t } from './i18n.js';
import { icon } from './icons.js';

export const MIN_SCALE = 1;
export const MAX_SCALE = 8;
const STEP_FACTOR = 1.25;
const DOUBLE_TAP_SCALE = 2.5;

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

function normalizeWheelDelta(event) {
  const factor = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 300 : 1;
  return (event.deltaY || 0) * factor;
}

const nonTextInputTypes = new Set([
  'button', 'checkbox', 'color', 'file', 'hidden', 'image', 'radio', 'range', 'reset', 'submit',
]);

function isEditableElement(node) {
  if (!node || typeof node.closest !== 'function') return false;
  const editable = node.closest('input, textarea, select, [contenteditable]');
  if (!editable) return false;
  if (editable.tagName === 'INPUT') {
    return !nonTextInputTypes.has((editable.type || 'text').toLowerCase());
  }
  return true;
}

export function createZoomControlsElement(doc = document, { labelKey = '图片缩放' } = {}) {
  const controls = doc.createElement('div');
  controls.className = 'image-viewer-controls';
  controls.setAttribute('role', 'group');
  controls.setAttribute('aria-label', t(labelKey));
  controls.dataset.i18nAriaLabel = labelKey;
  controls.innerHTML = [
    `<button type="button" class="icon-button small" data-zoom-out aria-label="${t('缩小')}" data-tooltip="${t('缩小')}" data-i18n-aria-label="缩小" data-i18n-data-tooltip="缩小" disabled>${icon('minus')}</button>`,
    `<button type="button" class="image-viewer-scale" data-zoom-reset aria-label="${t('重置缩放')}" data-tooltip="${t('重置缩放')}" data-i18n-aria-label="重置缩放" data-i18n-data-tooltip="重置缩放" disabled>100%</button>`,
    `<button type="button" class="icon-button small" data-zoom-in aria-label="${t('放大')}" data-tooltip="${t('放大')}" data-i18n-aria-label="放大" data-i18n-data-tooltip="放大">${icon('plus')}</button>`,
  ].join('');
  return controls;
}

export function createImageViewerElement(image, { className = '' } = {}) {
  const doc = image?.ownerDocument || document;
  const root = doc.createElement('div');
  root.className = className ? `image-viewer ${className}` : 'image-viewer';
  root.dataset.zoomed = 'false';

  const stage = doc.createElement('div');
  stage.className = 'image-viewer-stage';
  stage.append(image);

  const controls = createZoomControlsElement(doc, { labelKey: '图片缩放' });

  root.append(stage, controls);
  return root;
}

export function mountImageViewer(root, { scope = root, captureKeyboard = false, allowUnzoomedDrag = false, onTap = null } = {}) {
  const stage = root.querySelector('.image-viewer-stage');
  const media = stage?.querySelector('img, video');
  const zoomOutBtn = root.querySelector('[data-zoom-out]');
  const zoomResetBtn = root.querySelector('[data-zoom-reset]');
  const zoomInBtn = root.querySelector('[data-zoom-in]');
  if (!stage || !media) return { destroy() {}, reset() {}, zoomBy() {}, getState: () => ({ scale: 1, tx: 0, ty: 0 }) };

  let scale = MIN_SCALE;
  let tx = 0;
  let ty = 0;
  const pointers = new Map();
  let prevPinch = null;
  let panLast = null;
  let pointerStart = null;
  let gesturePinched = false;
  let lastTap = null;
  let lastTouchToggleAt = -Infinity;
  let tapTimer = null;
  let safariGestureStartScale = MIN_SCALE;

  const clearTapTimer = () => {
    clearTimeout(tapTimer);
    tapTimer = null;
  };

  const clampOffset = (nextScale, nextTx, nextTy) => {
    if (nextScale <= MIN_SCALE + 0.001) return { tx: 0, ty: 0 };
    const stageWidth = stage.clientWidth || 0;
    const stageHeight = stage.clientHeight || 0;
    const baseWidth = media.offsetWidth || stageWidth;
    const baseHeight = media.offsetHeight || stageHeight;
    const maxTx = Math.max(0, (baseWidth * nextScale - stageWidth) / 2);
    const maxTy = Math.max(0, (baseHeight * nextScale - stageHeight) / 2);
    return {
      tx: clamp(nextTx, -maxTx, maxTx),
      ty: clamp(nextTy, -maxTy, maxTy),
    };
  };

  const render = () => {
    const zoomed = scale > MIN_SCALE + 0.001;
    media.style.transform = zoomed ? `translate3d(${tx}px, ${ty}px, 0) scale(${scale})` : '';
    media.draggable = allowUnzoomedDrag && !zoomed;
    root.dataset.zoomed = zoomed ? 'true' : 'false';
    const pct = `${Math.round(scale * 100)}%`;
    if (zoomResetBtn) {
      zoomResetBtn.textContent = pct;
      zoomResetBtn.disabled = !zoomed;
    }
    if (zoomOutBtn) zoomOutBtn.disabled = !zoomed;
    if (zoomInBtn) zoomInBtn.disabled = scale >= MAX_SCALE - 0.001;
  };

  const setTransform = (nextScale, nextTx, nextTy) => {
    const clampedScale = clamp(nextScale, MIN_SCALE, MAX_SCALE);
    const snappedScale = Math.abs(clampedScale - MIN_SCALE) < 0.01 ? MIN_SCALE : clampedScale;
    const offset = clampOffset(snappedScale, nextTx, nextTy);
    scale = snappedScale;
    tx = offset.tx;
    ty = offset.ty;
    render();
  };

  const stageCenter = () => {
    const rect = stage.getBoundingClientRect?.() || { left: 0, top: 0, width: stage.clientWidth || 0, height: stage.clientHeight || 0 };
    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  };

  const zoomTo = (nextScale, clientX, clientY, prevClientX = clientX, prevClientY = clientY) => {
    const clampedScale = clamp(nextScale, MIN_SCALE, MAX_SCALE);
    const snappedScale = Math.abs(clampedScale - MIN_SCALE) < 0.01 ? MIN_SCALE : clampedScale;
    if (snappedScale <= MIN_SCALE + 0.001) {
      setTransform(MIN_SCALE, 0, 0);
      return;
    }
    const center = stageCenter();
    const px0 = prevClientX == null ? 0 : prevClientX - center.x;
    const py0 = prevClientY == null ? 0 : prevClientY - center.y;
    const px1 = clientX == null ? px0 : clientX - center.x;
    const py1 = clientY == null ? py0 : clientY - center.y;
    const ratio = snappedScale / scale;
    const nextTx = px1 - (px0 - tx) * ratio;
    const nextTy = py1 - (py0 - ty) * ratio;
    setTransform(snappedScale, nextTx, nextTy);
  };

  const zoomBy = (factor, clientX = null, clientY = null) => zoomTo(scale * factor, clientX, clientY);
  const reset = () => setTransform(MIN_SCALE, 0, 0);

  const toggleZoomAt = (clientX, clientY) => {
    if (scale > MIN_SCALE + 0.05) reset();
    else zoomTo(DOUBLE_TAP_SCALE, clientX, clientY);
  };

  const pinchMetrics = () => {
    const [a, b] = [...pointers.values()];
    if (!a || !b) return null;
    return {
      dist: Math.hypot(b.x - a.x, b.y - a.y),
      mid: { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 },
    };
  };

  const onWheel = event => {
    const insideStage = stage.contains(event.target);
    const pinchOrModZoom = Boolean(event.ctrlKey || event.metaKey);
    if (!insideStage && !pinchOrModZoom) return;
    event.preventDefault();
    const delta = normalizeWheelDelta(event);
    if (!delta) return;
    const sensitivity = pinchOrModZoom ? 0.01 : 0.0025;
    zoomTo(scale * Math.exp(-delta * sensitivity), event.clientX, event.clientY);
  };

  const onTouchMove = event => {
    if ((event.touches?.length || 0) >= 2 || stage.contains(event.target)) {
      event.preventDefault();
    }
  };

  const onGestureStart = event => {
    event.preventDefault();
    safariGestureStartScale = scale;
  };

  const onGestureChange = event => {
    event.preventDefault();
    if (pointers.size >= 2) return;
    if (typeof event.scale === 'number' && Number.isFinite(event.scale) && event.scale > 0) {
      zoomTo(safariGestureStartScale * event.scale, event.clientX, event.clientY);
    }
  };

  const onGestureEnd = event => {
    event.preventDefault();
  };

  const onPointerDown = event => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    if (event.pointerType === 'mouse' && allowUnzoomedDrag && scale <= MIN_SCALE + 0.001) return;
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    try { stage.setPointerCapture?.(event.pointerId); } catch { /* Ignore synthetic pointer capture errors. */ }
    if (pointers.size === 1) {
      pointerStart = { x: event.clientX, y: event.clientY, time: event.timeStamp || Date.now(), type: event.pointerType };
      gesturePinched = false;
      if (scale > MIN_SCALE + 0.001) {
        panLast = { x: event.clientX, y: event.clientY };
        stage.classList.add('panning');
      }
    } else if (pointers.size === 2) {
      gesturePinched = true;
      lastTap = null;
      clearTapTimer();
      panLast = null;
      stage.classList.remove('panning');
      prevPinch = pinchMetrics();
    }
  };

  const onPointerMove = event => {
    if (!pointers.has(event.pointerId)) return;
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pointers.size >= 2) {
      const nextPinch = pinchMetrics();
      if (prevPinch && prevPinch.dist > 0 && nextPinch && nextPinch.dist > 0) {
        zoomTo(
          scale * (nextPinch.dist / prevPinch.dist),
          nextPinch.mid.x,
          nextPinch.mid.y,
          prevPinch.mid.x,
          prevPinch.mid.y,
        );
      }
      prevPinch = nextPinch;
      return;
    }
    if (panLast && scale > MIN_SCALE + 0.001) {
      const dx = event.clientX - panLast.x;
      const dy = event.clientY - panLast.y;
      panLast = { x: event.clientX, y: event.clientY };
      setTransform(scale, tx + dx, ty + dy);
    }
  };

  const onPointerUp = event => {
    if (!pointers.has(event.pointerId)) return;
    const wasSingle = pointers.size === 1;
    pointers.delete(event.pointerId);
    try { stage.releasePointerCapture?.(event.pointerId); } catch { /* Ignore. */ }
    if (pointers.size >= 2) {
      prevPinch = pinchMetrics();
      return;
    }
    prevPinch = null;
    if (pointers.size === 1) {
      const [remaining] = [...pointers.values()];
      panLast = scale > MIN_SCALE + 0.001 ? { x: remaining.x, y: remaining.y } : null;
      stage.classList.toggle('panning', Boolean(panLast));
      return;
    }
    panLast = null;
    stage.classList.remove('panning');
    if (
      wasSingle
      && !gesturePinched
      && event.type === 'pointerup'
      && pointerStart
      && Math.hypot(event.clientX - pointerStart.x, event.clientY - pointerStart.y) < 12
    ) {
      if (event.pointerType === 'touch') {
        const now = event.timeStamp || Date.now();
        if (lastTap && now - lastTap.time < 320 && Math.hypot(event.clientX - lastTap.x, event.clientY - lastTap.y) < 36) {
          lastTap = null;
          clearTapTimer();
          lastTouchToggleAt = now;
          toggleZoomAt(event.clientX, event.clientY);
        } else {
          lastTap = { time: now, x: event.clientX, y: event.clientY };
          if (onTap) {
            clearTapTimer();
            tapTimer = setTimeout(() => {
              tapTimer = null;
              onTap();
            }, 320);
          }
        }
      } else if (onTap) {
        clearTapTimer();
        if ((event.detail || 0) < 2) {
          tapTimer = setTimeout(() => {
            tapTimer = null;
            onTap();
          }, 240);
        }
      }
    }
    pointerStart = null;
  };

  const onDoubleClick = event => {
    clearTapTimer();
    if ((event.timeStamp || Date.now()) - lastTouchToggleAt < 400) return;
    event.preventDefault();
    toggleZoomAt(event.clientX, event.clientY);
  };

  const onKeyDown = event => {
    if (event.defaultPrevented || event.altKey) return;
    if (isEditableElement(event.target)) return;
    const withModifier = Boolean(event.ctrlKey || event.metaKey);
    if (!captureKeyboard) {
      if (!withModifier) return;
      if (!root.isConnected || root.closest?.('[hidden]')) return;
      if (document.getElementById?.('modal')?.open) return;
    }
    if (event.key === '+' || event.key === '=' || event.code === 'NumpadAdd') {
      event.preventDefault();
      zoomBy(STEP_FACTOR);
    } else if (event.key === '-' || event.key === '_' || event.code === 'NumpadSubtract') {
      event.preventDefault();
      zoomBy(1 / STEP_FACTOR);
    } else if (event.key === '0' || event.code === 'Numpad0') {
      event.preventDefault();
      reset();
    }
  };

  const onZoomOut = () => zoomBy(1 / STEP_FACTOR);
  const onZoomIn = () => zoomBy(STEP_FACTOR);
  const onZoomReset = () => reset();
  const onMediaResize = () => setTransform(scale, tx, ty);

  const scopeTarget = scope || root;
  scopeTarget.addEventListener('wheel', onWheel, { passive: false });
  scopeTarget.addEventListener('touchmove', onTouchMove, { passive: false });
  scopeTarget.addEventListener('gesturestart', onGestureStart, { passive: false });
  scopeTarget.addEventListener('gesturechange', onGestureChange, { passive: false });
  scopeTarget.addEventListener('gestureend', onGestureEnd, { passive: false });
  stage.addEventListener('pointerdown', onPointerDown);
  stage.addEventListener('pointermove', onPointerMove);
  stage.addEventListener('pointerup', onPointerUp);
  stage.addEventListener('pointercancel', onPointerUp);
  stage.addEventListener('dblclick', onDoubleClick);
  media.addEventListener('load', onMediaResize);
  media.addEventListener('loadedmetadata', onMediaResize);
  media.addEventListener('resize', onMediaResize);
  zoomOutBtn?.addEventListener('click', onZoomOut);
  zoomInBtn?.addEventListener('click', onZoomIn);
  zoomResetBtn?.addEventListener('click', onZoomReset);
  window.addEventListener('keydown', onKeyDown, { capture: true });

  let observer = null;
  if (typeof ResizeObserver === 'function') {
    observer = new ResizeObserver(() => setTransform(scale, tx, ty));
    observer.observe(stage);
    observer.observe(media);
  }

  render();

  return {
    zoomBy,
    zoomTo,
    reset,
    getState: () => ({ scale, tx, ty }),
    destroy() {
      clearTapTimer();
      scopeTarget.removeEventListener('wheel', onWheel, { passive: false });
      scopeTarget.removeEventListener('touchmove', onTouchMove, { passive: false });
      scopeTarget.removeEventListener('gesturestart', onGestureStart, { passive: false });
      scopeTarget.removeEventListener('gesturechange', onGestureChange, { passive: false });
      scopeTarget.removeEventListener('gestureend', onGestureEnd, { passive: false });
      stage.removeEventListener('pointerdown', onPointerDown);
      stage.removeEventListener('pointermove', onPointerMove);
      stage.removeEventListener('pointerup', onPointerUp);
      stage.removeEventListener('pointercancel', onPointerUp);
      stage.removeEventListener('dblclick', onDoubleClick);
      media.removeEventListener('load', onMediaResize);
      media.removeEventListener('loadedmetadata', onMediaResize);
      media.removeEventListener('resize', onMediaResize);
      zoomOutBtn?.removeEventListener('click', onZoomOut);
      zoomInBtn?.removeEventListener('click', onZoomIn);
      zoomResetBtn?.removeEventListener('click', onZoomReset);
      window.removeEventListener('keydown', onKeyDown, { capture: true });
      observer?.disconnect();
    },
  };
}
