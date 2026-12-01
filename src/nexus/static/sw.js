import { translate } from './static/copy.js?v=170';
const CACHE = 'nexus-shell-v170';
const PREFERENCES = 'nexus-preferences';
const ASSETS = [
  '/', '/offline.html', '/manifest.webmanifest',
  '/static/style.css?v=170', '/static/app.js?v=170', '/static/api.js?v=170', '/static/views.js?v=170',
  '/static/i18n.js?v=170', '/static/copy.js?v=170', '/static/en.js?v=170', '/static/feedback.js?v=170', '/static/manifest.zh-CN.webmanifest?v=170',
  '/static/composer.js?v=170', '/static/select.js?v=170', '/static/pwa.js?v=170', '/static/icons.js?v=170', '/static/files.js?v=170', '/static/file-browser.js?v=170',
  '/static/goals.js?v=170',
  '/static/throughput.js?v=170', '/static/markdown.js?v=170', '/static/layout.js?v=170', '/static/machine-filter.js?v=170',
  '/static/context-menu.js?v=170', '/static/groups.js?v=170',
  '/static/tooltip.js?v=170', '/static/accounts.js?v=170', '/static/features.js?v=170',
  '/static/conversation.js?v=170', '/static/conversation-state.js?v=170', '/static/conversation-controller.js?v=170',
  '/static/conversation-actions.js?v=170',
  '/static/context.js?v=170', '/static/side.js?v=170', '/static/developer.js?v=170', '/static/terminals.js?v=170',
  '/static/vendor/xterm.js?v=170', '/static/vendor/xterm-addon-fit.js?v=170', '/static/vendor/xterm.css?v=170',
  '/static/visualizations.js?v=170', '/static/vendor/visualize-template.html?v=170', '/static/vendor/visualize-calendar.js?v=170', '/static/vendor/lucide.js?v=170',
  '/static/vendor/marked.js?v=170', '/static/vendor/purify.js?v=170',
  '/static/mermaid.js?v=170', '/static/vendor/mermaid.js?v=170',
  '/static/pdf-viewer.js?v=170', '/static/pdf-viewer.css?v=170',
  ...[
    'web/viewer.html', 'web/viewer.mjs', 'web/viewer.css',
    'build/pdf.mjs', 'build/pdf.worker.mjs', 'build/pdf.renderer.mjs',
  ].map(path => `/static/vendor/pdfjs-6.5.438/${path}?v=170`),
  '/static/vendor/pdfjs-6.5.438/web/locale/locale.json',
  '/static/vendor/pdfjs-6.5.438/web/locale/en-US/viewer.ftl',
  '/static/vendor/pdfjs-6.5.438/web/locale/zh-CN/viewer.ftl',
  '/static/vendor/katex.js?v=170', '/static/vendor/katex.css', '/static/favicon.svg?v=170',
  '/static/icon-192.png?v=170', '/static/icon-512.png?v=170', '/static/icon-maskable-512.png?v=170',
  '/static/apple-touch-icon.png?v=170',
];

self.addEventListener('message', event => {
  if (event.data?.type !== 'nexus/language') return;
  event.waitUntil(caches.open(PREFERENCES).then(cache => cache.put('/language', new Response(event.data.language))));
});

self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(ASSETS.map(asset => new Request(asset, { cache: 'reload' })))).then(() => self.skipWaiting()));
});

self.addEventListener('push', event => {
  const message = event.data?.json() || {};
  event.waitUntil((async () => {
    const preferences = await caches.open(PREFERENCES);
    const saved = await preferences.match('/language');
    const language = (saved ? await saved.text() : navigator.language).toLowerCase().startsWith('zh') ? 'zh-CN' : 'en';
    const title = translate(language, message.title || '任务已完成');
    const body = message.session
      ? `${message.session.machine} · ${message.session.name || translate(language, '新会话')}`
      : translate(language, message.body || '');
    let error;
    try {
      await self.registration.showNotification(title, {
        body, tag: message.tag, renotify: Boolean(message.tag), icon: '/static/icon-192.png?v=170',
        badge: '/static/icon-192.png?v=170', data: { url: message.url || '/' },
      });
    } catch (cause) {
      if (!message.testId) throw cause;
      error = cause.message;
    }
    if (message.testId) {
      for (const client of await self.clients.matchAll({ type: 'window', includeUncontrolled: true })) {
        client.postMessage({ type: 'nexus/push-test', testId: message.testId, error });
      }
    }
  })());
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const target = new URL(event.notification.data?.url || '/', self.location.origin);
  event.waitUntil((async () => {
    for (const client of await self.clients.matchAll({ type: 'window', includeUncontrolled: true })) {
      if (new URL(client.url).origin === target.origin) {
        await client.focus();
        client.postMessage({ type: 'nexus/open-thread', url: target.href });
        return;
      }
    }
    await self.clients.openWindow(target.href);
  })());
});

self.addEventListener('pushsubscriptionchange', event => {
  event.waitUntil((async () => {
    const subscription = event.newSubscription || await self.registration.pushManager.subscribe(event.oldSubscription.options);
    await fetch('/api/push/subscriptions', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(subscription),
    });
    if (event.oldSubscription && event.oldSubscription.endpoint !== subscription.endpoint) {
      await fetch('/api/push/subscriptions', {
        method: 'DELETE', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ endpoint: event.oldSubscription.endpoint }),
      });
    }
  })());
});

self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(key => key.startsWith('nexus-shell-') && key !== CACHE).map(key => caches.delete(key)))).then(() => self.clients.claim()));
});

self.addEventListener('fetch', event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== 'GET' || url.origin !== self.location.origin) return;
  if (request.mode !== 'navigate' && !url.pathname.startsWith('/static/')) return;
  event.respondWith((async () => {
    const cache = await caches.open(CACHE);
    try {
      const response = await fetch(request, { cache: 'no-cache' });
      if (response.ok) await cache.put(request, response.clone());
      return response;
    } catch {
      return cache.match(request.mode === 'navigate' ? '/offline.html' : request);
    }
  })());
});
