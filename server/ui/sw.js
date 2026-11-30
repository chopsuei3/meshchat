// MeshChat UI (meshchat-server; modified version of MeshChat, GPLv3 + AREDN terms).
// Service worker: caches the app shell only, never messages or any API or
// CGI response. Network first, so a reachable server always wins; the cached
// shell is only for opening the app while the mesh link is down.
const CACHE = "meshchat-shell-v1";
const SHELL = ["/meshchat/", "/meshchat/app.css", "/meshchat/app.js", "/meshchat/util.js", "/meshchat/net.js",
               "/meshchat/theme.js", "/meshchat/icon.svg", "/meshchat/icon-192.png", "/meshchat/manifest.webmanifest",
               "/meshchat/alert.mp3"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin) return;
  const path = url.pathname === "/meshchat" ? "/meshchat/" : url.pathname;
  if (!SHELL.includes(path)) return; // /api/, /cgi-bin/ and everything else: straight to the network
  event.respondWith(fetch(event.request)
    .then((response) => {
      if (response.ok) {
        const copy = response.clone();
        caches.open(CACHE).then((cache) => cache.put(path, copy));
      }
      return response;
    })
    .catch(() => caches.match(path)));
});
