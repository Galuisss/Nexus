import { t, locale } from './i18n.js';
import { h } from './views.js';
import DOMPurify from './vendor/purify.js';

export async function parseEmail(name, raw) {
  if (!/\.eml$/i.test(name)) return;
  try {
    const { default: PostalMime } = await import('./vendor/postal-mime.js');
    const mail = await PostalMime.parse(raw);
    if (mail.subject || mail.from || mail.text || mail.html || mail.attachments.length) return mail;
  } catch { /* Keep the source view for malformed messages. */ }
}

function addressLabel({ name, address, group }) {
  if (group) return `${name}: ${group.map(addressLabel).join(', ')}`;
  return name && address ? `${name} <${address}>` : name || address;
}

function htmlBody(html) {
  const body = DOMPurify.sanitize(html, {
    RETURN_DOM_FRAGMENT: true,
    ALLOWED_TAGS: [
      'p', 'div', 'span', 'br', 'hr', 'a', 'b', 'strong', 'i', 'em', 'u', 's', 'small',
      'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol', 'li', 'blockquote', 'pre', 'code',
      'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td',
    ],
    ALLOWED_ATTR: ['href', 'colspan', 'rowspan'],
    ALLOWED_URI_REGEXP: /^(?:https?:\/\/|mailto:)/i,
    ALLOW_DATA_ATTR: false,
    ALLOW_ARIA_ATTR: false,
  });
  for (const link of body.querySelectorAll('a[href]')) {
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
  }
  return body;
}

export function renderEmail(content, mail) {
  const date = new Date(mail.date);
  const fields = [
    ['发件人', mail.from && addressLabel(mail.from)],
    ['收件人', mail.to?.map(addressLabel).join(', ')],
    ['抄送', mail.cc?.map(addressLabel).join(', ')],
    ['日期', Number.isNaN(date.getTime()) ? mail.date : date.toLocaleString(locale())],
    ['附件', mail.attachments.map(item => item.filename || item.mimeType).join(', ')],
  ].filter(([, value]) => value);
  content.className = 'files-preview-content files-markdown files-email';
  const subject = mail.subject ? `<h2>${h(mail.subject)}</h2>` : '';
  const details = fields.map(([key, value]) =>
    `<dt data-i18n="${key}">${t(key)}</dt><dd>${h(value)}</dd>`).join('');
  const header = subject || details ? `<header>${subject}<dl>${details}</dl></header>` : '';
  content.innerHTML = `${header}<article></article>`;
  const body = content.querySelector('article');
  if (mail.text?.trim() || !mail.html) {
    body.textContent = mail.text || '';
  } else {
    body.className = 'markdown';
    body.append(htmlBody(mail.html));
  }
}
