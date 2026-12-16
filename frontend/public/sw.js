// Minimal service worker: makes the dashboard installable ("Add to Home screen").
// It deliberately caches NOTHING – trading data must always be live from the server.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});

// Phone alerts (Zerodha not logged in, prices disconnected, ...)
self.addEventListener("push", (e) => {
  let d = { title: "Scalper", body: "", tag: "scalper" };
  try { d = { ...d, ...e.data.json() }; } catch (_) { if (e.data) d.body = e.data.text(); }
  e.waitUntil(self.registration.showNotification(d.title, { body: d.body, tag: d.tag, renotify: true, icon: "/icon-192.png" }));
});
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil((async () => {
    const all = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    if (all.length) return all[0].focus();
    return self.clients.openWindow("/");
  })());
});
