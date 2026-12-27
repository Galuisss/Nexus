import { t } from './i18n.js';
import { icon } from './icons.js';
import { createZoomControlsElement, mountImageViewer } from './image-viewer.js';

const SEEK_STEPS = 1000;
const TIMEUPDATE_SAVE_INTERVAL_MS = 1000;
const KEYBOARD_SEEK_SECONDS = 5;

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

export function formatMediaTime(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return '0:00';
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const paddedSecs = String(secs).padStart(2, '0');
  if (hours > 0) return `${hours}:${String(minutes).padStart(2, '0')}:${paddedSecs}`;
  return `${minutes}:${paddedSecs}`;
}

function setButtonState(button, { iconName, labelKey }) {
  if (!button) return;
  const label = t(labelKey);
  button.innerHTML = icon(iconName);
  button.setAttribute('aria-label', label);
  button.dataset.tooltip = label;
  button.dataset.i18nAriaLabel = labelKey;
  button.dataset.i18nDataTooltip = labelKey;
}

export function mountMediaPlayback(media, { initialTime = null, onProgress = null } = {}) {
  let pendingTime = Number.isFinite(initialTime) && initialTime > 0 ? initialTime : null;
  let savedTime = pendingTime ?? 0;
  let lastReportAt = -Infinity;
  let destroyed = false;
  let restoring = false;

  const validDuration = () => (Number.isFinite(media.duration) && media.duration > 0 ? media.duration : null);

  const readLiveTime = () => {
    if (media.ended) return 0;
    const current = media.currentTime;
    if (Number.isFinite(current) && current >= 0) return current;
    return savedTime;
  };

  const report = (time, { immediate = false } = {}) => {
    if (destroyed) return;
    const normalized = Number.isFinite(time) && time >= 0 ? time : 0;
    savedTime = normalized;
    if (!onProgress) return;
    const now = Date.now();
    if (!immediate && now - lastReportAt < TIMEUPDATE_SAVE_INTERVAL_MS) return;
    lastReportAt = now;
    onProgress(normalized, { immediate });
  };

  const applyRestore = () => {
    if (destroyed || pendingTime === null || !media.isConnected) return;
    if ((media.readyState ?? 0) < 1) return;
    const duration = validDuration();
    if (duration !== null && pendingTime >= duration) {
      pendingTime = null;
      report(0, { immediate: true });
      return;
    }
    const target = pendingTime;
    restoring = true;
    try {
      media.currentTime = target;
    } catch {
      // Retry on loadeddata / canplay when media becomes seekable.
    } finally {
      restoring = false;
    }
    const current = media.currentTime ?? 0;
    if (Math.abs(current - target) < 0.5 || Boolean(media.seeking)) {
      pendingTime = null;
      savedTime = target;
    }
  };

  const onSeeking = () => {
    if (destroyed || restoring || pendingTime === null) return;
    const current = media.currentTime ?? 0;
    if (Math.abs(current - pendingTime) >= 0.5) {
      pendingTime = null;
    }
  };

  const onTimeUpdate = () => {
    if (destroyed || pendingTime !== null) return;
    report(readLiveTime(), { immediate: false });
  };

  const onPause = () => {
    if (destroyed || pendingTime !== null) return;
    report(readLiveTime(), { immediate: true });
  };

  const onSeeked = () => {
    if (destroyed) return;
    if (pendingTime !== null) {
      const current = media.currentTime ?? 0;
      if (Math.abs(current - pendingTime) < 0.5) {
        pendingTime = null;
        savedTime = readLiveTime();
      } else if (current > 0) {
        pendingTime = null;
        report(readLiveTime(), { immediate: true });
      }
      return;
    }
    report(readLiveTime(), { immediate: true });
  };

  const onEnded = () => {
    if (destroyed) return;
    pendingTime = null;
    report(0, { immediate: true });
  };

  for (const type of ['loadedmetadata', 'loadeddata', 'canplay', 'durationchange']) {
    media.addEventListener(type, applyRestore);
  }
  media.addEventListener('seeking', onSeeking);
  media.addEventListener('timeupdate', onTimeUpdate);
  media.addEventListener('pause', onPause);
  media.addEventListener('seeked', onSeeked);
  media.addEventListener('ended', onEnded);

  applyRestore();

  return {
    getPosition() {
      if (pendingTime !== null) return pendingTime;
      if ((media.readyState ?? 0) >= 1) return readLiveTime();
      return savedTime;
    },
    setPosition(time) {
      if (destroyed) return;
      pendingTime = null;
      const duration = validDuration();
      const target = duration !== null ? clamp(time, 0, duration) : Math.max(0, Number.isFinite(time) ? time : 0);
      try {
        media.currentTime = target;
      } catch {
        // Ignore seek errors before metadata is ready.
      }
      report(target, { immediate: true });
    },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      for (const type of ['loadedmetadata', 'loadeddata', 'canplay', 'durationchange']) {
        media.removeEventListener(type, applyRestore);
      }
      media.removeEventListener('seeking', onSeeking);
      media.removeEventListener('timeupdate', onTimeUpdate);
      media.removeEventListener('pause', onPause);
      media.removeEventListener('seeked', onSeeked);
      media.removeEventListener('ended', onEnded);
    },
  };
}

export function createVideoViewerElement(video, { className = '', initialTime = 0 } = {}) {
  const doc = video?.ownerDocument || document;
  const root = doc.createElement('div');
  root.className = className ? `image-viewer files-video-viewer ${className}` : 'image-viewer files-video-viewer';
  root.dataset.zoomed = 'false';

  const stage = doc.createElement('div');
  stage.className = 'image-viewer-stage';
  stage.append(video);

  const controls = doc.createElement('div');
  controls.className = 'video-controls';

  const seekRow = doc.createElement('div');
  seekRow.className = 'video-seek-row';

  const currentEl = doc.createElement('span');
  currentEl.className = 'video-time';
  currentEl.dataset.videoCurrent = '';
  currentEl.textContent = formatMediaTime(initialTime > 0 ? initialTime : 0);

  const seekInput = doc.createElement('input');
  seekInput.type = 'range';
  seekInput.className = 'video-seek';
  seekInput.dataset.videoSeek = '';
  seekInput.min = '0';
  seekInput.max = String(SEEK_STEPS);
  seekInput.step = '1';
  seekInput.value = '0';
  seekInput.disabled = true;
  seekInput.setAttribute('aria-label', t('播放进度'));
  seekInput.dataset.i18nAriaLabel = '播放进度';

  const durationEl = doc.createElement('span');
  durationEl.className = 'video-time';
  durationEl.dataset.videoDuration = '';
  durationEl.textContent = '--:--';

  seekRow.append(currentEl, seekInput, durationEl);

  const actionsRow = doc.createElement('div');
  actionsRow.className = 'video-actions-row';

  const leftGroup = doc.createElement('div');
  leftGroup.className = 'video-actions-left';

  const toggleBtn = doc.createElement('button');
  toggleBtn.type = 'button';
  toggleBtn.className = 'icon-button small';
  toggleBtn.dataset.videoToggle = '';
  setButtonState(toggleBtn, { iconName: 'play', labelKey: '播放' });

  const muteBtn = doc.createElement('button');
  muteBtn.type = 'button';
  muteBtn.className = 'icon-button small';
  muteBtn.dataset.videoMute = '';
  setButtonState(muteBtn, { iconName: 'volume-2', labelKey: '静音' });

  const volumeInput = doc.createElement('input');
  volumeInput.type = 'range';
  volumeInput.className = 'video-volume';
  volumeInput.dataset.videoVolume = '';
  volumeInput.min = '0';
  volumeInput.max = '1';
  volumeInput.step = '0.05';
  volumeInput.value = '1';
  volumeInput.setAttribute('aria-label', t('音量'));
  volumeInput.dataset.i18nAriaLabel = '音量';

  leftGroup.append(toggleBtn, muteBtn, volumeInput);

  const zoomControls = createZoomControlsElement(doc, { labelKey: '视频缩放' });

  const rightGroup = doc.createElement('div');
  rightGroup.className = 'video-actions-right';

  const fullscreenBtn = doc.createElement('button');
  fullscreenBtn.type = 'button';
  fullscreenBtn.className = 'icon-button small';
  fullscreenBtn.dataset.videoFullscreen = '';
  setButtonState(fullscreenBtn, { iconName: 'maximize', labelKey: '全屏' });

  rightGroup.append(fullscreenBtn);

  actionsRow.append(leftGroup, zoomControls, rightGroup);
  controls.append(seekRow, actionsRow);
  root.append(stage, controls);
  return root;
}

export function mountVideoViewer(root, { scope = root, playback = null } = {}) {
  const stage = root.querySelector('.image-viewer-stage');
  const video = stage?.querySelector('video');
  const toggleBtn = root.querySelector('[data-video-toggle]');
  const muteBtn = root.querySelector('[data-video-mute]');
  const volumeInput = root.querySelector('[data-video-volume]');
  const seekInput = root.querySelector('[data-video-seek]');
  const currentEl = root.querySelector('[data-video-current]');
  const durationEl = root.querySelector('[data-video-duration]');
  const fullscreenBtn = root.querySelector('[data-video-fullscreen]');

  if (!stage || !video) {
    return { destroy() {}, reset() {}, zoomBy() {}, getState: () => ({ scale: 1, tx: 0, ty: 0 }) };
  }

  let scrubbing = false;
  let lastVolume = Number.isFinite(video.volume) && video.volume > 0 ? video.volume : 1;

  const validDuration = () => (Number.isFinite(video.duration) && video.duration > 0 ? video.duration : null);

  const isFullscreen = () => (
    document.fullscreenElement === root
    || document.webkitFullscreenElement === root
  );

  const updateRangeProgress = (input, ratio) => {
    const pct = clamp(ratio, 0, 1) * 100;
    input?.style?.setProperty?.('--progress', `${pct}%`);
  };

  const syncPlayState = () => {
    const playing = !video.paused && !video.ended;
    setButtonState(toggleBtn, playing
      ? { iconName: 'pause', labelKey: '暂停' }
      : { iconName: 'play', labelKey: '播放' });
  };

  const syncVolume = () => {
    const muted = Boolean(video.muted) || (Number.isFinite(video.volume) && video.volume === 0);
    const level = muted ? 0 : (Number.isFinite(video.volume) ? video.volume : 1);
    if (!muted && level > 0) lastVolume = level;
    setButtonState(muteBtn, muted
      ? { iconName: 'volume-x', labelKey: '取消静音' }
      : { iconName: 'volume-2', labelKey: '静音' });
    if (volumeInput) {
      volumeInput.value = String(level);
      updateRangeProgress(volumeInput, level);
    }
  };

  const syncTime = () => {
    const duration = validDuration();
    const current = playback
      ? playback.getPosition()
      : (Number.isFinite(video.currentTime) ? video.currentTime : 0);
    if (durationEl) durationEl.textContent = duration !== null ? formatMediaTime(duration) : '--:--';
    if (!scrubbing) {
      if (currentEl) currentEl.textContent = formatMediaTime(current);
      if (seekInput) {
        seekInput.disabled = duration === null;
        const ratio = duration !== null ? clamp(current / duration, 0, 1) : 0;
        seekInput.value = String(Math.round(ratio * SEEK_STEPS));
        updateRangeProgress(seekInput, ratio);
      }
    }
  };

  const syncFullscreen = () => {
    const active = isFullscreen();
    setButtonState(fullscreenBtn, active
      ? { iconName: 'minimize', labelKey: '退出全屏' }
      : { iconName: 'maximize', labelKey: '全屏' });
  };

  const togglePlay = () => {
    if (video.paused || video.ended) {
      Promise.resolve(video.play?.()).catch(() => {});
    } else {
      video.pause?.();
    }
  };

  const onToggleClick = () => togglePlay();

  const onMuteClick = () => {
    const muted = Boolean(video.muted) || (Number.isFinite(video.volume) && video.volume === 0);
    if (muted) {
      video.muted = false;
      if (!Number.isFinite(video.volume) || video.volume === 0) {
        video.volume = lastVolume > 0 ? lastVolume : 1;
      }
    } else {
      if (Number.isFinite(video.volume) && video.volume > 0) lastVolume = video.volume;
      video.muted = true;
    }
    syncVolume();
  };

  const onVolumeInput = () => {
    const next = clamp(Number(volumeInput.value), 0, 1);
    video.volume = next;
    video.muted = next === 0;
    if (next > 0) lastVolume = next;
    syncVolume();
  };

  const onSeekStart = () => { scrubbing = true; };

  const onSeekInput = () => {
    const duration = validDuration();
    if (duration === null) return;
    const ratio = clamp(Number(seekInput.value) / SEEK_STEPS, 0, 1);
    const target = ratio * duration;
    if (currentEl) currentEl.textContent = formatMediaTime(target);
    updateRangeProgress(seekInput, ratio);
    if (playback) playback.setPosition(target);
    else video.currentTime = target;
  };

  const onSeekEnd = () => {
    scrubbing = false;
    syncTime();
  };

  const onFullscreenClick = () => {
    if (isFullscreen()) {
      if (typeof document.exitFullscreen === 'function') {
        Promise.resolve(document.exitFullscreen()).catch(() => {});
      } else if (typeof document.webkitExitFullscreen === 'function') {
        document.webkitExitFullscreen();
      }
      return;
    }
    if (typeof root.requestFullscreen === 'function') {
      Promise.resolve(root.requestFullscreen()).catch(() => {});
    } else if (typeof root.webkitRequestFullscreen === 'function') {
      root.webkitRequestFullscreen();
    } else if (typeof video.webkitEnterFullscreen === 'function') {
      video.webkitEnterFullscreen();
    }
  };

  const onKeyDown = event => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    if (!root.isConnected || root.closest?.('[hidden]')) return;
    if (document.getElementById?.('modal')?.open) return;
    const target = event.target;
    const insideScope = Boolean(scope?.contains?.(target) || target === document.body || target === document.documentElement);
    if (!insideScope) return;
    if (target?.closest?.('textarea, select, [contenteditable]')) return;
    const tag = target?.tagName;
    if (event.key === ' ' || event.code === 'Space') {
      if (tag === 'BUTTON' || tag === 'A') return;
      if (tag === 'INPUT' && (target.type || 'text').toLowerCase() !== 'range') return;
      event.preventDefault();
      togglePlay();
      return;
    }
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      if (tag === 'INPUT' || tag === 'BUTTON' || tag === 'A') return;
      const duration = validDuration();
      if (duration === null) return;
      event.preventDefault();
      const delta = event.key === 'ArrowRight' ? KEYBOARD_SEEK_SECONDS : -KEYBOARD_SEEK_SECONDS;
      const next = clamp((video.currentTime || 0) + delta, 0, duration);
      if (playback) playback.setPosition(next);
      else video.currentTime = next;
      syncTime();
    }
  };

  const zoom = mountImageViewer(root, {
    scope,
    captureKeyboard: false,
    allowUnzoomedDrag: false,
    onTap: togglePlay,
  });

  toggleBtn?.addEventListener('click', onToggleClick);
  muteBtn?.addEventListener('click', onMuteClick);
  volumeInput?.addEventListener('input', onVolumeInput);
  seekInput?.addEventListener('pointerdown', onSeekStart);
  seekInput?.addEventListener('touchstart', onSeekStart, { passive: true });
  seekInput?.addEventListener('input', onSeekInput);
  seekInput?.addEventListener('change', onSeekEnd);
  seekInput?.addEventListener('pointerup', onSeekEnd);
  seekInput?.addEventListener('pointercancel', onSeekEnd);
  fullscreenBtn?.addEventListener('click', onFullscreenClick);
  for (const type of ['play', 'pause', 'ended']) video.addEventListener(type, syncPlayState);
  for (const type of ['loadedmetadata', 'durationchange', 'timeupdate', 'seeked', 'ended']) {
    video.addEventListener(type, syncTime);
  }
  video.addEventListener('volumechange', syncVolume);
  document.addEventListener('fullscreenchange', syncFullscreen);
  document.addEventListener('webkitfullscreenchange', syncFullscreen);
  window.addEventListener('keydown', onKeyDown);

  syncPlayState();
  syncVolume();
  syncTime();
  syncFullscreen();

  return {
    zoomBy: zoom.zoomBy,
    zoomTo: zoom.zoomTo,
    reset: zoom.reset,
    getState: zoom.getState,
    destroy() {
      zoom.destroy();
      toggleBtn?.removeEventListener('click', onToggleClick);
      muteBtn?.removeEventListener('click', onMuteClick);
      volumeInput?.removeEventListener('input', onVolumeInput);
      seekInput?.removeEventListener('pointerdown', onSeekStart);
      seekInput?.removeEventListener('touchstart', onSeekStart, { passive: true });
      seekInput?.removeEventListener('input', onSeekInput);
      seekInput?.removeEventListener('change', onSeekEnd);
      seekInput?.removeEventListener('pointerup', onSeekEnd);
      seekInput?.removeEventListener('pointercancel', onSeekEnd);
      fullscreenBtn?.removeEventListener('click', onFullscreenClick);
      for (const type of ['play', 'pause', 'ended']) video.removeEventListener(type, syncPlayState);
      for (const type of ['loadedmetadata', 'durationchange', 'timeupdate', 'seeked', 'ended']) {
        video.removeEventListener(type, syncTime);
      }
      video.removeEventListener('volumechange', syncVolume);
      document.removeEventListener('fullscreenchange', syncFullscreen);
      document.removeEventListener('webkitfullscreenchange', syncFullscreen);
      window.removeEventListener('keydown', onKeyDown);
    },
  };
}
