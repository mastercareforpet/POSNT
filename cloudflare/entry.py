"""Diem vao Cloudflare cho POS.

- Worker `Default`: nhan moi request (file tinh /static/* do Workers Assets tra truc tiep),
  chuyen tiep vao 1 Durable Object duy nhat cua tiem (`POS_STORE`).
- Durable Object `PosStore`: chay nguyen app FastAPI (server.py) voi database SQLite
  dong bo cua chinh no (ctx.storage.sql) qua adapter do_db.py.
"""
import os

from workers import DurableObject, WorkerEntrypoint

_BOOTED = {"app": None}
_WORKDIR = "/tmp/pos"


def _env_str(env, name, default=""):
    try:
        v = getattr(env, name)
    except Exception:  # noqa: BLE001
        return default
    if v is None:
        return default
    try:
        from pyodide.ffi import JsProxy  # type: ignore
        if isinstance(v, JsProxy):
            return default
    except ImportError:
        pass
    return str(v)


_ASSET_TEMPLATES = ["index.html", "pos.html", "pos_mobile.html"]


async def _load_templates_from_assets(env):
    """Tai templates/*.html tu Workers Assets (/_tpl/) vao bo nho - giu goi code duoi 3 MB."""
    for name in _ASSET_TEMPLATES:
        path = os.path.join(_WORKDIR, "templates", name)
        if os.path.exists(path):
            continue
        resp = await env.ASSETS.fetch(f"https://assets.local/_tpl/{name}")
        if int(resp.status) != 200:
            continue
        text = await resp.text()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(text))


def _write_bundled_files():
    """Chep templates/ va cac file can doc bang open() vao bo nho (MEMFS) cua Pyodide."""
    import cf_files
    # Giu mtime co dinh theo ban build: neu khong, moi lan Durable Object khoi dong lai thi
    # ma cache-busting (?v=) cua JS doi -> trinh duyet phai tai lai toan bo JS (rat cham).
    build_mtime = getattr(cf_files, "BUILD_MTIME", 0)
    for rel, content in cf_files.FILES.items():
        path = os.path.join(_WORKDIR, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        if build_mtime:
            os.utime(path, (build_mtime, build_mtime))


def _patch_no_threads():
    """Workers khong co thread: endpoint `def` chay thang, boc trong transaction cua Durable Object."""
    import do_db

    do_db.install_fastapi_transaction_patch()


def _patch_sync_http_guard():
    """httpx dong bo khong chay duoc trong transactionSync -> bao do_db chay lai ngoai transaction."""
    import httpx

    import do_db

    orig_send = httpx.Client.send

    def send(self, *args, **kwargs):
        do_db.guard_network()
        return orig_send(self, *args, **kwargs)

    httpx.Client.send = send


# Doi ten co (v3, 2026-11-11 dat lai admin sau khi nap du lieu that) khi muon ap lai mat khau ban dau moi tu secrets-*.txt
_PW_FLAG = "admin_initial_pw_applied_v3"


def _apply_initial_admin_password_once():
    """Dat mat khau admin = POS_ADMIN_INITIAL_PASSWORD dung 1 lan cho moi tiem.

    Ban dau entry.py quen chuyen bien nay vao app -> admin nhan mat khau ngau nhien, khong ai biet.
    Danh dau trong bang rieng pos_cf_meta (cong cu nap du lieu khong dong toi) de sau khi nap du lieu
    that hoac anh doi mat khau thi khong bi ghi de lai.
    """
    pw = os.environ.get("POS_ADMIN_INITIAL_PASSWORD") or ""
    print(f"[pos-boot] initial admin pw present={bool(pw)} len={len(pw)}")
    if not pw:
        return
    import do_db
    from passlib.context import CryptContext

    def _apply():
        conn = do_db.connect()
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS pos_cf_meta (key TEXT PRIMARY KEY, value TEXT)")
        cur.execute("SELECT value FROM pos_cf_meta WHERE key=?", (_PW_FLAG,))
        if cur.fetchone():
            print("[pos-boot] admin pw already applied, skip")
            return
        ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
        pw_hash = ctx.hash(pw)
        cur.execute("UPDATE staff SET password_hash=?, is_active=1 WHERE username='admin'", (pw_hash,))
        # Go khoa tam do cac lan dang nhap sai truoc do
        cur.execute("DELETE FROM login_attempts WHERE username='admin' AND success=0")
        cur.execute("SELECT password_hash, is_active FROM staff WHERE username='admin'")
        rows = cur.fetchall()
        ok = [bool(r[1]) and ctx.verify(pw, r[0]) for r in rows]
        print(f"[pos-boot] admin rows={len(rows)} verify={ok}")
        cur.execute("INSERT INTO pos_cf_meta (key, value) VALUES (?, '1')", (_PW_FLAG,))

    do_db.run_in_transaction(_apply)


def _boot(env):
    if _BOOTED["app"] is not None:
        return _BOOTED["app"]
    os.environ["POS_DB_BACKEND"] = "do"
    os.environ["POS_RUNTIME"] = "cloudflare"
    os.environ["POS_DISABLE_BACKGROUND"] = "1"
    os.environ["POS_DB_PATH"] = os.path.join(_WORKDIR, "data", "unused.db")
    for name in ("POS_JWT_SECRET", "POS_IMPORT_KEY", "POS_ADMIN_INITIAL_PASSWORD",
                 "POS_VAPID_PRIVATE_KEY", "POS_VAPID_PUBLIC_KEY", "POS_VAPID_SUBJECT"):
        val = _env_str(env, name)
        if val:
            os.environ[name] = val
    os.makedirs(_WORKDIR, exist_ok=True)
    _write_bundled_files()
    os.chdir(_WORKDIR)
    _patch_no_threads()
    _patch_sync_http_guard()
    import server  # noqa: PLC0415 - init_db() chay o day, tao/nang cap bang trong Durable Object

    _apply_initial_admin_password_once()
    _BOOTED["app"] = server.app
    return server.app


class PosStore(DurableObject):
    def __init__(self, ctx, env):
        super().__init__(ctx, env)
        self.ctx = ctx
        self.env = env

    async def fetch(self, request):
        import do_db
        from workers import asgi

        do_db.bind_storage(self.ctx.storage)
        if _BOOTED["app"] is None:
            await _load_templates_from_assets(self.env)
        app = _boot(self.env)
        return await asgi.fetch(app, request, self.env)


class Default(WorkerEntrypoint):
    def _stub(self):
        store = _env_str(self.env, "POS_STORE", "main") or "main"
        ns = self.env.POS
        return ns.get(ns.idFromName(store))

    async def fetch(self, request):
        return await self._stub().fetch(request.js_object)

    async def scheduled(self, controller, *args):
        """Cron (wrangler.toml [triggers]): goi /api/ping de Durable Object luon "am" trong gio ban hang.

        Neu de nguoi (vai phut khong ai dung), Cloudflare tat app -> nguoi mo dau tien phai cho
        Python + FastAPI khoi dong lai 7-11 giay. Ping moi phut giu app san sang (~0,5 s).
        """
        try:
            resp = await self._stub().fetch("https://keepwarm.internal/api/ping")
            await resp.text()  # doc het body, neu khong Durable Object bao loi stream bi dong
            print(f"[pos-keepwarm] ping {int(resp.status)}")
        except Exception as e:  # noqa: BLE001 - cron loi khong anh huong ban hang
            print(f"[pos-keepwarm] ping loi: {e}")
