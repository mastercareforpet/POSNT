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


# ---------------------------------------------------------------------------
# Va du lieu mot-lan (one-off data fix): don_oem_id=11 (OEM-20261107-001),
# contact_id=8 (T&D Diamond) - xem brainstorming 2026-11-26.
#
# Bug goc: tra no gop qua POST /api/cashflow-debts/pay-supplier khong luu
# ref_id ve dung don khi gop nhieu don/don OEM -> xoa phieu chi chi hoan tien
# vao contacts.initial_debt_company (no "ma", khong gan don) thay vi hoan
# dung vao oem_orders.remaining_payment cua don that. Dan den modal chi tiet
# don hien thap hon thuc te, con tong no NCC thi dung (vi cong ca 2 nguon).
#
# Fix nay CHI doi lai dung cho 1 NCC/1 don anh da xac nhan (tien 45.675.000d
# chua tung chuyen thuc, chi la phieu tao nham roi xoa):
#   - oem_orders#11.deposit_amount   65.535.000 -> 19.860.000
#   - oem_orders#11.remaining_payment 64.965.000 -> 110.640.000
#   - contacts#8.initial_debt_company 45.675.000 -> 0
# Tong no NCC (debt/total_debt) KHONG doi (van 110.640.000d) - chi don dung
# cho, khong tao/mat tien.
# ---------------------------------------------------------------------------

_FIX_TD_DIAMOND_ORDER_ID = 11
_FIX_TD_DIAMOND_CONTACT_ID = 8
_FIX_TD_DIAMOND_EXPECTED = {
    "order_deposit_amount": 65535000.0,
    "order_remaining_payment": 64965000.0,
    "order_total_final_amount": 130500000.0,
    "contact_initial_debt_company": 45675000.0,
}
_FIX_TD_DIAMOND_TARGET = {
    "order_deposit_amount": 19860000.0,
    "order_remaining_payment": 110640000.0,
    "contact_initial_debt_company": 0.0,
}
_FIX_TD_DIAMOND_SETTINGS_KEY = "fix_td_diamond_oem11_applied_at"


def _read_td_diamond_state(cur) -> Dict[str, Any]:
    cur.execute(
        "SELECT deposit_amount, remaining_payment, total_final_amount, payment_status, partner_id, code "
        "FROM oem_orders WHERE id = ?",
        (_FIX_TD_DIAMOND_ORDER_ID,),
    )
    order = cur.fetchone()
    cur.execute(
        "SELECT name, initial_debt_company, debt FROM contacts WHERE id = ?",
        (_FIX_TD_DIAMOND_CONTACT_ID,),
    )
    contact = cur.fetchone()
    cur.execute(
        "SELECT value FROM settings WHERE key = ?",
        (_FIX_TD_DIAMOND_SETTINGS_KEY,),
    )
    applied = cur.fetchone()
    return {
        "order": dict(order) if order else None,
        "contact": dict(contact) if contact else None,
        "already_applied_at": applied[0] if applied else None,
    }


@router.get("/fix-td-diamond-debt")
def preview_fix_td_diamond_debt(user=Depends(_admin_auth)):
    """Xem truoc (khong ghi gi) truoc khi goi POST de ap dung fix."""
    conn = get_db()
    cur = conn.cursor()
    state = _read_td_diamond_state(cur)
    conn.close()

    order = state["order"]
    contact = state["contact"]
    if not order or not contact:
        return {"status": "error", "detail": "Khong tim thay don OEM#11 hoac NCC#8 - du lieu da thay doi, dung lai fix nay."}
    if order.get("partner_id") != _FIX_TD_DIAMOND_CONTACT_ID or order.get("code") != "OEM-20261107-001":
        return {"status": "error", "detail": f"Don #{_FIX_TD_DIAMOND_ORDER_ID} khong con khop (code/partner_id da doi) - dung lai fix nay."}

    matches_expected = (
        abs(float(order["deposit_amount"] or 0) - _FIX_TD_DIAMOND_EXPECTED["order_deposit_amount"]) < 1.0
        and abs(float(order["remaining_payment"] or 0) - _FIX_TD_DIAMOND_EXPECTED["order_remaining_payment"]) < 1.0
        and abs(float(contact["initial_debt_company"] or 0) - _FIX_TD_DIAMOND_EXPECTED["contact_initial_debt_company"]) < 1.0
    )
    return {
        "status": "ok",
        "current": state,
        "matches_expected_before_state": matches_expected,
        "will_apply": _FIX_TD_DIAMOND_TARGET,
        "note": "Goi POST cung duong dan nay de ap dung. Chi chay duoc 1 lan (settings key khoa lai sau khi ap dung).",
    }


@router.post("/fix-td-diamond-debt")
def apply_fix_td_diamond_debt(user=Depends(_admin_auth)):
    conn = get_db()
    cur = conn.cursor()
    try:
        state = _read_td_diamond_state(cur)
        if state["already_applied_at"]:
            raise HTTPException(
                status_code=409,
                detail=f"Fix nay da duoc ap dung luc {state['already_applied_at']} - khong chay lai lan 2.",
            )

        order = state["order"]
        contact = state["contact"]
        if not order or not contact:
            raise HTTPException(status_code=404, detail="Khong tim thay don OEM#11 hoac NCC#8 - du lieu da thay doi, dung lai fix nay.")
        if order.get("partner_id") != _FIX_TD_DIAMOND_CONTACT_ID or order.get("code") != "OEM-20261107-001":
            raise HTTPException(status_code=409, detail=f"Don #{_FIX_TD_DIAMOND_ORDER_ID} khong con khop (code/partner_id da doi) - dung lai fix nay.")

        cur_deposit = float(order["deposit_amount"] or 0)
        cur_remaining = float(order["remaining_payment"] or 0)
        cur_init_company = float(contact["initial_debt_company"] or 0)

        if (
            abs(cur_deposit - _FIX_TD_DIAMOND_EXPECTED["order_deposit_amount"]) > 1.0
            or abs(cur_remaining - _FIX_TD_DIAMOND_EXPECTED["order_remaining_payment"]) > 1.0
            or abs(cur_init_company - _FIX_TD_DIAMOND_EXPECTED["contact_initial_debt_company"]) > 1.0
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Du lieu hien tai khong con khop voi trang thai da ghi nhan luc phan tich bug "
                    f"(deposit={cur_deposit}, remaining={cur_remaining}, initial_debt_company={cur_init_company}). "
                    "Co the ai da sua truoc roi - dung lai, kiem tra thu cong."
                ),
            )

        new_deposit = _FIX_TD_DIAMOND_TARGET["order_deposit_amount"]
        new_remaining = _FIX_TD_DIAMOND_TARGET["order_remaining_payment"]
        new_init_company = _FIX_TD_DIAMOND_TARGET["contact_initial_debt_company"]

        # Bao toan tong: deposit+remaining phai bang total_final_amount cua don (khong tao/mat tien)
        total_final = float(order.get("total_final_amount") or 0)
        if abs((new_deposit + new_remaining) - total_final) > 1.0:
            raise HTTPException(
                status_code=500,
                detail=f"Kiem tra bao toan tong that bai: {new_deposit}+{new_remaining} != {total_final} - huy fix.",
            )

        payment_status = "PAID" if new_remaining <= 0 else "PARTIAL"
        cur.execute(
            "UPDATE oem_orders SET deposit_amount = ?, remaining_payment = ?, payment_status = ? WHERE id = ?",
            (new_deposit, new_remaining, payment_status, _FIX_TD_DIAMOND_ORDER_ID),
        )
        cur.execute(
            "UPDATE contacts SET initial_debt_company = ? WHERE id = ?",
            (new_init_company, _FIX_TD_DIAMOND_CONTACT_ID),
        )
        # contacts.debt (tong no) KHONG doi vi tong khong thay doi, chi doi cach phan bo
        # giua don va no dau ky. Doc lai de xac nhan.
        cur.execute(
            "SELECT id, initial_debt_company, initial_debt_personal, debt FROM contacts WHERE id = ?",
            (_FIX_TD_DIAMOND_CONTACT_ID,),
        )
        contact_after = dict(cur.fetchone())
        cur.execute(
            "SELECT id, deposit_amount, remaining_payment, total_final_amount, payment_status FROM oem_orders WHERE id = ?",
            (_FIX_TD_DIAMOND_ORDER_ID,),
        )
        order_after = dict(cur.fetchone())

        from datetime import datetime as _dt
        applied_at = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_FIX_TD_DIAMOND_SETTINGS_KEY, applied_at),
        )

        conn.commit()
        return {
            "status": "ok",
            "applied_at": applied_at,
            "order_after": order_after,
            "contact_after": contact_after,
            "message": "Da va xong: don OEM-20261107-001 va NCC T&D Diamond cap nhat dung cong no thuc te.",
        }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()
