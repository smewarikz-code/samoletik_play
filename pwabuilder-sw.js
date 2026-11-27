// Service Worker for Самолётик: Эра приключений
// v5: scoped cache paths so the app updates correctly under /samoletik_play/.
const CACHE_NAME = "samoletik-shell-v5";
const APP_BASE = new URL("./", self.registration.scope).pathname;
const APP_FILES = [
  "", "index.html", "manifest.json", "icon-192.png", "icon-512.png",
  ...["tropical.jpg", "ice.jpg", "neon-city.jpg", "desert.jpg", "valley.jpg", "storm.jpg"]
    .map(name => "backgrounds/" + name),
  ...["classic", "gold", "diamond", "cosmic", "emerald", "storm", "phoenix"]
    .map(id => "planes/" + id + ".png"),
  ...Array.from({length: 12}, (_, i) => "pillars/pillar-" + i + ".png")
];
const APP_SHELL = APP_FILES.map(path => new URL(path, self.registration.scope).pathname);
const HOME_URL = new URL("./", self.registration.scope).pathname;
const INDEX_URL = new URL("index.html", self.registration.scope).pathname;

self.addEventListener("install", event => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE_NAME);
    await cache.addAll(APP_SHELL);
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", event => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter(key => key.startsWith("samoletik-shell-") && key !== CACHE_NAME)
      .map(key => caches.delete(key)));
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", event => {
  const request = event.request;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || request.method !== "GET") return;

  if (request.mode === "navigate" && url.pathname.startsWith(APP_BASE)) {
    event.respondWith(fetch(request).then(response => {
      if (response && response.ok) {
        const copy = response.clone();
        caches.open(CACHE_NAME).then(cache => cache.put(HOME_URL, copy));
      }
      return response;
    }).catch(async () => (await caches.match(HOME_URL)) || (await caches.match(INDEX_URL))));
    return;
  }

  if (APP_SHELL.includes(url.pathname)) {
    event.respondWith(caches.match(request).then(cached => cached || fetch(request)));
  }
});
