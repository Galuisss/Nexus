import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { test } from 'node:test';

class MemoryCache {
  constructor() {
    this.store = new Map();
  }

  _key(request) {
    const url = typeof request === 'string' ? request : request.url;
    return new URL(url, 'https://nexus.test').href;
  }

  async match(request) {
    const hit = this.store.get(this._key(request));
    return hit ? hit.clone() : undefined;
  }

  async put(request, response) {
    this.store.set(this._key(request), response.clone());
  }

  async delete(request) {
    return this.store.delete(this._key(request));
  }

  async keys() {
    return [...this.store.keys()].map(url => new Request(url));
  }
}

class MemoryCacheStorage {
  constructor() {
    this.caches = new Map();
  }

  async open(name) {
    if (!this.caches.has(name)) this.caches.set(name, new MemoryCache());
    return this.caches.get(name);
  }

  async keys() {
    return [...this.caches.keys()];
  }

  async delete(name) {
    return this.caches.delete(name);
  }

  async match(request) {
    for (const cache of this.caches.values()) {
      const hit = await cache.match(request);
      if (hit) return hit;
    }
    return undefined;
  }
}

test('rendered service worker reuses unchanged assets, prunes stale caches, and serves offline fallback', async () => {
  const python = process.env.PYTHON || (existsSync('.venv/bin/python') ? '.venv/bin/python' : 'python3');
  const rendered = execFileSync(
    python,
    [
      '-c',
      'from pathlib import Path; from nexus.assets import FrontendAssets; '
      + 'snap = FrontendAssets(Path("src/nexus/static")).snapshot(); '
      + 'print(snap.assets["sw.js"].content.decode("utf-8"))',
    ],
    { encoding: 'utf8' },
  );

  // Stub minimal SW runtime globals and import the rendered service worker module.
  const listeners = new Map();
  const caches = new MemoryCacheStorage();
  const fetched = [];
  let failNetwork = false;
  let skippedWaiting = false;
  let claimed = false;

  globalThis.caches = caches;
  globalThis.self = {
    location: new URL('https://nexus.test/sw.js'),
    addEventListener(type, fn) {
      listeners.set(type, fn);
    },
    async skipWaiting() {
      skippedWaiting = true;
    },
    clients: {
      async claim() {
        claimed = true;
      },
      async matchAll() {
        return [];
      },
    },
    registration: {
      async showNotification() {},
    },
  };
  globalThis.fetch = async request => {
    const url = typeof request === 'string' ? request : request.url;
    fetched.push(new URL(url, 'https://nexus.test').pathname + new URL(url, 'https://nexus.test').search);
    if (failNetwork) throw new TypeError('offline');
    return new Response(`body:${url}`, { status: 200 });
  };

  // Seed a legacy shell cache with one unchanged asset and a stale immutable entry.
  const styleMatch = rendered.match(/\/static\/style\.css\?v=[0-9a-f]{12}/);
  assert.ok(styleMatch, 'expected versioned style.css in rendered sw.js');
  const styleUrl = styleMatch[0];
  const mermaidMatch = rendered.match(/\/static\/vendor\/mermaid\.js\?v=[0-9a-f]{12}/);
  assert.ok(mermaidMatch, 'expected versioned mermaid.js in IMMUTABLE_ASSETS');
  const mermaidUrl = mermaidMatch[0];

  const legacyShell = await caches.open('nexus-shell-v172');
  await legacyShell.put(styleUrl, new Response('cached-style', { status: 200 }));

  const immutable = await caches.open('nexus-immutable-v1');
  await immutable.put('/static/vendor/mermaid.js?v=000000000000', new Response('stale-mermaid', { status: 200 }));
  await immutable.put(mermaidUrl, new Response('current-mermaid', { status: 200 }));

  const dir = mkdtempSync(join(tmpdir(), 'nexus-sw-test-'));
  try {
    const swFile = join(dir, 'sw.mjs');
    const copyUrl = pathToFileURL(join(process.cwd(), 'src/nexus/static/copy.js')).href;
    const runnable = rendered.replace(/from '\.\/static\/copy\.js\?v=[0-9a-f]{12}'/, `from '${copyUrl}'`);
    writeFileSync(swFile, runnable, 'utf8');
    await import(pathToFileURL(swFile).href);

    // Run install: unchanged style.css must be reused without hitting network.
    const installPromises = [];
    listeners.get('install')({ waitUntil: p => installPromises.push(p) });
    await Promise.all(installPromises);
    assert.equal(skippedWaiting, true);
    assert.ok(!fetched.includes(styleUrl), 'unchanged precached asset should be reused from old cache');
    assert.ok(fetched.includes('/'), 'root entry must be re-fetched on install');

    // Run activate: legacy shell cache and stale immutable entry must be removed.
    const activatePromises = [];
    listeners.get('activate')({ waitUntil: p => activatePromises.push(p) });
    await Promise.all(activatePromises);
    assert.equal(claimed, true);
    assert.ok(!(await caches.keys()).includes('nexus-shell-v172'));
    assert.equal(await immutable.match('/static/vendor/mermaid.js?v=000000000000'), undefined);
    assert.ok(await immutable.match(mermaidUrl), 'still-valid immutable asset should survive activate');

    // Versioned static requests serve Cache-First.
    const fetchCountBefore = fetched.length;
    let responsePromise;
    listeners.get('fetch')({
      request: new Request(`https://nexus.test${mermaidUrl}`, { method: 'GET' }),
      respondWith: p => { responsePromise = p; },
    });
    const cachedMermaid = await responsePromise;
    assert.equal(await cachedMermaid.text(), 'current-mermaid');
    assert.equal(fetched.length, fetchCountBefore);

    // API requests bypass the service worker completely, including download navigations.
    let apiHandled = false;
    listeners.get('fetch')({
      request: new Request('https://nexus.test/api/config', { method: 'GET' }),
      respondWith: () => { apiHandled = true; },
    });
    listeners.get('fetch')({
      request: { method: 'GET', mode: 'navigate', url: 'https://nexus.test/api/machines/local/files/download?path=%2Ftmp%2Fpaper.pdf' },
      respondWith: () => { apiHandled = true; },
    });
    assert.equal(apiHandled, false);

    // Failed navigation falls back to cached /offline.html.
    failNetwork = true;
    let offlinePromise;
    listeners.get('fetch')({
      request: { method: 'GET', mode: 'navigate', url: 'https://nexus.test/' },
      respondWith: p => { offlinePromise = p; },
    });
    const offlineResponse = await offlinePromise;
    assert.match(await offlineResponse.text(), /offline\.html/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
