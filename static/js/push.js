// Thong bao day (Web Push): bat/tat tren thiet bi nay, gui thu, mo don khi bam thong bao.
// window.fetch da duoc auth.js gan token dang nhap.
(function () {
  'use strict';

  function isIOS() {
    return /iPad|iPhone|iPod/.test(navigator.userAgent) ||
      (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  }
  function isStandalone() {
    return (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) ||
      window.navigator.standalone === true;
  }
  function supported() {
    return 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
  }
  function b64uToBytes(s) {
    s = s.replace(/-/g, '+').replace(/_/g, '/');
    while (s.length % 4) s += '=';
    const raw = atob(s);
    const out = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }
  async function getReg() {
    let reg = await navigator.serviceWorker.getRegistration('/');
    if (!reg) reg = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
    return navigator.serviceWorker.ready.then(() => reg);
  }
  async function currentSub() {
    if (!supported()) return null;
    try { return await (await getReg()).pushManager.getSubscription(); } catch (e) { return null; }
  }
  async function postJSON(url, body) {
    const res = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
    let data = {};
    try { data = await res.json(); } catch (e) { /* bo qua */ }
    if (!res.ok) throw new Error(data.detail || ('Lỗi ' + res.status));
    return data;
  }

  // Trang thai hien tren o Cai dat
  async function state() {
    if (isIOS() && !isStandalone()) return 'ios-install';
    if (!supported()) return 'unsupported';
    if (Notification.permission === 'denied') return 'denied';
    return (await currentSub()) ? 'on' : 'off';
  }

  async function enable() {
    if (isIOS() && !isStandalone()) throw new Error('Trên iPhone cần "Thêm vào Màn hình chính" rồi mở app từ biểu tượng đó.');
    if (!supported()) throw new Error('Trình duyệt này không hỗ trợ thông báo.');
    const perm = await Notification.requestPermission();
    if (perm !== 'granted') throw new Error('Anh/chị chưa cho phép thông báo. Vào cài đặt trình duyệt để cho phép lại.');
    const reg = await getReg();
    const keyRes = await fetch('/api/push/public-key');
    if (!keyRes.ok) throw new Error('Không lấy được khóa thông báo từ máy chủ.');
    const { public_key } = await keyRes.json();
    let sub = await reg.pushManager.getSubscription();
    if (sub) {
      // Khoa may chu doi (vd chuyen sang Cloudflare) -> dang ky lai
      const cur = sub.options && sub.options.applicationServerKey;
      const want = b64uToBytes(public_key);
      if (cur && new Uint8Array(cur).toString() !== want.toString()) { await sub.unsubscribe(); sub = null; }
    }
    if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64uToBytes(public_key) });
    await postJSON('/api/push/subscribe', sub.toJSON());
  }

  async function disable() {
    const sub = await currentSub();
    if (!sub) return;
    try { await postJSON('/api/push/unsubscribe', { endpoint: sub.endpoint }); } catch (e) { /* van huy tren may */ }
    await sub.unsubscribe();
  }

  async function test() {
    return postJSON('/api/push/test', {});
  }

  // ---- giao dien o Cai dat > Thong bao
  const TEXT = {
    'on': ['✅ Đã bật trên thiết bị này', 'text-emerald-700'],
    'off': ['Chưa bật trên thiết bị này', 'text-slate-600'],
    'denied': ['⛔ Trình duyệt đang CHẶN thông báo của POS. Mở cài đặt trang (biểu tượng ổ khóa cạnh địa chỉ) → Thông báo → Cho phép.', 'text-rose-700'],
    'unsupported': ['Trình duyệt này không hỗ trợ thông báo. Dùng Chrome/Edge (máy tính, Android) hoặc Safari trên iPhone (iOS 16.4+).', 'text-amber-700'],
    'ios-install': ['📱 Trên iPhone: bấm nút Chia sẻ (ô vuông có mũi tên) → "Thêm vào Màn hình chính", rồi mở POS từ biểu tượng mới đó và bật lại ở đây. Cần iOS 16.4 trở lên.', 'text-amber-700'],
  };

  async function render() {
    const box = document.getElementById('push-settings-status');
    if (!box) return;
    const st = await state();
    const t = TEXT[st] || ['', ''];
    box.textContent = t[0];
    box.className = 'text-xs font-semibold ' + t[1];
    const on = document.getElementById('btn-push-enable');
    const off = document.getElementById('btn-push-disable');
    const tst = document.getElementById('btn-push-test');
    if (on) on.classList.toggle('hidden', st === 'on' || st === 'unsupported' || st === 'ios-install');
    if (off) off.classList.toggle('hidden', st !== 'on');
    if (tst) tst.classList.toggle('hidden', st !== 'on');
  }

  function msg(text, ok) {
    const el = document.getElementById('push-settings-msg');
    if (el) { el.textContent = text; el.className = 'text-xs mt-2 ' + (ok ? 'text-emerald-700' : 'text-rose-700'); }
  }

  async function run(fn, okText) {
    try {
      const r = await fn();
      if (okText) msg(typeof okText === 'function' ? okText(r) : okText, true);
    } catch (e) {
      msg(e.message || String(e), false);
    }
    render();
  }

  window.PosPush = {
    state, enable, disable, test, render,
    onEnable: () => run(enable, 'Đã bật. Bấm "Gửi thử" để kiểm tra.'),
    onDisable: () => run(disable, 'Đã tắt thông báo trên thiết bị này.'),
    onTest: () => run(test, (r) => r.sent ? 'Đã gửi thử — thông báo sẽ hiện trong vài giây.' : 'Gửi thử chưa thành công, thử bật lại.'),
  };

  // ---- bam thong bao -> mo dung don / dung tab
  function openFromUrl(href) {
    let u;
    try { u = new URL(href, location.origin); } catch (e) { return false; }
    const code = u.searchParams.get('open_order');
    const tab = u.searchParams.get('tab');
    if (!code && !tab) return false;
    const go = () => {
      if (typeof window.switchTab !== 'function') return setTimeout(go, 200);
      if (code) {
        window.switchTab('orders');
        let tries = 0;
        const open = () => {
          if (typeof window.viewOrderDetailModal === 'function') return window.viewOrderDetailModal(code);
          if (++tries < 20) setTimeout(open, 300);
        };
        open();
      } else {
        window.switchTab(tab);
      }
    };
    go();
    return true;
  }
  window.PosPush.openFromUrl = openFromUrl;

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.addEventListener('message', (ev) => {
      if (ev.data && ev.data.type === 'pos-open-url') openFromUrl(ev.data.url);
    });
  }
  // Mo app tu thong bao (app dang dong): /?open_order=HD... -> mo don sau khi dang nhap xong
  window.addEventListener('load', () => {
    const p = new URLSearchParams(location.search);
    if (!p.get('open_order') && !p.get('tab')) return;
    const href = location.href;
    history.replaceState(null, '', location.pathname);
    const wait = () => {
      // eslint-disable-next-line no-undef
      const A = (typeof Auth !== 'undefined') ? Auth : window.Auth;
      const logged = A && typeof A.getToken === 'function' && A.getToken();
      if (!logged) return setTimeout(wait, 500);
      setTimeout(() => openFromUrl(href), 800); // de man hinh mac dinh mo xong truoc
    };
    wait();
  });
})();
