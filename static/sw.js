// Service worker toi thieu de cai POS thanh app (PWA) tren Android/iPhone.
// KHONG luu dem du lieu: moi yeu cau van di thang len may chu (du lieu ban hang luon moi nhat).
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {
  // De trinh duyet tu xu ly (mang binh thuong).
});
