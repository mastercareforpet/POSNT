"""Ban chay thu: FastAPI tren Cloudflare Python Workers + D1 + cac thu vien cua POS.

FastAPI/pydantic duoc nap luc co request dau tien (khong nap o top-level) vi
Workers chan goi so ngau nhien (entropy) trong luc khoi dong module.
"""
import io
import traceback

from workers import WorkerEntrypoint

_APP = None


def _try(name, fn):
    try:
        return {"lib": name, "ok": True, "detail": fn()}
    except Exception as e:  # noqa: BLE001
        return {"lib": name, "ok": False, "detail": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-600:]}


def _bcrypt():
    from passlib.context import CryptContext
    ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
    h = ctx.hash("admin123")
    return f"hash ok, verify={ctx.verify('admin123', h)}"


def _jwt():
    import jwt
    t = jwt.encode({"sub": "1"}, "secret", algorithm="HS256")
    return jwt.decode(t, "secret", algorithms=["HS256"])


def _openpyxl():
    from openpyxl import Workbook, load_workbook
    wb = Workbook()
    wb.active.append(["Ma", "Ten", "Gia"])
    wb.active.append(["SP01", "Thuc an meo", 120000])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return f"xlsx {len(buf.getvalue())} bytes, doc lai A2={load_workbook(buf).active['A2'].value}"


def _pillow():
    from PIL import Image
    img = Image.new("RGB", (64, 64), "red")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return f"png {len(buf.getvalue())} bytes"


def _qrcode():
    import qrcode
    img = qrcode.make("https://example.com/pay")
    buf = io.BytesIO()
    img.save(buf)
    return f"qr png {len(buf.getvalue())} bytes"


async def _d1_all(db, sql, *params):
    stmt = db.prepare(sql)
    if params:
        stmt = stmt.bind(*params)
    res = await stmt.all()
    rows = res.results
    if rows is None:
        return []
    return rows.to_py() if hasattr(rows, "to_py") else list(rows)


def _build_app():
    from fastapi import FastAPI, Request

    app = FastAPI()

    @app.get("/")
    async def root():
        return {"ok": True, "app": "pos-workers-spike"}

    @app.get("/libs")
    async def libs():
        return [
            _try("passlib+bcrypt", _bcrypt),
            _try("pyjwt", _jwt),
            _try("openpyxl", _openpyxl),
            _try("pillow", _pillow),
            _try("qrcode", _qrcode),
        ]

    @app.get("/d1")
    async def d1(request: Request):
        db = request.scope["env"].DB
        await db.exec("CREATE TABLE IF NOT EXISTS products (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT, name TEXT, stock REAL)")
        await db.exec("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY, note TEXT)")
        await db.prepare("INSERT INTO products (code, name, stock) VALUES (?, ?, ?)").bind("SP01", "Thuc an meo", 10).run()
        # batch: tru kho + ghi log trong 1 giao dich (all-or-nothing)
        await db.batch([
            db.prepare("UPDATE products SET stock = stock - ? WHERE code = ?").bind(2, "SP01"),
            db.prepare("INSERT INTO logs (note) VALUES (?)").bind("ban 2 SP01"),
        ])
        before = await _d1_all(db, "SELECT stock FROM products WHERE code = ? ORDER BY id DESC LIMIT 1", "SP01")
        rollback_ok = False
        try:
            await db.batch([
                db.prepare("UPDATE products SET stock = stock - 1 WHERE code = 'SP01'"),
                db.prepare("INSERT INTO bang_khong_ton_tai VALUES (1)"),
            ])
        except Exception:  # noqa: BLE001
            rollback_ok = True
        after = await _d1_all(db, "SELECT stock FROM products WHERE code = ? ORDER BY id DESC LIMIT 1", "SP01")
        return {
            "ton_kho_sau_ban": before,
            "ton_kho_sau_batch_loi": after,
            "batch_loi_bao_loi": rollback_ok,
            "batch_loi_da_hoan_tac": before == after,
        }

    return app


_DO_APP = None


def _patch_no_threads():
    """Workers khong co thread: cho endpoint `def` chay thang tren event loop."""
    import anyio.to_thread

    async def run_sync(func, *args, abandon_on_cancel=False, cancellable=None, limiter=None):
        return func(*args)

    anyio.to_thread.run_sync = run_sync


def _build_do_app():
    """App chay BEN TRONG Durable Object: endpoint `def` dong bo + SQL dong bo."""
    _patch_no_threads()
    from fastapi import FastAPI, HTTPException

    app = FastAPI()
    state = {"sql": None, "storage": None}

    def rows(cur):
        arr = cur.toArray()
        arr = arr.to_py() if hasattr(arr, "to_py") else list(arr)
        return [r.to_py() if hasattr(r, "to_py") else (dict(r) if not isinstance(r, dict) else r) for r in arr]

    @app.get("/do/setup")
    def setup():
        sql = state["sql"]
        sql.exec("CREATE TABLE IF NOT EXISTS products (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT, stock REAL)")
        sql.exec("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY AUTOINCREMENT, note TEXT)")
        sql.exec("INSERT INTO products (code, stock) VALUES (?, ?)", "SP01", 10)
        last = rows(sql.exec("SELECT last_insert_rowid() AS id"))[0]["id"]
        return {"last_insert_rowid": last, "products": rows(sql.exec("SELECT * FROM products"))}

    @app.post("/do/sell")
    def sell(fail: int = 0):
        sql = state["sql"]
        storage = state["storage"]

        def tx():
            sql.exec("UPDATE products SET stock = stock - 2 WHERE code = 'SP01'")
            sql.exec("INSERT INTO logs (note) VALUES (?)", "ban 2")
            if fail:
                raise ValueError("loi gia lap giua chung")
            return "ok"

        from pyodide.ffi import create_proxy
        try:
            res = storage.transactionSync(create_proxy(tx))
        except Exception as e:  # noqa: BLE001
            res = f"rollback: {e}"
        return {"result": res, "products": rows(sql.exec("SELECT code, stock FROM products")),
                "logs": rows(sql.exec("SELECT COUNT(*) AS n FROM logs"))[0]["n"]}

    @app.get("/do/pragma")
    def pragma():
        out = {}
        for p in ["PRAGMA foreign_keys = ON", "PRAGMA journal_mode = WAL", "PRAGMA busy_timeout = 30000",
                  "PRAGMA table_info(products)", "PRAGMA index_list(products)"]:
            try:
                out[p] = rows(state["sql"].exec(p))
            except Exception as e:  # noqa: BLE001
                out[p] = f"ERR {e}"
        return out

    @app.get("/do/err")
    def err():
        raise HTTPException(status_code=400, detail="loi nghiep vu")

    return app, state


try:
    from workers import DurableObject
except ImportError:  # pragma: no cover
    DurableObject = object


class PosStore(DurableObject):
    def __init__(self, ctx, env):
        super().__init__(ctx, env)
        self.ctx = ctx
        self.env = env

    async def fetch(self, request):
        global _DO_APP
        from workers import asgi
        if _DO_APP is None:
            _DO_APP = _build_do_app()
        app, state = _DO_APP
        state["sql"] = self.ctx.storage.sql
        state["storage"] = self.ctx.storage
        return await asgi.fetch(app, request, self.env)


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        global _APP
        from workers import asgi
        if "/do/" in request.url:
            stub = self.env.POS.get(self.env.POS.idFromName("mcare"))
            return await stub.fetch(request.js_object)
        if _APP is None:
            _APP = _build_app()
        return await asgi.fetch(_APP, request, self.env, self.ctx)
