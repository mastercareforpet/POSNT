"""API quan tri chi dung khi chay tren Cloudflare (Durable Object).

- POST /api/cf-admin/import : nap du lieu tung bang (theo lo) tu file pos.db cu len Durable Object.
  Chi chu tiem (owner) duoc goi. Cong cu phia may: cloudflare/import_db.py
- GET  /api/cf-admin/stats  : dem so dong moi bang de doi chieu sau khi nap.
"""
import hmac
import os
from typing import Any, List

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


@router.post("/import")
def import_chunk(body: ImportChunk, user=Depends(_admin_auth)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (body.table,))
    if not cur.fetchone():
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
