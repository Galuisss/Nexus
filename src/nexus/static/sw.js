import { translate } from './static/copy.js';

const BUILD = 'dev';
const CACHE = `nexus-shell-${BUILD}`;
const IMMUTABLE_CACHE = 'nexus-immutable-v1';
const PREFERENCES = 'nexus-preferences';
const PRECACHE_ASSETS = [
  '/',
  '/offline.html',
  '/manifest.webmanifest',
];
const IMMUTABLE_ASSETS = [];
const ICON = '/static/icon-192.png';

function versionedKey(url) {
  const version = url.searchParams.get('v');
  return version ? `${url.pathname}?v=${encodeURIComponent(version)}` : null;
}

async function precacheAsset(cache, asset) {
  const target = new URL(asset, self.location.origin).href;
  if (asset.includes('?v=')) {
    const existing = await caches.match(target);
    if (existing?.ok) {
      await cache.put(target, existing.clone());
      return;
    }
  }
  const response = await fetch(new Request(target, { cache: 'reload' }));
  if (!response.ok) throw new Error(`Failed to precache ${asset}: ${response.status}`);
  await cache.put(target, response);
}

self.addEventListener('message', event => {
  if (event.data?.type !== 'nexus/language') return;
  event.waitUntil(caches.open(PREFERENCES).then(cache => cache.put('/language', new Response(event.data.language))));
});

self.addEventListener('install', event => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    await Promise.all(PRECACHE_ASSETS.map(asset => precacheAsset(cache, asset)));
    await self.skipWaiting();
  })());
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
        body, tag: message.tag, renotify: Boolean(message.tag), icon: ICON,
        badge: ICON, data: { url: message.url || '/' },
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
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(
      keys
        .filter(key => key.startsWith('nexus-shell-') && key !== CACHE)
        .map(key => caches.delete(key)),
    );
    if (IMMUTABLE_ASSETS.length) {
      const valid = new Set(IMMUTABLE_ASSETS.map(asset => new URL(asset, self.location.origin).href));
      const immutable = await caches.open(IMMUTABLE_CACHE);
      const cached = await immutable.keys();
      await Promise.all(cached.filter(request => !valid.has(request.url)).map(request => immutable.delete(request)));
    }
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== 'GET' || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/')) return;
  if (request.mode !== 'navigate' && !url.pathname.startsWith('/static/')) return;
  event.respondWith((async () => {
    if (request.mode === 'navigate' && !url.pathname.startsWith('/static/')) {
      const cache = await caches.open(CACHE);
      try {
        const response = await fetch(request, { cache: 'no-cache' });
        if (response.ok && (url.pathname === '/' || url.pathname === '/offline.html')) {
          await cache.put(url.pathname, response.clone());
        }
        return response;
      } catch {
        return (await cache.match('/offline.html')) || Response.error();
      }
    }
    const key = versionedKey(url);
    if (key) {
      const cached = await caches.match(key);
      if (cached) return cached;
      const response = await fetch(request);
      if (response.ok) {
        const cache = await caches.open(IMMUTABLE_CACHE);
        await cache.put(key, response.clone());
      }
      return response;
    }
    const cache = await caches.open(CACHE);
    try {
      const response = await fetch(request, { cache: 'no-cache' });
      if (response.ok) await cache.put(request, response.clone());
      return response;
    } catch {
      return (await cache.match(request)) || Response.error();
    }
  })());
});
