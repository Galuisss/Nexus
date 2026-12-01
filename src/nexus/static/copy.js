import english from './en.js?v=169';

// Shared by the page, offline screen, and service worker.
export function translate(language, message, ...values) {
  const translated = language === 'en' ? english[message] ?? message : message;
  const text = typeof translated === 'function' ? translated(...values) : translated;
  return text.replace(/\{(\d+)\}/g, (match, index) => index < values.length ? String(values[index] ?? '') : match);
}
