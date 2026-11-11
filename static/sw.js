// Service worker cua POS (PWA): cai thanh app + nhan thong bao day (don hang moi).
// KHONG luu dem du lieu: moi yeu cau van di thang len may chu (du lieu ban hang luon moi nhat).
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {
  // De trinh duyet tu xu ly (mang binh thuong).
});

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (e) {
    data = { title: "POS", body: event.data ? event.data.text() : "" };
  }
  const title = data.title || "POS - Thông báo";
  const options = {
    body: data.body || "",
    tag: data.tag || undefined,
    renotify: !!data.tag,
    icon: "/static/img/app/icon-192.png",
    badge: "/static/img/app/icon-192.png",
    data: { url: data.url || "/" },
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL((event.notification.data && event.notification.data.url) || "/", self.location.origin).href;
  event.waitUntil((async () => {
    const all = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of all) {
      if (new URL(client.url).origin === self.location.origin) {
        // App dang mo: bao trang tu mo don (khong tai lai trang)
        client.postMessage({ type: "pos-open-url", url });
        return client.focus();
      }
    }
    return self.clients.openWindow(url);
  })());
});
