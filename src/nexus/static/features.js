import { setFeedback } from './feedback.js?v=171';
import { api } from './api.js?v=171';
import { t } from './i18n.js?v=171';
import { setSettingsDisabled } from './select.js?v=171';

export function featuresPanel(features = {}) {
  return `<label class="switch-field"><span><strong data-i18n="工具调用编号">${t("工具调用编号")}</strong></span><input type="checkbox" role="switch" id="feature-tool-call-id" aria-label="${t("工具调用编号")}" data-i18n-aria-label="工具调用编号" ${features.toolCallId ? 'checked' : ''}><span class="switch-track" aria-hidden="true"></span></label>`;
}

export function bindFeatures(config) {
  const control = document.getElementById('feature-tool-call-id');
  const error = document.getElementById('modal-error');
  let saving = false;
  let touched = false;
  const showError = message => {
    if (!control.isConnected) return;
    setFeedback(error, message);
    error.hidden = !message;
  };
  control.onchange = async () => {
    touched = true;
    saving = true;
    control.closest('label').dataset.saving = '';
    control.disabled = true;
    try {
      config.features = await api('/features', { method: 'PATCH', body: { toolCallId: control.checked } });
      showError('');
    } catch (failure) {
      control.checked = Boolean(config.features?.toolCallId);
      showError(failure);
    } finally {
      saving = false;
      control.disabled = false;
      delete control.closest('label').dataset.saving;
    }
  };
  api('/features').then(features => {
    if (touched) return;
    config.features = features;
    if (control.isConnected && !saving) control.checked = features.toolCallId;
  }).catch(failure => { if (!touched) showError(failure); });
}

export function toolCompactControl(control, settings, unavailable, saving) {
  control.hidden = !settings.toolCallId;
  control.classList.toggle('enabled', Boolean(settings.toolCallCompact));
  control.setAttribute('aria-pressed', String(Boolean(settings.toolCallCompact)));
  control.setAttribute('aria-checked', String(Boolean(settings.toolCallCompact)));
  const value = control.querySelector('[data-compact-value]');
  if (value) value.textContent = settings.toolCallCompact ? t("开启") : t("已关闭");
  setSettingsDisabled(control, unavailable, saving);
}
