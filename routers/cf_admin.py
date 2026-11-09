"""API quan tri chi dung khi chay tren Cloudflare (Durable Object).

- POST /api/cf-admin/import : nap du lieu tung bang (theo lo) tu file pos.db cu len Durable Object.
  Chi chu tiem (owner) duoc goi. Cong cu phia may: cloudflare/import_db.py
- GET  /api/cf-admin/stats  : dem so dong moi bang de doi chieu sau khi nap.
"""
import hmac
import os
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from database import get_db
from dependencies import get_optional_user

router = APIRouter(prefix="/api/cf-admin", tags=["Cloudflare admin"])


def _admin_auth(request: Request, user=Depends(get_optional_user)):
    """Cho phep: header X-Import-Key khop bien bi mat POS_IMPORT_KEY, HOAC chu tiem (owner) dang nhap.

    Luc nap du lieu, bang staff bi thay -> token nhan vien co the mat hieu luc giua chung,
    nen cong cu nap dung khoa rieng thay vi token.
    """
    key = os.environ.get("POS_IMPORT_KEY") or ""
    given = request.headers.get("x-import-key") or ""
    if key and len(key) >= 24 and given and hmac.compare_digest(key, given):
        return {"role": "owner", "via": "import_key"}
    if user and user.get("role") == "owner":
        return user
    if not user:
        raise HTTPException(status_code=401, detail="Chua dang nhap (hoac thieu khoa nhap du lieu)")
    raise HTTPException(status_code=403, detail="Can khoa nhap du lieu hoac tai khoan chu tiem")

_IDENT_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")


def _ident(name: str) -> str:
    if not name or not set(name) <= _IDENT_OK:
        raise HTTPException(status_code=400, detail=f"Ten khong hop le: {name!r}")
    return f'"{name}"'


class ImportChunk(BaseModel):
    table: str
    columns: List[str]
    rows: List[List[Any]]
    truncate: bool = False
    # Cau truc bang o DB nguon: tao bang/cot con thieu tren Cloudflare de KHONG mat du lieu
    # (vd bang KOC/HRM chi duoc tao luc mo tinh nang lan dau).
    create_sql: Optional[str] = None
    col_types: Optional[Dict[str, str]] = None


def _ensure_table_and_columns(cur, body: "ImportChunk"):
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (body.table,))
    if not cur.fetchone():
        sql = (body.create_sql or "").strip()
        if not sql.upper().startswith("CREATE TABLE"):
            return False
        sql = re.sub(r"^CREATE TABLE\s+(IF NOT EXISTS\s+)?", "CREATE TABLE IF NOT EXISTS ", sql, flags=re.I)
        cur.execute(sql)
    cur.execute(f"PRAGMA table_info({_ident(body.table)})")
    have = {r["name"] for r in cur.fetchall()}
    for col, typ in (body.col_types or {}).items():
        if col not in have:
            typ = typ if re.fullmatch(r"[A-Za-z ()0-9,]*", typ or "") else ""
            cur.execute(f"ALTER TABLE {_ident(body.table)} ADD COLUMN {_ident(col)} {typ}".rstrip())
    return True


@router.post("/import")
def import_chunk(body: ImportChunk, user=Depends(_admin_auth)):
    conn = get_db()
    cur = conn.cursor()
    if not _ensure_table_and_columns(cur, body):
        return {"table": body.table, "skipped": "bang khong ton tai tren Cloudflare"}
    cur.execute(f"PRAGMA table_info({_ident(body.table)})")
    target_cols = {r["name"] for r in cur.fetchall()}
    keep = [i for i, c in enumerate(body.columns) if c in target_cols]
    cols = [body.columns[i] for i in keep]
    dropped = [c for c in body.columns if c not in target_cols]
    if not cols:
        return {"table": body.table, "skipped": "khong co cot chung"}
    # FK kiem tra cuoi transaction -> nap duoc bang con truoc bang cha trong cung lo
    cur.execute("PRAGMA defer_foreign_keys = ON")
    if body.truncate:
        cur.execute(f"DELETE FROM {_ident(body.table)}")
    sql = (f"INSERT OR REPLACE INTO {_ident(body.table)} ({', '.join(_ident(c) for c in cols)}) "
           f"VALUES ({', '.join('?' for _ in cols)})")
    for row in body.rows:
        cur.execute(sql, [row[i] for i in keep])
    return {"table": body.table, "inserted": len(body.rows), "dropped_columns": dropped}


@router.get("/selftest")
async def selftest(user=Depends(_admin_auth)):
    """Kiem tra nhanh moi truong Cloudflare: goi mang kieu async (httpx) va kieu dong bo (urllib)."""
    import time
    out = {}
    t = time.time()
    try:
        import httpx
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get("https://www.cloudflare.com/cdn-cgi/trace")
        out["httpx_async"] = f"OK {r.status_code} ({time.time() - t:.2f}s)"
    except Exception as e:  # noqa: BLE001
        out["httpx_async"] = f"LOI {type(e).__name__}: {e}"
    t = time.time()
    try:
        import urllib.request
        with urllib.request.urlopen("https://www.cloudflare.com/cdn-cgi/trace", timeout=15) as resp:
            out["urllib_sync"] = f"OK {resp.status} ({time.time() - t:.2f}s)"
    except Exception as e:  # noqa: BLE001
        out["urllib_sync"] = f"LOI {type(e).__name__}: {e}"
    try:
        import httpx
        with httpx.Client(timeout=15) as client:
            r = client.get("https://www.cloudflare.com/cdn-cgi/trace")
        out["httpx_sync"] = f"OK {r.status_code}"
    except Exception as e:  # noqa: BLE001
        out["httpx_sync"] = f"LOI {type(e).__name__}: {e}"
    return out


@router.get("/selftest-sync")
def selftest_sync(user=Depends(_admin_auth)):
    """Endpoint `def` (chay trong transaction cua Durable Object): ghi DB + goi mang dong bo bang httpx."""
    import httpx
    conn = get_db()
    cur = conn.cursor()
    cur.execute("CREATE TABLE IF NOT EXISTS pos_cf_selftest (id INTEGER PRIMARY KEY AUTOINCREMENT, note TEXT)")
    cur.execute("INSERT INTO pos_cf_selftest (note) VALUES ('truoc khi goi mang')")
    try:
        r = httpx.get("https://www.cloudflare.com/cdn-cgi/trace", timeout=15)
        net = f"OK {r.status_code}"
    except Exception as e:  # noqa: BLE001
        net = f"LOI {type(e).__name__}: {e}"
    cur.execute("INSERT INTO pos_cf_selftest (note) VALUES ('sau khi goi mang')")
    cur.execute("SELECT COUNT(*) FROM pos_cf_selftest")
    return {"httpx_sync_trong_transaction": net, "so_dong": cur.fetchone()[0]}


@router.get("/stats")
def stats(user=Depends(_admin_auth)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '_cf_%' ORDER BY name")
    out = {}
    for (name,) in [tuple(r) for r in cur.fetchall()]:
        cur.execute(f"SELECT COUNT(*) FROM {_ident(name)}")
        out[name] = cur.fetchone()[0]
    return out
