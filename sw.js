// Cache a complete public release together. Shared-device messages, media and
// requests to the API never enter this cache.
const scope = self.registration.scope;
const prefix = 'chatter-shell:' + scope + ':';
const cacheName = prefix + 'v2';
const navigationBudgetMs = 1500;
const home = new URL('index.html', scope).href;
const files = ['index.html', 'vendor/supabase-2.49.10.js', 'outbox.js',
  'manifest.webmanifest', 'icon-192.png', 'icon-512.png'];
const assets = new Set(files.map(file => new URL(file, scope).href));
let refreshing;
// When navigation falls back, its scripts must come from the same snapshot
// even if the background refresh completes while the document is parsing.
const pageShells = new Map();

async function fallbackPage(cache, clientId) {
  const responses = await cache.matchAll();
  const byURL = new Map(responses.map(response => [response.url, response]));
  if (clientId && byURL.has(home)) {
    pageShells.set(clientId, byURL);
    setTimeout(() => { if (pageShells.get(clientId) === byURL) pageShells.delete(clientId); }, 60000);
  }
  return byURL.get(home);
}

function refreshShell(timeoutMs) {
  if (!refreshing) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    const requests = [...assets].map(url => new Request(url, {
      cache: 'no-cache', credentials: 'omit', redirect: 'error', signal: controller.signal
    }));
    refreshing = caches.open(cacheName).then(cache => cache.addAll(requests))
      .finally(() => { clearTimeout(timer); refreshing = null; });
  }
  return refreshing;
}

self.addEventListener('install', event => {
  event.waitUntil(refreshShell(30000));
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith(prefix) && key !== cacheName) await caches.delete(key);
    }
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', event => {
  const request = event.request;
  if (request.method !== 'GET' || request.headers.has('Authorization') || request.headers.has('Range')) return;
  const url = new URL(request.url);
  url.search = '';
  url.hash = '';
  const isHome = request.mode === 'navigate' && (url.href === scope || url.href === home);
  if (!isHome && !assets.has(request.url)) return;

  if (isHome) {
    const refresh = refreshShell(30000);
    event.waitUntil(refresh.catch(() => {}));
    event.respondWith((async () => {
      let timer;
      try {
        const ready = await Promise.race([
          refresh.then(() => true, () => false),
          new Promise(resolve => { timer = setTimeout(() => resolve(false), navigationBudgetMs); })
        ]);
        const cache = await caches.open(cacheName);
        const page = ready ? await cache.match(home) : await fallbackPage(cache, event.resultingClientId);
        return page || fetch(request);
      } finally { clearTimeout(timer); }
    })());
    return;
  }
  event.respondWith((async () => {
    const snapshot = pageShells.get(event.clientId);
    const saved = snapshot?.get(request.url);
    if (saved) return saved.clone();
    return (await caches.match(request.url, { cacheName })) || fetch(request);
  })());
});
