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


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        global _APP
        from workers import asgi
        if _APP is None:
            _APP = _build_app()
        return await asgi.fetch(_APP, request, self.env, self.ctx)
