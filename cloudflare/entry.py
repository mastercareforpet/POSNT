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


def _write_bundled_files():
    """Chep templates/ va cac file can doc bang open() vao bo nho (MEMFS) cua Pyodide."""
    import cf_files
    for rel, content in cf_files.FILES.items():
        path = os.path.join(_WORKDIR, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)


def _patch_no_threads():
    """Workers khong co thread: endpoint `def` chay thang, boc trong transaction cua Durable Object."""
    import anyio.to_thread

    import do_db

    async def run_sync(func, *args, abandon_on_cancel=False, cancellable=None, limiter=None):
        return do_db.run_in_transaction(func, *args)

    anyio.to_thread.run_sync = run_sync


def _patch_sync_http_guard():
    """httpx dong bo khong chay duoc trong transactionSync -> bao do_db chay lai ngoai transaction."""
    import httpx

    import do_db

    orig_send = httpx.Client.send

    def send(self, *args, **kwargs):
        do_db.guard_network()
        return orig_send(self, *args, **kwargs)

    httpx.Client.send = send


def _boot(env):
    if _BOOTED["app"] is not None:
        return _BOOTED["app"]
    os.environ["POS_DB_BACKEND"] = "do"
    os.environ["POS_RUNTIME"] = "cloudflare"
    os.environ["POS_DISABLE_BACKGROUND"] = "1"
    os.environ["POS_DB_PATH"] = os.path.join(_WORKDIR, "data", "unused.db")
    for name in ("POS_JWT_SECRET", "POS_IMPORT_KEY"):
        val = _env_str(env, name)
        if val:
            os.environ[name] = val
    os.makedirs(_WORKDIR, exist_ok=True)
    _write_bundled_files()
    os.chdir(_WORKDIR)
    _patch_no_threads()
    _patch_sync_http_guard()
    import server  # noqa: PLC0415 - init_db() chay o day, tao/nang cap bang trong Durable Object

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
        app = _boot(self.env)
        return await asgi.fetch(app, request, self.env)


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        store = _env_str(self.env, "POS_STORE", "main") or "main"
        ns = self.env.POS
        stub = ns.get(ns.idFromName(store))
        return await stub.fetch(request.js_object)
