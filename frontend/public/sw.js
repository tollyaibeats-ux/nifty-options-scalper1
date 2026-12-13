// Minimal service worker: makes the dashboard installable ("Add to Home screen").
// It deliberately caches NOTHING – trading data must always be live from the server.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
