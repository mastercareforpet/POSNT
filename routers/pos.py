from fastapi import APIRouter, HTTPException, Depends, UploadFile, File
import datetime
import os
import time
from database import get_db, archive_code, is_code_archived, generate_document_code
from schemas import OrderCreate, OrderUpdate, ReturnItemSchema, ExchangeItemSchema, CreateReturnRequest
from logger_config import get_module_logger
from routers.cashbook import generate_cashbook_code
from dependencies import get_current_user, get_optional_user, require_role, require_permission, resolve_payment_account, METHOD_ACCOUNT_TYPES
from pydantic import BaseModel
from typing import Optional, List

class BulkUpdateStaffReq(BaseModel):
    order_codes: List[str]
    new_staff_id: int

logger = get_module_logger("pos")

router = APIRouter(tags=["POS & Orders"])

@router.get("/api/pos/draft")
def get_draft(current: Optional[dict] = Depends(get_optional_user)):
    """Khôi phục hóa đơn đang gõ dở của nhân viên hiện tại (chống mất khi tắt máy/mất điện)."""
    if not current:
        return None
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT data, updated_at FROM draft_orders WHERE staff_id=?", (current["id"],))
    row = cur.fetchone()
    conn.close()
    if not row:
        return None
    return {"data": row["data"], "updated_at": row["updated_at"]}


@router.post("/api/pos/draft")
def save_draft(body: dict, current: Optional[dict] = Depends(get_optional_user)):
    """Lưu snapshot hóa đơn đang gõ dở — client gọi định kỳ (debounce ~3-5s)."""
    if not current or os.environ.get("CF_D1_DATABASE_ID") or os.environ.get("CF_D1_WORKER_URL"):
        return {"message": "skipped"}
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO draft_orders (staff_id, data, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(staff_id) DO UPDATE SET data=excluded.data, updated_at=CURRENT_TIMESTAMP",
            (current["id"], body.get("data", ""))
        )
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()
    return {"message": "saved"}


@router.delete("/api/pos/draft")
def clear_draft(current: Optional[dict] = Depends(get_optional_user)):
    """Xóa draft sau khi thanh toán xong hoặc dọn tay — tránh khôi phục hóa đơn đã bán."""
    if not current or os.environ.get("CF_D1_DATABASE_ID") or os.environ.get("CF_D1_WORKER_URL"):
        return {"message": "skipped"}
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM draft_orders WHERE staff_id=?", (current["id"],))
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()
    return {"message": "cleared"}


def _clean_kv_phone(val) -> str:
    import re
    s = re.sub(r"[\s\.\-\(\)_/,]+", "", str(val or "").strip())
    if s.endswith(".0"):
        s = s[:-2]
    if s.startswith("+84"):
        s = "0" + s[3:]
    elif s.startswith("84") and len(s) >= 11:
        s = "0" + s[2:]
    elif len(s) == 9 and s[0] in "35789":
        s = "0" + s
    # Nếu ghép 2 SĐT liền nhau (vd 20 chữ số 03331748530775899853) thì lấy 10 số đầu hợp lệ
    if len(s) >= 19 and s[0] == "0":
        s = s[:10]
    if len(s) < 6 or set(s) == {"0"}:
        return ""
    return s


@router.post("/api/orders/import-excel")
async def import_orders_excel(file: UploadFile = File(...)):
    """
    Import lịch sử hóa đơn từ:
    1) File chuẩn KiotViet "Xuất chi tiết hóa đơn" (1 Sheet phẳng 64 cột: lặp Mã hóa đơn theo từng dòng món)
    2) File Excel 2 Sheet (Sheet Invoices + Sheet Order_Details)
    Nguyên tắc an toàn tuyệt đối:
    - Chỉ lưu lịch sử tra cứu & đối soát (orders + order_items + order_payments).
    - KHÔNG trừ lại tồn kho hiện tại (products.quantity).
    - KHÔNG sinh phiếu thu/chi vào Sổ quỹ (cashbook) hay cộng số dư tài khoản.
    - KHÔNG cộng chồng công nợ vào contacts.debt đã chốt.
    - KHÔNG tự tạo sản phẩm rác làm bẩn danh mục chuẩn (khớp Mã hàng -> Tên hàng + ĐVT quy đổi item_units -> nếu vẫn không có thì gắn product_id=NULL và ghi chú vào đơn).
    """
    import openpyxl, io, re
    from datetime import datetime, date

    content = await file.read()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"File Excel không hợp lệ: {str(e)}")

    sheet_names = wb.sheetnames
    ws0 = wb[sheet_names[0]]
    rows0 = list(ws0.iter_rows(values_only=True))
    if len(rows0) <= 1:
        raise HTTPException(status_code=400, detail="File Excel không có dữ liệu!")

    headers0 = [str(c or "").strip() for c in rows0[0]]
    headers0_lower = [h.lower() for h in headers0]

    def _find_col(candidates):
        for cand in candidates:
            cand_l = cand.lower()
            for idx, h in enumerate(headers0_lower):
                if h == cand_l:
                    return idx
        for cand in candidates:
            cand_l = cand.lower()
            for idx, h in enumerate(headers0_lower):
                if cand_l in h:
                    return idx
        return -1

    def _num(val, default=0.0):
        if val is None or val == "":
            return default
        if isinstance(val, (int, float)):
            return float(val)
        s = re.sub(r"[^\d\.\-]+", "", str(val).replace(",", ""))
        try:
            return float(s) if s else default
        except Exception:
            return default

    def _fmt_dt(val):
        if isinstance(val, datetime):
            return val.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(val, date):
            return val.strftime("%Y-%m-%d 00:00:00")
        s = str(val or "").strip()
        if not s:
            return None
        for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(s[:19], fmt)
                return dt.strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                pass
        return s[:19]

    is_kiotviet_flat = (
        _find_col(["Mã hóa đơn"]) >= 0
        and _find_col(["Mã hàng"]) >= 0
        and _find_col(["Thành tiền"]) >= 0
    )

    conn = get_db()
    cur = conn.cursor()
    try:
        # 1. Load danh bạ khách hàng (code & phone)
        cur.execute("SELECT id, UPPER(TRIM(code)) as ucode, phone FROM contacts WHERE type = 'customer'")
        cust_by_code = {}
        cust_by_phone = {}
        for r in cur.fetchall():
            if r["ucode"]:
                cust_by_code[r["ucode"]] = r["id"]
            p_clean = _clean_kv_phone(r["phone"])
            if p_clean:
                cust_by_phone[p_clean] = r["id"]

        # Map phân nhóm khách hàng từ tên Bảng giá KiotViet
        cur.execute("SELECT id, UPPER(TRIM(code)) as ucode, UPPER(TRIM(name)) as uname FROM customer_segments")
        seg_rows = cur.fetchall()
        seg_map = {}
        default_seg_id = 1
        for sr in seg_rows:
            seg_map[sr["ucode"]] = sr["id"]
            seg_map[sr["uname"]] = sr["id"]
            if sr["ucode"] == "LE":
                default_seg_id = sr["id"]

        def _resolve_segment_from_pricelist(pl_name: str) -> int:
            u = (pl_name or "").upper()
            if "DIAMOND" in u:
                return seg_map.get("DIAMOND", default_seg_id)
            if "GOLD" in u:
                return seg_map.get("GOLD", default_seg_id)
            if "TITAN" in u:
                return seg_map.get("TITAN", default_seg_id)
            if "NỘI BỘ" in u or "NOI BO" in u:
                return seg_map.get("NOI-BO", default_seg_id)
            if "ĐẠI LÝ" in u or "DAI LY" in u or "SỈ" in u:
                return seg_map.get("DL", default_seg_id)
            return default_seg_id

        # 2. Load danh mục sản phẩm chuẩn & đơn vị quy đổi (item_units) - dùng .upper() của Python để đồng nhất Unicode tiếng Việt
        cur.execute("SELECT id, code, name, unit FROM products")
        prod_by_code = {}
        prod_by_name = {}
        for r in cur.fetchall():
            ucode = str(r["code"] or "").strip().upper()
            uname = str(r["name"] or "").strip().upper()
            uunit = str(r["unit"] or "cái").strip()
            if ucode:
                prod_by_code[ucode] = (r["id"], uunit)
            if uname:
                prod_by_name[uname] = (r["id"], uunit)

        cur.execute("SELECT item_id, unit_name, ratio FROM item_units WHERE item_type = 'product'")
        unit_ratio_map = {}
        for r in cur.fetchall():
            uunit = str(r["unit_name"] or "").strip().upper()
            unit_ratio_map[(r["item_id"], uunit)] = float(r["ratio"] or 1.0)

        # Xóa các đơn mẫu HD-DEMO-% nếu còn tồn tại để tránh lẫn số liệu thật
        cur.execute("SELECT id FROM orders WHERE code LIKE 'HD-DEMO-%'")
        demo_ids = [r["id"] for r in cur.fetchall()]
        if demo_ids:
            q_marks = ",".join("?" * len(demo_ids))
            cur.execute(f"DELETE FROM order_return_items WHERE original_item_id IN (SELECT id FROM order_items WHERE order_id IN ({q_marks}))", demo_ids)
            cur.execute(f"DELETE FROM order_returns WHERE original_order_id IN ({q_marks}) OR exchange_order_id IN ({q_marks})", demo_ids + demo_ids)
            cur.execute(f"UPDATE hotel_bookings SET order_id = NULL WHERE order_id IN ({q_marks})", demo_ids)
            cur.execute(f"DELETE FROM order_items WHERE order_id IN ({q_marks})", demo_ids)
            cur.execute(f"DELETE FROM order_payments WHERE order_id IN ({q_marks})", demo_ids)
            cur.execute(f"DELETE FROM orders WHERE id IN ({q_marks})", demo_ids)

        orders_count = 0
        items_count = 0
        new_customers_count = 0
        unmatched_sku_notes = 0

        if is_kiotviet_flat:
            c_inv_code = _find_col(["Mã hóa đơn"])
            c_time = _find_col(["Thời gian", "Thời gian tạo", "Ngày tạo"])
            c_cust_code = _find_col(["Mã khách hàng"])
            c_cust_name = _find_col(["Tên khách hàng"])
            c_cust_phone = _find_col(["Điện thoại"])
            c_cust_addr = _find_col(["Địa chỉ (Khách hàng)", "Địa chỉ"])
            c_pricelist = _find_col(["Bảng giá"])
            c_seller = _find_col(["Người bán", "Người tạo"])
            c_channel = _find_col(["Kênh bán"])
            c_note = _find_col(["Ghi chú"])
            c_total = _find_col(["Tổng tiền hàng"])
            c_disc = _find_col(["Giảm giá hóa đơn"])
            c_surcharge = _find_col(["Thu khác", "Phí giao hàng"])
            c_final = _find_col(["Khách cần trả"])
            c_paid = _find_col(["Khách đã trả"])
            c_cash = _find_col(["Tiền mặt"])
            c_card = _find_col(["Thẻ"])
            c_wallet = _find_col(["Ví"])
            c_transfer = _find_col(["Chuyển khoản"])
            c_status = _find_col(["Trạng thái"])
            c_pcode = _find_col(["Mã hàng"])
            c_pname = _find_col(["Tên hàng"])
            c_punit = _find_col(["ĐVT"])
            c_pqty = _find_col(["Số lượng"])
            c_pprice = _find_col(["Đơn giá"])
            c_pdisc = _find_col(["Giảm giá"])
            c_psell = _find_col(["Giá bán"])
            c_psub = _find_col(["Thành tiền"])

            grouped_orders = {}
            for r in rows0[1:]:
                if not r or c_inv_code >= len(r):
                    continue
                inv_code = str(r[c_inv_code] or "").strip()
                if not inv_code:
                    continue
                st_raw = str(r[c_status] or "").strip().lower() if c_status >= 0 and c_status < len(r) else ""
                if "hủy" in st_raw or "cancelled" in st_raw:
                    continue

                if inv_code not in grouped_orders:
                    grouped_orders[inv_code] = {
                        "head": r,
                        "items": [],
                        "extra_ship": 0.0,
                        "unmatched_notes": []
                    }

                pcode = str(r[c_pcode] or "").strip().upper() if c_pcode >= 0 and c_pcode < len(r) else ""
                pname = str(r[c_pname] or "").strip() if c_pname >= 0 and c_pname < len(r) else ""
                punit = str(r[c_punit] or "").strip() if c_punit >= 0 and c_punit < len(r) else "cái"
                qty = _num(r[c_pqty] if c_pqty >= 0 and c_pqty < len(r) else 1, 1.0)
                unit_price = _num(r[c_psell] if c_psell >= 0 and c_psell < len(r) else (r[c_pprice] if c_pprice >= 0 else 0), 0.0)
                if unit_price <= 0 and c_pprice >= 0 and c_pprice < len(r):
                    orig_p = _num(r[c_pprice], 0.0)
                    disc_p = _num(r[c_pdisc] if c_pdisc >= 0 and c_pdisc < len(r) else 0, 0.0)
                    unit_price = max(0.0, orig_p - disc_p)
                subtotal = _num(r[c_psub] if c_psub >= 0 and c_psub < len(r) else (qty * unit_price), qty * unit_price)

                if pcode == "SHIP":
                    grouped_orders[inv_code]["extra_ship"] += subtotal
                    continue

                pid = None
                u_ratio = 1.0
                u_name = punit or "cái"
                if pcode and pcode in prod_by_code:
                    pid, base_unit = prod_by_code[pcode]
                    u_name = punit or base_unit
                    u_ratio = unit_ratio_map.get((pid, u_name.upper()), 1.0)
                elif pname and pname.upper() in prod_by_name:
                    pid, base_unit = prod_by_name[pname.upper()]
                    u_name = punit or base_unit
                    u_ratio = unit_ratio_map.get((pid, u_name.upper()), 1.0)
                else:
                    unmatched_sku_notes += 1
                    grouped_orders[inv_code]["unmatched_notes"].append(f"[{pcode or 'SP-CU'} {pname} x{qty:g}]")

                grouped_orders[inv_code]["items"].append({
                    "product_id": pid,
                    "quantity": qty,
                    "price": unit_price,
                    "subtotal": subtotal,
                    "unit_ratio": u_ratio,
                    "unit": u_name
                })

            for inv_code, odata in grouped_orders.items():
                hr = odata["head"]
                ccode = str(hr[c_cust_code] or "").strip().upper() if c_cust_code >= 0 and c_cust_code < len(hr) else ""
                cname = str(hr[c_cust_name] or "").strip() if c_cust_name >= 0 and c_cust_name < len(hr) else ""
                cphone = _clean_kv_phone(hr[c_cust_phone] if c_cust_phone >= 0 and c_cust_phone < len(hr) else "")
                caddr = str(hr[c_cust_addr] or "").strip() if c_cust_addr >= 0 and c_cust_addr < len(hr) else ""
                pl_name = str(hr[c_pricelist] or "").strip() if c_pricelist >= 0 and c_pricelist < len(hr) else ""

                cid = None
                if ccode and ccode in cust_by_code:
                    cid = cust_by_code[ccode]
                elif cphone and cphone in cust_by_phone:
                    cid = cust_by_phone[cphone]
                elif (ccode or cphone) and cname and cname.lower() != "khách lẻ":
                    seg_id = _resolve_segment_from_pricelist(pl_name)
                    cur.execute("""
                        INSERT INTO contacts (code, name, phone, address, type, segment_id, debt, points)
                        VALUES (?, ?, ?, ?, 'customer', ?, 0, 0)
                    """, (ccode or None, cname, cphone or "", caddr, seg_id))
                    cid = cur.lastrowid
                    new_customers_count += 1
                    if ccode:
                        cust_by_code[ccode] = cid
                    if cphone:
                        cust_by_phone[cphone] = cid

                items_sum = sum(it["subtotal"] for it in odata["items"])
                total = _num(hr[c_total] if c_total >= 0 and c_total < len(hr) else items_sum, items_sum)
                disc = _num(hr[c_disc] if c_disc >= 0 and c_disc < len(hr) else 0.0, 0.0)
                ship = _num(hr[c_surcharge] if c_surcharge >= 0 and c_surcharge < len(hr) else 0.0, 0.0) + odata["extra_ship"]
                final = _num(hr[c_final] if c_final >= 0 and c_final < len(hr) else max(0.0, total - disc + ship), max(0.0, total - disc + ship))
                paid = _num(hr[c_paid] if c_paid >= 0 and c_paid < len(hr) else final, final)
                debt = max(0.0, final - paid)

                cash_amt = _num(hr[c_cash] if c_cash >= 0 and c_cash < len(hr) else 0.0, 0.0)
                transfer_amt = _num(hr[c_transfer] if c_transfer >= 0 and c_transfer < len(hr) else 0.0, 0.0)
                card_amt = _num(hr[c_card] if c_card >= 0 and c_card < len(hr) else 0.0, 0.0)
                wallet_amt = _num(hr[c_wallet] if c_wallet >= 0 and c_wallet < len(hr) else 0.0, 0.0)

                note_parts = []
                raw_note = str(hr[c_note] or "").strip() if c_note >= 0 and c_note < len(hr) else ""
                if raw_note:
                    note_parts.append(raw_note)
                seller_str = str(hr[c_seller] or "").strip() if c_seller >= 0 and c_seller < len(hr) else ""
                if seller_str:
                    note_parts.append(f"Ca/NV: {seller_str}")
                if odata["unmatched_notes"]:
                    note_parts.append("SP cũ: " + ", ".join(odata["unmatched_notes"]))
                note_final = " | ".join(note_parts)

                c_at = _fmt_dt(hr[c_time]) if c_time >= 0 and c_time < len(hr) else None

                cur.execute("SELECT id FROM orders WHERE code = ?", (inv_code,))
                ex = cur.fetchone()
                if ex:
                    cur.execute("DELETE FROM order_items WHERE order_id = ?", (ex["id"],))
                    cur.execute("DELETE FROM order_payments WHERE order_id = ?", (ex["id"],))
                    cur.execute("DELETE FROM orders WHERE id = ?", (ex["id"],))

                cur.execute("""
                    INSERT INTO orders (
                        code, customer_id, staff_id, total_amount, discount, shipping_fee,
                        final_amount, paid_amount, debt_amount, spa_wallet_deduction,
                        note, status, created_at
                    )
                    VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, 'completed', COALESCE(?, datetime('now', 'localtime')))
                """, (inv_code, cid, total, disc, ship, final, paid, debt, wallet_amt, note_final, c_at))
                order_id = cur.lastrowid
                orders_count += 1

                for itm in odata["items"]:
                    if itm["product_id"] is None:
                        continue
                    cur.execute("""
                        INSERT INTO order_items (order_id, product_id, quantity, price, subtotal, unit_ratio, unit)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (order_id, itm["product_id"], itm["quantity"], itm["price"], itm["subtotal"], itm["unit_ratio"], itm["unit"]))
                    items_count += 1

                # Lưu phương thức thanh toán lịch sử vào order_payments (không chạm tới cashbook)
                pay_entries = []
                if cash_amt > 0:
                    pay_entries.append(("cash", cash_amt))
                if transfer_amt > 0:
                    pay_entries.append(("transfer", transfer_amt))
                if card_amt > 0:
                    pay_entries.append(("card", card_amt))
                if wallet_amt > 0:
                    pay_entries.append(("wallet", wallet_amt))
                if not pay_entries and paid > 0:
                    pay_entries.append(("cash", paid))

                for m_code, m_amt in pay_entries:
                    cur.execute("""
                        INSERT INTO order_payments (order_id, method, amount, created_at)
                        VALUES (?, ?, ?, COALESCE(?, datetime('now', 'localtime')))
                    """, (order_id, m_code, m_amt, c_at))
        else:
            # Định dạng 2: File Excel 2-Sheet (Invoices + Order_Details)
            inv_sheet_name = 'Invoices' if 'Invoices' in sheet_names else sheet_names[0]
            ws_inv = wb[inv_sheet_name]
            inv_rows = list(ws_inv.iter_rows(values_only=True))
            ws_items = wb['Order_Details'] if 'Order_Details' in sheet_names else (wb[sheet_names[1]] if len(sheet_names) > 1 else None)
            item_rows = list(ws_items.iter_rows(values_only=True)) if ws_items else []

            items_by_order = {}
            unmatched_by_order = {}
            if item_rows and len(item_rows) > 1:
                for r in item_rows[1:]:
                    if not r or len(r) < 3 or not r[1]:
                        continue
                    o_code = str(r[1]).strip()
                    p_code = str(r[2] or "").strip().upper()
                    qty = _num(r[3] if len(r) > 3 else 1, 1.0)
                    price = _num(r[4] if len(r) > 4 else 0, 0.0)
                    disc = _num(r[5] if len(r) > 5 else 0, 0.0)
                    if p_code == "SHIP":
                        continue
                    pid = prod_by_code.get(p_code, (None, "cái"))[0]
                    u_name = prod_by_code.get(p_code, (None, "cái"))[1]
                    if not pid:
                        unmatched_sku_notes += 1
                        unmatched_by_order.setdefault(o_code, []).append(f"[{p_code} x{qty:g}]")
                    items_by_order.setdefault(o_code, []).append({
                        "product_id": pid,
                        "quantity": qty,
                        "price": price,
                        "discount": disc,
                        "unit": u_name
                    })

            for r in inv_rows[1:]:
                if not r or not r[0]:
                    continue
                code = str(r[0]).strip()
                c_code = str(r[1] or "").strip().upper()
                cid = cust_by_code.get(c_code, None)
                total = _num(r[2] if len(r) > 2 else 0)
                disc = _num(r[3] if len(r) > 3 else 0)
                ship = _num(r[4] if len(r) > 4 else 0)
                final = _num(r[5] if len(r) > 5 else (total - disc + ship))
                paid = _num(r[6] if len(r) > 6 else final)
                debt = _num(r[7] if len(r) > 7 else max(0.0, final - paid))
                note = str(r[8] or "") if len(r) > 8 else ""
                if code in unmatched_by_order:
                    note = (note + " | SP cũ: " + ", ".join(unmatched_by_order[code])).strip(" |")
                status = str(r[9] or "completed") if len(r) > 9 else "completed"
                c_at = _fmt_dt(r[10]) if len(r) > 10 else None

                cur.execute("SELECT id FROM orders WHERE code = ?", (code,))
                ex = cur.fetchone()
                if ex:
                    cur.execute("DELETE FROM order_items WHERE order_id = ?", (ex["id"],))
                    cur.execute("DELETE FROM order_payments WHERE order_id = ?", (ex["id"],))
                    cur.execute("DELETE FROM orders WHERE id = ?", (ex["id"],))

                cur.execute("""
                    INSERT INTO orders (code, customer_id, staff_id, total_amount, discount, shipping_fee, final_amount, paid_amount, debt_amount, note, status, created_at)
                    VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now', 'localtime')))
                """, (code, cid, total, disc, ship, final, paid, debt, note, status, c_at))
                order_id = cur.lastrowid
                orders_count += 1

                for itm in items_by_order.get(code, []):
                    if itm["product_id"] is None:
                        continue
                    subtot = max(0.0, itm["quantity"] * itm["price"] - itm["discount"])
                    cur.execute("""
                        INSERT INTO order_items (order_id, product_id, quantity, price, subtotal, unit_ratio, unit)
                        VALUES (?, ?, ?, ?, ?, 1, ?)
                    """, (order_id, itm["product_id"], itm["quantity"], itm["price"], subtot, itm["unit"]))
                    items_count += 1

        conn.commit()
        return {
            "success": True,
            "message": (
                f"Đã nhập thành công {orders_count:,} hóa đơn và {items_count:,} dòng hàng hóa lịch sử! "
                f"(Bổ sung {new_customers_count} hồ sơ KH mới từ KiotViet; giữ nguyên 100% tồn kho, sổ quỹ & công nợ hiện tại)."
            ),
            "orders_imported": orders_count,
            "items_imported": items_count,
            "new_customers": new_customers_count,
            "unmatched_sku_notes": unmatched_sku_notes
        }
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Lỗi khi lưu hóa đơn: {str(e)}")
    finally:
        conn.close()

def _build_orders_filter_sql(
    query: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    payment_method: Optional[str] = None,
    staff_id: Optional[int] = None,
    customer_id: Optional[int] = None,
    product_keyword: Optional[str] = None,
    debt_status: Optional[str] = None,
    order_codes: Optional[str] = None,
):
    where_clauses = ["1=1"]
    params = []

    if order_codes:
        codes = [c.strip() for c in order_codes.split(",") if c.strip()]
        if codes:
            where_clauses.append(f"o.code IN ({','.join('?' * len(codes))})")
            params.extend(codes)

    if query:
        q_term = f"%{query.strip()}%"
        where_clauses.append("(o.code LIKE ? OR c.name LIKE ? OR c.phone LIKE ?)")
        params.extend([q_term, q_term, q_term])

    if from_date:
        where_clauses.append("o.created_at >= ?")
        params.append(f"{from_date.strip()} 00:00:00")
    if to_date:
        where_clauses.append("o.created_at <= ?")
        params.append(f"{to_date.strip()} 23:59:59")

    if staff_id:
        where_clauses.append("o.staff_id = ?")
        params.append(staff_id)

    if customer_id:
        where_clauses.append("o.customer_id = ?")
        params.append(customer_id)

    if debt_status == "has_debt":
        where_clauses.append("o.debt_amount > 0")
    elif debt_status == "paid":
        where_clauses.append("(o.debt_amount IS NULL OR o.debt_amount <= 0)")

    if product_keyword:
        p_term = f"%{product_keyword.strip()}%"
        where_clauses.append("""
        o.id IN (
            SELECT oi.order_id 
            FROM order_items oi
            JOIN products p ON oi.product_id = p.id
            WHERE p.name LIKE ? OR p.code LIKE ?
        )
        """)
        params.extend([p_term, p_term])

    if payment_method:
        m = payment_method.strip().lower()
        if m == "wallet":
            where_clauses.append("o.spa_wallet_deduction > 0")
        else:
            _types = METHOD_ACCOUNT_TYPES.get(m, (m,))
            where_clauses.append("""
            (
                o.id IN (SELECT order_id FROM order_payments WHERE method = ?)
                OR o.id IN (
                    SELECT ref_id FROM cashbook 
                    WHERE ref_type = 'order' AND account_id IN (
                        SELECT id FROM payment_accounts WHERE account_type IN ({types_sql})
                    )
                )
            )
            """.replace("{types_sql}", ",".join("?" * len(_types))))
            params.extend([m] + list(_types))

    return " AND ".join(where_clauses), params


@router.get("/api/orders/export-excel")
def export_orders_excel(
    query: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    payment_method: Optional[str] = None,
    staff_id: Optional[int] = None,
    customer_id: Optional[int] = None,
    product_keyword: Optional[str] = None,
    debt_status: Optional[str] = None,
    order_codes: Optional[str] = None,
    user=Depends(get_current_user),
):
    """Xuất danh sách hóa đơn (kèm sheet Chi tiết mặt hàng) theo đúng bộ lọc hiện tại hoặc các đơn được tick chọn."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from fastapi.responses import StreamingResponse
    from io import BytesIO

    conn = get_db()
    cur = conn.cursor()
    where_sql, params = _build_orders_filter_sql(
        query=query,
        from_date=from_date,
        to_date=to_date,
        payment_method=payment_method,
        staff_id=staff_id,
        customer_id=customer_id,
        product_keyword=product_keyword,
        debt_status=debt_status,
        order_codes=order_codes,
    )

    cur.execute(
        f"""
        SELECT o.*, c.name as customer_name, c.phone as customer_phone, s.name as staff_name,
               (SELECT COUNT(*) FROM order_items WHERE order_id = o.id) as item_count
        FROM orders o
        LEFT JOIN contacts c ON o.customer_id = c.id
        LEFT JOIN staff s ON o.staff_id = s.id
        WHERE {where_sql}
        ORDER BY o.id DESC
        LIMIT 5000
        """,
        params,
    )
    orders_rows = [dict(r) for r in cur.fetchall()]
    order_ids = [r["id"] for r in orders_rows]

    items_by_order = {}
    if order_ids:
        # Chia chunk 400 ID để tương thích giới hạn bind parameter của SQLite / D1
        for i in range(0, len(order_ids), 400):
            chunk = order_ids[i : i + 400]
            ph = ",".join("?" * len(chunk))
            cur.execute(
                f"""
                SELECT oi.order_id, oi.quantity, oi.price, oi.subtotal,
                       COALESCE(p.code, '') as product_code,
                       COALESCE(p.name, 'Sản phẩm') as product_name,
                       COALESCE(p.unit, 'Cái') as default_unit
                FROM order_items oi
                LEFT JOIN products p ON oi.product_id = p.id
                WHERE oi.order_id IN ({ph})
                ORDER BY oi.order_id DESC, oi.id ASC
                """,
                chunk,
            )
            for ir in cur.fetchall():
                items_by_order.setdefault(ir["order_id"], []).append(dict(ir))

    conn.close()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DanhSachHoaDon"

    header_fill = PatternFill(start_color="0284C7", end_color="0284C7", fill_type="solid")
    header_font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    total_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    title_font = Font(name="Arial", size=14, bold=True, color="0F172A")
    sub_font = Font(name="Arial", size=9, italic=True, color="64748B")
    bold_font = Font(name="Arial", size=10, bold=True)
    normal_font = Font(name="Arial", size=10)
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    ws["A1"] = "DANH SÁCH HÓA ĐƠN BÁN HÀNG (THEO BỘ LỌC)"
    ws["A1"].font = title_font
    filter_parts = []
    if from_date or to_date:
        filter_parts.append(f"Từ {from_date or '...'} đến {to_date or '...'}")
    if query:
        filter_parts.append(f"Từ khóa: '{query}'")
    if product_keyword:
        filter_parts.append(f"Mặt hàng: '{product_keyword}'")
    if debt_status:
        filter_parts.append("Còn nợ" if debt_status == "has_debt" else "Đã trả đủ")
    if order_codes:
        filter_parts.append(f"Chọn riêng {len(orders_rows)} đơn")
    filter_desc = " | ".join(filter_parts) if filter_parts else "Tất cả hóa đơn"
    ws["A2"] = f"Điều kiện lọc: {filter_desc} — Tổng số: {len(orders_rows)} hóa đơn (Xuất lúc: {datetime.datetime.now().strftime('%d/%m/%Y %H:%M')})"
    ws["A2"].font = sub_font

    headers = [
        "STT", "Mã Hóa Đơn", "Thời Gian", "Khách Hàng", "SĐT Khách",
        "Thu Ngân", "Người Lập", "Số Món", "Tổng Tiền Hàng",
        "Giảm Giá", "Phí Ship", "Khách Cần Trả", "Khách Đã Trả", "Còn Nợ", "Ghi Chú"
    ]
    for col_idx, h in enumerate(headers, 1):
        c = ws.cell(row=4, column=col_idx, value=h)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center")

    cur_row = 5
    sum_total = sum_disc = sum_ship = sum_final = sum_paid = sum_debt = 0.0
    order_map = {o["id"]: o for o in orders_rows}

    for idx, o in enumerate(orders_rows, 1):
        tot = float(o.get("total_amount") or 0)
        disc = float(o.get("discount") or 0)
        ship = float(o.get("shipping_fee") or 0)
        fin = float(o.get("final_amount") or 0)
        paid = float(o.get("paid_amount") or 0)
        debt = float(o.get("debt_amount") or 0)

        sum_total += tot
        sum_disc += disc
        sum_ship += ship
        sum_final += fin
        sum_paid += paid
        sum_debt += debt

        vals = [
            idx,
            o.get("code") or "",
            o.get("created_at") or "",
            o.get("customer_name") or "Khách lẻ",
            o.get("customer_phone") or "",
            o.get("staff_name") or "Thu ngân",
            o.get("created_by") or o.get("staff_name") or "Thu ngân",
            int(o.get("item_count") or 0),
            tot,
            disc,
            ship,
            fin,
            paid,
            debt,
            o.get("note") or "",
        ]
        for c_idx, v in enumerate(vals, 1):
            cell = ws.cell(row=cur_row, column=c_idx, value=v)
            cell.font = normal_font
            cell.border = thin_border
            if c_idx in (9, 10, 11, 12, 13, 14):
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right")
            elif c_idx in (1, 8):
                cell.alignment = Alignment(horizontal="center")
        cur_row += 1

    # Dòng tổng cộng cuối bảng
    ws.cell(row=cur_row, column=2, value="TỔNG CỘNG").font = bold_font
    for c_idx, total_val in (
        (9, sum_total),
        (10, sum_disc),
        (11, sum_ship),
        (12, sum_final),
        (13, sum_paid),
        (14, sum_debt),
    ):
        c = ws.cell(row=cur_row, column=c_idx, value=total_val)
        c.font = bold_font
        c.number_format = "#,##0"
        c.alignment = Alignment(horizontal="right")
    for c_idx in range(1, len(headers) + 1):
        ws.cell(row=cur_row, column=c_idx).fill = total_fill
        ws.cell(row=cur_row, column=c_idx).border = thin_border

    # Sheet 2: Chi tiết mặt hàng trong các hóa đơn đã lọc
    ws_detail = wb.create_sheet(title="ChiTietHangHoa")
    detail_headers = [
        "Mã Hóa Đơn", "Thời Gian", "Khách Hàng", "Thu Ngân",
        "Mã Hàng", "Tên Hàng Hóa / Dịch Vụ", "ĐVT", "Số Lượng", "Đơn Giá", "Thành Tiền"
    ]
    for col_idx, h in enumerate(detail_headers, 1):
        c = ws_detail.cell(row=1, column=col_idx, value=h)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center")

    d_row = 2
    for o in orders_rows:
        for it in items_by_order.get(o["id"], []):
            d_vals = [
                o.get("code") or "",
                o.get("created_at") or "",
                o.get("customer_name") or "Khách lẻ",
                o.get("staff_name") or "Thu ngân",
                it.get("product_code") or "",
                it.get("product_name") or "",
                it.get("unit_name") or it.get("default_unit") or "Cái",
                float(it.get("quantity") or 0),
                float(it.get("price") or 0),
                float(it.get("subtotal") or 0),
            ]
            for c_idx, v in enumerate(d_vals, 1):
                cell = ws_detail.cell(row=d_row, column=c_idx, value=v)
                cell.font = normal_font
                cell.border = thin_border
                if c_idx in (9, 10):
                    cell.number_format = "#,##0"
                    cell.alignment = Alignment(horizontal="right")
                elif c_idx == 8:
                    cell.alignment = Alignment(horizontal="center")
            d_row += 1

    for sheet in (ws, ws_detail):
        for col in sheet.columns:
            max_len = max(len(str(cell.value or "")) for cell in col[:200])
            col_letter = openpyxl.utils.get_column_letter(col[0].column)
            sheet.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 42)

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    date_tag = f"{from_date or 'All'}_{to_date or 'All'}"
    filename = f"DanhSach_HoaDon_{date_tag}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/api/orders")
def list_orders(
    limit: int = 100,
    offset: int = 0,
    query: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    payment_method: Optional[str] = None,
    staff_id: Optional[int] = None,
    customer_id: Optional[int] = None,
    product_keyword: Optional[str] = None,
    debt_status: Optional[str] = None
):
    """
    Truy vấn danh sách hóa đơn bán hàng hỗ trợ bộ lọc đa tiêu chí từ Server/CSDL:
    - Tìm kiếm chung: mã đơn, tên khách, SĐT
    - Khoảng ngày (from_date, to_date)
    - Hình thức thanh toán (cash, transfer, card, wallet)
    - Nhân viên tạo đơn (staff_id)
    - Khách hàng (customer_id)
    - Có chứa sản phẩm / dịch vụ (product_keyword)
    - Trạng thái công nợ (paid: hết nợ, has_debt: còn nợ)
    """
    conn = get_db()
    cur = conn.cursor()
    where_sql, params = _build_orders_filter_sql(
        query=query,
        from_date=from_date,
        to_date=to_date,
        payment_method=payment_method,
        staff_id=staff_id,
        customer_id=customer_id,
        product_keyword=product_keyword,
        debt_status=debt_status,
    )
    sql = f"""
    WITH page_orders AS (
        SELECT o.*, c.name as customer_name, s.name as staff_name
        FROM orders o
        LEFT JOIN contacts c ON o.customer_id = c.id
        LEFT JOIN staff s ON o.staff_id = s.id
        WHERE {where_sql}
        ORDER BY o.id DESC
        LIMIT ? OFFSET ?
    )
    SELECT po.*, COALESCE(oi_cnt.cnt, 0) as item_count
    FROM page_orders po
    LEFT JOIN (
        SELECT order_id, COUNT(*) as cnt
        FROM order_items
        WHERE order_id IN (SELECT id FROM page_orders)
        GROUP BY order_id
    ) oi_cnt ON oi_cnt.order_id = po.id
    ORDER BY po.id DESC
    """
    params.extend([limit, offset])

    cur.execute(sql, params)
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows

@router.post("/api/orders/bulk-update-staff")
def bulk_update_order_staff(req: BulkUpdateStaffReq, user=Depends(require_permission("pos.edit_delete_order"))):
    """Cập nhật hàng loạt thu ngân cho danh sách hóa đơn được chọn."""
    if not req.order_codes:
        raise HTTPException(status_code=400, detail="Vui lòng chọn ít nhất 1 hóa đơn để cập nhật")
    
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, name FROM staff WHERE id = ? AND is_active = 1", (req.new_staff_id,))
        staff = cur.fetchone()
        if not staff:
            conn.close()
            raise HTTPException(status_code=404, detail="Không tìm thấy nhân viên hoặc tài khoản đã bị khóa")

        placeholders = ",".join("?" for _ in req.order_codes)
        cur.execute(f"UPDATE orders SET staff_id = ? WHERE code IN ({placeholders})", [req.new_staff_id] + req.order_codes)
        updated_count = cur.rowcount
        from services.commission import calc_order_commission
        cur.execute(f"SELECT id, total_amount, discount FROM orders WHERE code IN ({placeholders})", req.order_codes)
        for o in cur.fetchall():
            cur.execute("UPDATE orders SET commission_amount = ? WHERE id = ?",
                        (calc_order_commission(cur, req.new_staff_id, o["total_amount"], o["discount"]), o["id"]))
        conn.commit()
    except HTTPException:
        conn.close()
        raise
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=400, detail=str(e))
    
    conn.close()
    return {
        "status": "ok",
        "updated_count": updated_count,
        "staff_id": staff["id"],
        "staff_name": staff["name"]
    }

@router.get("/api/orders/{code}")
def get_order_detail(code: str):
    conn = get_db()
    cur = conn.cursor()
    param_id = int(code) if code.isdigit() else -1
    cur.execute("""
    SELECT o.*, 
           c.name as customer_name, c.phone as customer_phone, c.address as customer_address,
           c.segment_id, cs.name as customer_segment_name, cs.price_list_id,
           pl.name as customer_price_list_name,
           s.name as staff_name
    FROM orders o
    LEFT JOIN contacts c ON o.customer_id = c.id
    LEFT JOIN customer_segments cs ON c.segment_id = cs.id
    LEFT JOIN price_lists pl ON cs.price_list_id = pl.id
    LEFT JOIN staff s ON o.staff_id = s.id
    WHERE o.code = ? OR o.id = ?
    """, (code, param_id))
    order = cur.fetchone()
    if not order:
        conn.close()
        raise HTTPException(status_code=404, detail="Khong tim thay don hang")
    
    order_dict = dict(order)
    price_list_id = order_dict.get("price_list_id")

    cur.execute("""
    SELECT oi.*, 
           p.name as product_name, p.code as product_code, p.unit, 
           p.sell_price as retail_price,
           ppl.price as price_list_price,
           p.type as product_type
    FROM order_items oi
    JOIN products p ON oi.product_id = p.id
    LEFT JOIN product_price_list ppl ON (ppl.product_id = p.id AND ppl.price_list_id = ?)
    WHERE oi.order_id = ?
    """, (price_list_id, order["id"]))
    raw_items = [dict(r) for r in cur.fetchall()]

    items = []
    for it in raw_items:
        ratio = float(it.get("unit_ratio") or 1.0)
        if ratio <= 0:
            ratio = 1.0
        retail_price = float(it.get("retail_price") or 0.0) * ratio
        pl_price = (float(it.get("price_list_price") or 0.0) * ratio) if (it.get("price_list_price") is not None) else None
        item_price = float(it.get("price") or 0.0)
        is_gift = (item_price == 0 and float(it.get("quantity") or 0) > 0)
        it["is_gift"] = is_gift

        if price_list_id:
            # Khách hàng đại lý / có bảng giá riêng
            if pl_price is not None and pl_price > 0:
                if is_gift:
                    it["original_price"] = 0.0
                elif item_price >= pl_price:
                    it["original_price"] = item_price
                else:
                    it["original_price"] = pl_price
            else:
                if is_gift:
                    it["original_price"] = 0.0
                elif item_price > 0:
                    it["original_price"] = item_price
                else:
                    it["original_price"] = retail_price
        else:
            # Khách lẻ
            it["original_price"] = retail_price

        items.append(it)

    cur.execute("SELECT method, amount, account_id FROM order_payments WHERE order_id = ?", (order["id"],))
    payments = [dict(r) for r in cur.fetchall()]

    # Lay thong tin tai khoan ngan hang thuc te cua don hang
    bank_account_info = None
    is_cash_payment = False

    non_cash_methods = ('transfer', 'card', 'wallet')
    non_cash_payments = [p for p in payments if p.get("method") in non_cash_methods]

    if non_cash_payments:
        acc_ids = [p["account_id"] for p in non_cash_payments if p.get("account_id")]
        if acc_ids:
            cur.execute("""
                SELECT id, code, name, account_type, bank_name, account_number, account_holder
                FROM payment_accounts
                WHERE id IN ({})
                ORDER BY CASE WHEN account_type = 'bank' THEN 0 ELSE 1 END
                LIMIT 1
            """.format(",".join("?" * len(acc_ids))), acc_ids)
            acc_row = cur.fetchone()
            if acc_row:
                bank_account_info = dict(acc_row)
        if not bank_account_info:
            cur.execute("""
                SELECT id, code, name, account_type, bank_name, account_number, account_holder
                FROM payment_accounts
                WHERE account_type = 'bank' AND is_active = 1
                ORDER BY is_default DESC, id ASC
                LIMIT 1
            """)
            acc_row = cur.fetchone()
            if acc_row:
                bank_account_info = dict(acc_row)

        # Neu bank_account_info thieu chi tiet ngan hang (bank_name/account_number), fallback ve settings
        if bank_account_info and (not bank_account_info.get("bank_name") or not bank_account_info.get("account_number")):
            cur.execute("SELECT key, value FROM settings WHERE key IN ('shop_bank_code', 'shop_bank_account', 'shop_bank_owner')")
            sett_map = {r["key"]: r["value"] for r in cur.fetchall()}
            if not bank_account_info.get("bank_name") and sett_map.get("shop_bank_code"):
                bank_account_info["bank_name"] = sett_map["shop_bank_code"]
            if not bank_account_info.get("account_number") and sett_map.get("shop_bank_account"):
                bank_account_info["account_number"] = sett_map["shop_bank_account"]
            if not bank_account_info.get("account_holder") and sett_map.get("shop_bank_owner"):
                bank_account_info["account_holder"] = sett_map["shop_bank_owner"]
        elif not bank_account_info:
            cur.execute("SELECT key, value FROM settings WHERE key IN ('shop_bank_code', 'shop_bank_account', 'shop_bank_owner')")
            sett_map = {r["key"]: r["value"] for r in cur.fetchall()}
            if sett_map.get("shop_bank_account"):
                bank_account_info = {
                    "id": None,
                    "code": "SETTINGS",
                    "name": sett_map.get("shop_bank_owner") or "Ngân hàng",
                    "account_type": "bank",
                    "bank_name": sett_map.get("shop_bank_code") or "MB",
                    "account_number": sett_map.get("shop_bank_account") or "",
                    "account_holder": sett_map.get("shop_bank_owner") or ""
                }
        is_cash_payment = False
    elif payments and all(p.get("method") == 'cash' for p in payments):
        bank_account_info = None
        is_cash_payment = True
    else:
        order_dict = dict(order)
        order_acc_id = order_dict.get("account_id")
        if order_acc_id:
            cur.execute("""
                SELECT id, code, name, account_type, bank_name, account_number, account_holder
                FROM payment_accounts
                WHERE id = ?
            """, (order_acc_id,))
            acc_row = cur.fetchone()
            if acc_row:
                acc_data = dict(acc_row)
                if acc_data.get("account_type") == "cash":
                    is_cash_payment = True
                    bank_account_info = None
                else:
                    bank_account_info = acc_data
        elif order_dict.get("payment_method") == "cash":
            is_cash_payment = True

    result = dict(order)
    result["is_wholesale"] = bool(price_list_id or (result.get("customer_name") and any(k in result["customer_name"].lower() for k in ("đại lý", "dai ly", "sỉ", "si "))))
    result["items"] = items
    result["payments"] = payments
    result["bank_account"] = bank_account_info
    result["is_cash_payment"] = is_cash_payment
    conn.close()
    return result


@router.get("/api/pos/orders/{code}/returnable-items")
def get_order_returnable_items(code: str):
    """
    Lấy danh sách các mặt hàng có thể trả từ đơn hàng gốc kèm số lượng khả dụng
    và đơn giá net đã phân bổ chiết khấu.
    """
    conn = get_db()
    cur = conn.cursor()
    param_id = int(code) if code.isdigit() else -1
    cur.execute("""
        SELECT o.*, c.name as customer_name
        FROM orders o
        LEFT JOIN contacts c ON o.customer_id = c.id
        WHERE o.code = ? OR o.id = ?
    """, (code, param_id))
    order = cur.fetchone()
    if not order:
        conn.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy đơn hàng")

    cur.execute("""
        SELECT oi.*, p.name as product_name, p.code as product_code,
               COALESCE((
                   SELECT SUM(ori.quantity)
                   FROM order_return_items ori
                   WHERE ori.original_item_id = oi.id
               ), 0.0) as quantity_returned
        FROM order_items oi
        JOIN products p ON oi.product_id = p.id
        WHERE oi.order_id = ? AND p.type != 'material'
    """, (order["id"],))
    raw_items = cur.fetchall()
    conn.close()

    total_amount = float(order["total_amount"]) if order["total_amount"] is not None else 0.0
    # Phải khớp công thức trần trong create_order_return: loại trừ ship & ví, chỉ trừ discount, cộng VAT nếu đơn cộng thuế ngoài giá
    order_discount = float(order["discount"]) if order["discount"] is not None else 0.0
    net_goods_amount = max(0.0, total_amount - order_discount)
    ord_keys = order.keys()
    ord_vat = float(order["vat_amount"] or 0.0) if "vat_amount" in ord_keys else 0.0
    ord_ship = float(order["shipping_fee"] or 0.0) if "shipping_fee" in ord_keys else 0.0
    ord_spa = float(order["spa_wallet_deduction"] or 0.0) if "spa_wallet_deduction" in ord_keys else 0.0
    is_vat_added = (ord_vat > 0 and float(order["final_amount"] or 0.0) > max(0.0, total_amount - order_discount - ord_spa + ord_ship) + 0.5)

    items = []
    for it in raw_items:
        it_dict = dict(it)
        qty = float(it_dict["quantity"])
        qty_returned = float(it_dict["quantity_returned"])
        qty_avail = max(0.0, qty - qty_returned)

        if total_amount > 0 and qty > 0:
            unit_price_net = (float(it_dict["subtotal"]) / total_amount * net_goods_amount) / qty
            if is_vat_added:
                unit_price_net += float(it_dict.get("vat_amount") or 0.0) / qty
        else:
            unit_price_net = float(it_dict["price"])

        items.append({
            "id": it_dict["id"],
            "product_id": it_dict["product_id"],
            "product_name": it_dict["product_name"],
            "product_code": it_dict.get("product_code", ""),
            "price": float(it_dict["price"]),
            "quantity": qty,
            "quantity_bought": qty,
            "quantity_returned": qty_returned,
            "quantity_available": qty_avail,
            "subtotal": float(it_dict["subtotal"]),
            "unit_price_net": round(unit_price_net, 2)
        })

    return {
        "order_id": order["id"],
        "order_code": order["code"],
        "code": order["code"],
        "customer_id": order["customer_id"],
        "customer_name": order["customer_name"],
        "total_amount": total_amount,
        "discount": order_discount,
        "final_amount": float(order["final_amount"] or 0),
        "items": items
    }


def generate_return_code(cur) -> str:
    """Sinh mã phiếu trả/đổi hàng theo quy tắc người dùng cấu hình (mặc định: RET-{YYYYMMDD}-{seq:04d})"""
    return generate_document_code(cur, "return")


@router.post("/api/pos/returns")
def create_order_return(req: CreateReturnRequest, user=Depends(require_permission("pos.sell"))):
    """
    Xử lý tạo phiếu đổi / trả hàng theo đơn hàng gốc.
    - Cập nhật tồn kho hàng hoàn (nếu return_to_stock=1)
    - Tạo đơn hàng mới cho món đổi (nếu có exchange_items) và trừ tồn kho món mới
    - Ghi nhận phiếu thu / chi tương ứng trong sổ quỹ cashbook
    """
    conn = get_db()
    cur = conn.cursor()
    try:
        # 1. Kiểm tra đơn hàng gốc
        cur.execute("SELECT * FROM orders WHERE id = ?", (req.original_order_id,))
        orig_order = cur.fetchone()
        if not orig_order:
            raise HTTPException(status_code=404, detail="Không tìm thấy đơn hàng gốc")
        if orig_order["status"] != "completed":
            raise HTTPException(status_code=400, detail="Chỉ có thể đổi trả đơn hàng đã hoàn thành")

        warehouse_id = orig_order["warehouse_id"] if "warehouse_id" in orig_order.keys() and orig_order["warehouse_id"] else 1

        if not req.return_items:
            raise HTTPException(status_code=400, detail="Danh sách hàng trả không được để trống")

        # 2. Lấy thông tin các item trong đơn gốc và số lượng đã trả trước đó
        cur.execute("""
            SELECT oi.*,
                   COALESCE((
                       SELECT SUM(ori.quantity)
                       FROM order_return_items ori
                       WHERE ori.original_item_id = oi.id
                   ), 0.0) as quantity_returned
            FROM order_items oi
            WHERE oi.order_id = ?
        """, (req.original_order_id,))
        orig_items = [dict(r) for r in cur.fetchall()]

        # 3. Validate từng món trả
        running_returned = {}
        validated_return_items = []
        for r_item in req.return_items:
            if r_item.quantity <= 0:
                raise HTTPException(status_code=400, detail="Số lượng trả phải lớn hơn 0")

            cur.execute("SELECT id, name, type, stock FROM products WHERE id = ?", (r_item.product_id,))
            p_row = cur.fetchone()
            if not p_row:
                raise HTTPException(status_code=404, detail=f"Sản phẩm trả ID {r_item.product_id} không tồn tại")

            # Khớp với order_item đơn gốc
            matching_oi = None
            if r_item.original_item_id:
                for oi in orig_items:
                    if oi["id"] == r_item.original_item_id:
                        matching_oi = oi
                        break
                if not matching_oi:
                    raise HTTPException(status_code=400, detail=f"Món hàng (ID: {r_item.original_item_id}) không thuộc đơn hàng gốc")
            else:
                for oi in orig_items:
                    if oi["product_id"] == r_item.product_id:
                        matching_oi = oi
                        break
                if not matching_oi:
                    raise HTTPException(status_code=400, detail=f"Sản phẩm (ID: {r_item.product_id}) không thuộc đơn hàng gốc")

            actual_oi_id = matching_oi["id"]
            qty_bought = float(matching_oi["quantity"])
            qty_returned = float(matching_oi["quantity_returned"])
            qty_avail = max(0.0, qty_bought - qty_returned)

            prev_batch_qty = running_returned.get(actual_oi_id, 0.0)
            if (r_item.quantity + prev_batch_qty) > qty_avail:
                raise HTTPException(
                    status_code=400,
                    detail=f"Số lượng trả ({r_item.quantity + prev_batch_qty}) vượt quá số lượng khả dụng ({qty_avail}) của sản phẩm {p_row['name']}"
                )
            running_returned[actual_oi_id] = prev_batch_qty + r_item.quantity

            total_amount = float(orig_order["total_amount"]) if orig_order["total_amount"] is not None else 0.0
            order_discount = float(orig_order["discount"]) if orig_order["discount"] is not None else 0.0
            net_goods_amount = max(0.0, total_amount - order_discount)
            orig_keys = orig_order.keys()
            orig_vat = float(orig_order["vat_amount"] or 0.0) if "vat_amount" in orig_keys else 0.0
            orig_ship = float(orig_order["shipping_fee"] or 0.0) if "shipping_fee" in orig_keys else 0.0
            orig_spa = float(orig_order["spa_wallet_deduction"] or 0.0) if "spa_wallet_deduction" in orig_keys else 0.0
            orig_is_vat_added = (orig_vat > 0 and float(orig_order["final_amount"] or 0.0) > max(0.0, total_amount - order_discount - orig_spa + orig_ship) + 0.5)
            if total_amount > 0 and qty_bought > 0:
                unit_vat_part = (float(matching_oi.get("vat_amount") or 0.0) / qty_bought) if orig_is_vat_added else 0.0
                max_return_price = round(((float(matching_oi["subtotal"]) / total_amount * net_goods_amount) / qty_bought) + unit_vat_part, 2)
            else:
                max_return_price = float(matching_oi["price"])

            if float(r_item.return_price) > max_return_price + 1.0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Đơn giá trả ({r_item.return_price:,.0f}đ) vượt quá đơn giá thực mua tối đa ({max_return_price:,.0f}đ) của sản phẩm {p_row['name']}"
                )

            validated_return_items.append({
                "product_id": r_item.product_id,
                "original_item_id": actual_oi_id,
                "quantity": float(r_item.quantity),
                "return_price": float(r_item.return_price),
                "return_to_stock": 1 if r_item.return_to_stock is None else int(r_item.return_to_stock),
                "reason": r_item.reason or "",
                "type": p_row["type"]
            })

        # 4. Validate món đổi (nếu có)
        validated_exchange_items = []
        if req.exchange_items:
            cur.execute("SELECT value FROM settings WHERE key = 'block_negative_stock'")
            _bns_row = cur.fetchone()
            _block_neg = bool(_bns_row and str(_bns_row["value"]) == "1")
            for e_item in req.exchange_items:
                if e_item.quantity <= 0:
                    raise HTTPException(status_code=400, detail="Số lượng đổi phải lớn hơn 0")
                cur.execute("SELECT id, name, unit, type, stock, code, category FROM products WHERE id = ?", (e_item.product_id,))
                ep_row = cur.fetchone()
                if not ep_row:
                    raise HTTPException(status_code=404, detail=f"Sản phẩm đổi ID {e_item.product_id} không tồn tại")
                ep_code = str(ep_row["code"] or "").upper()
                ep_cat = str(ep_row["category"] or "").lower()
                if ep_row["type"] == "material" or ep_code.startswith("NL-") or ep_code.startswith("NL_") or "nguyên liệu" in ep_cat:
                    raise HTTPException(status_code=400, detail=f"Không được chọn nguyên liệu '{ep_row['name']}' làm mặt hàng đổi trả")
                e_ratio = float(e_item.unit_ratio or 1)
                if e_ratio <= 0:
                    e_ratio = 1.0
                if _block_neg and ep_row["type"] == "product":
                    req_base = float(e_item.quantity) * e_ratio
                    avail_stock = float(ep_row["stock"] or 0.0)
                    if avail_stock < req_base:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Sản phẩm '{ep_row['name']}' không đủ tồn kho (Tồn: {avail_stock:g}, Cần: {req_base:g}). Hệ thống đang bật chặn bán âm!"
                        )
                validated_exchange_items.append({
                    "product_id": e_item.product_id,
                    "quantity": float(e_item.quantity),
                    "price": float(e_item.price),
                    "unit": e_item.unit or ep_row["unit"],
                    "unit_ratio": e_ratio,
                    "type": ep_row["type"]
                })

        # 5. Tính toán tổng tiền
        return_total = round(sum(it["quantity"] * it["return_price"] for it in validated_return_items), 2)
        exchange_total = round(sum(it["quantity"] * it["price"] for it in validated_exchange_items), 2)
        diff_amount = round(exchange_total - return_total, 2)

        # 6. Nhân viên & Ca làm việc
        staff_id = req.staff_id or orig_order["staff_id"]
        if not staff_id and user and "id" in user:
            staff_id = user["id"]

        shift_id = req.shift_id or orig_order["shift_id"]
        if not shift_id and user and "id" in user:
            cur.execute("SELECT id FROM shifts WHERE cashier_id = ? AND status = 'open' LIMIT 1", (user["id"],))
            s_row = cur.fetchone()
            if s_row:
                shift_id = s_row["id"]

        # 7. Sinh mã phiếu trả
        return_code = generate_return_code(cur)

        # 8. Tạo đơn hàng đổi mới nếu có exchange_items
        exchange_order_id = None
        if validated_exchange_items:
            exc_order_code = generate_document_code(cur, "order")

            cur.execute("""
                INSERT INTO orders (code, customer_id, staff_id, total_amount, discount, shipping_fee, final_amount, paid_amount, debt_amount, note, shift_id, warehouse_id, status)
                VALUES (?, ?, ?, ?, 0, 0, ?, ?, 0, ?, ?, ?, 'completed')
            """, (
                exc_order_code,
                orig_order["customer_id"],
                staff_id,
                exchange_total,
                exchange_total,
                exchange_total,
                f"Đơn đổi hàng từ phiếu {return_code}",
                shift_id,
                warehouse_id
            ))
            exchange_order_id = cur.lastrowid

            for e_item in validated_exchange_items:
                subtotal = round(e_item["quantity"] * e_item["price"], 2)
                ratio = e_item["unit_ratio"] if e_item["unit_ratio"] > 0 else 1.0
                base_qty = round(e_item["quantity"] * ratio, 4)

                cur.execute("""
                    INSERT INTO order_items (order_id, product_id, quantity, price, subtotal, unit, unit_ratio)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (exchange_order_id, e_item["product_id"], e_item["quantity"], e_item["price"], subtotal, e_item["unit"], ratio))

                # Trừ kho sản phẩm đổi (nếu không phải service)
                if e_item["type"] != "service":
                    cur.execute("UPDATE products SET stock = stock - ? WHERE id = ?", (base_qty, e_item["product_id"]))
                    cur.execute("""
                        INSERT INTO product_inventory (warehouse_id, product_id, quantity, updated_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(warehouse_id, product_id) DO UPDATE SET
                            quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP
                    """, (warehouse_id, e_item["product_id"], -base_qty, base_qty))

                    cur.execute("""
                        SELECT b.ingredient_id, b.quantity, i.type as ingredient_type
                        FROM product_bom b
                        JOIN ingredients i ON b.ingredient_id = i.id
                        WHERE b.product_id = ?
                    """, (e_item["product_id"],))
                    bom_rows = cur.fetchall()
                    for bom in bom_rows:
                        if bom["ingredient_type"] == 'SERVICE':
                            continue
                        total_consumed = bom["quantity"] * base_qty
                        cur.execute("""
                            INSERT INTO inventory (warehouse_id, ingredient_id, quantity, updated_at)
                            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                            ON CONFLICT(warehouse_id, ingredient_id) DO UPDATE SET
                                quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP
                        """, (warehouse_id, bom["ingredient_id"], -total_consumed, total_consumed))
                        cur.execute("SELECT quantity FROM inventory WHERE warehouse_id = ? AND ingredient_id = ?", (warehouse_id, bom["ingredient_id"]))
                        bal_row = cur.fetchone()
                        balance_after = bal_row["quantity"] if bal_row else 0
                        cur.execute("""
                            INSERT INTO inventory_logs (ingredient_id, warehouse_id, change_type, quantity, balance_after, order_id, order_code, note)
                            VALUES (?, ?, 'SALE', ?, ?, ?, ?, ?)
                        """, (bom["ingredient_id"], warehouse_id, -total_consumed, balance_after, exchange_order_id, exc_order_code, f"Đổi hàng {exc_order_code}"))

        # 9. Ghi nhận phiếu trả vào bảng order_returns
        cur.execute("""
            INSERT INTO order_returns (code, original_order_id, exchange_order_id, customer_id, staff_id, shift_id, return_total, exchange_total, diff_amount, refund_method, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            return_code,
            req.original_order_id,
            exchange_order_id,
            orig_order["customer_id"],
            staff_id,
            shift_id,
            return_total,
            exchange_total,
            diff_amount,
            req.refund_method,
            req.note or ""
        ))
        return_id = cur.lastrowid

        # 10. Ghi nhận từng món trả vào bảng order_return_items và hoàn kho
        for r_item in validated_return_items:
            subtotal = round(r_item["quantity"] * r_item["return_price"], 2)
            cur.execute("""
                INSERT INTO order_return_items (return_id, product_id, original_item_id, quantity, return_price, subtotal, return_to_stock, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                return_id,
                r_item["product_id"],
                r_item["original_item_id"],
                r_item["quantity"],
                r_item["return_price"],
                subtotal,
                r_item["return_to_stock"],
                r_item["reason"]
            ))

            if r_item["return_to_stock"] == 1 and r_item["type"] != "service":
                matching_oi = next((oi for oi in orig_items if oi["id"] == r_item["original_item_id"]), None)
                unit_ratio = float(matching_oi["unit_ratio"] or 1) if (matching_oi and "unit_ratio" in matching_oi and matching_oi["unit_ratio"]) else 1.0
                base_return_qty = round(r_item["quantity"] * unit_ratio, 4)

                cur.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (base_return_qty, r_item["product_id"]))
                cur.execute("""
                    INSERT INTO product_inventory (warehouse_id, product_id, quantity, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(warehouse_id, product_id) DO UPDATE SET
                        quantity = quantity + ?, updated_at = CURRENT_TIMESTAMP
                """, (warehouse_id, r_item["product_id"], base_return_qty, base_return_qty))

                cur.execute("""
                    SELECT b.ingredient_id, b.quantity, i.type as ingredient_type
                    FROM product_bom b
                    JOIN ingredients i ON b.ingredient_id = i.id
                    WHERE b.product_id = ?
                """, (r_item["product_id"],))
                bom_rows = cur.fetchall()
                for bom in bom_rows:
                    if bom["ingredient_type"] == 'SERVICE':
                        continue
                    total_restored = bom["quantity"] * base_return_qty
                    cur.execute("""
                        INSERT INTO inventory (warehouse_id, ingredient_id, quantity, updated_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(warehouse_id, ingredient_id) DO UPDATE SET
                            quantity = quantity + ?, updated_at = CURRENT_TIMESTAMP
                    """, (warehouse_id, bom["ingredient_id"], total_restored, total_restored))
                    cur.execute("SELECT quantity FROM inventory WHERE warehouse_id = ? AND ingredient_id = ?", (warehouse_id, bom["ingredient_id"]))
                    bal_row = cur.fetchone()
                    balance_after = bal_row["quantity"] if bal_row else 0
                    cur.execute("""
                        INSERT INTO inventory_logs (ingredient_id, warehouse_id, change_type, quantity, balance_after, order_id, order_code, note)
                        VALUES (?, ?, 'RETURN_IN', ?, ?, ?, ?, ?)
                    """, (bom["ingredient_id"], warehouse_id, total_restored, balance_after, orig_order["id"], orig_order["code"], f"Hoàn hàng trả {return_code}"))

        # 11. Hạch toán sổ quỹ cashbook theo diff_amount
        if diff_amount > 0:
            if req.refund_method in ("cash", "transfer", None):
                cb_code = generate_cashbook_code(cur, "PT-BH")
                ret_acc_id = resolve_payment_account(cur, req.refund_method or "cash", req.account_id)
                cur.execute("""
                    INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, note, account_id, shift_id)
                    VALUES (?, 'in', 'Thu đổi hàng', ?, ?, 'order_return', ?, ?, ?, ?)
                """, (
                    cb_code,
                    diff_amount,
                    orig_order["customer_id"],
                    return_id,
                    f"Thu tiền đổi hàng phiếu {return_code}",
                    ret_acc_id,
                    shift_id
                ))
        elif diff_amount < 0:
            refund_amount = abs(diff_amount)
            if req.refund_method in ("cash", "transfer", None):
                cb_code = generate_cashbook_code(cur, "PC-TH")
                ret_acc_id = resolve_payment_account(cur, req.refund_method or "cash", req.account_id)
                cur.execute("""
                    INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, note, account_id, shift_id)
                    VALUES (?, 'out', 'Chi trả hàng', ?, ?, 'order_return', ?, ?, ?, ?)
                """, (
                    cb_code,
                    refund_amount,
                    orig_order["customer_id"],
                    return_id,
                    f"Chi hoàn tiền trả hàng phiếu {return_code}",
                    ret_acc_id,
                    shift_id
                ))
            elif req.refund_method == "debt":
                if orig_order["customer_id"]:
                    cur.execute("UPDATE contacts SET debt = debt - ? WHERE id = ?", (refund_amount, orig_order["customer_id"]))
            elif req.refund_method == "wallet":
                if orig_order["customer_id"]:
                    cur.execute("UPDATE contacts SET spa_wallet_balance = spa_wallet_balance + ? WHERE id = ?", (refund_amount, orig_order["customer_id"]))

        conn.commit()
        conn.close()

        return {
            "success": True,
            "return_id": return_id,
            "code": return_code,
            "exchange_order_id": exchange_order_id,
            "return_total": return_total,
            "exchange_total": exchange_total,
            "diff_amount": diff_amount
        }
    except HTTPException:
        conn.rollback()
        conn.close()
        raise
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/pos/returns")
def list_order_returns(
    search: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: int = 50,
    offset: int = 0
):
    """Danh sách phiếu trả/đổi hàng hỗ trợ tìm kiếm, lọc theo ngày, phân trang."""
    conn = get_db()
    cur = conn.cursor()

    where_clauses = ["1=1"]
    params = []

    if search:
        s_term = f"%{search.strip()}%"
        where_clauses.append("(ret.code LIKE ? OR orig.code LIKE ? OR c.name LIKE ? OR c.phone LIKE ?)")
        params.extend([s_term, s_term, s_term, s_term])

    if from_date:
        where_clauses.append("ret.created_at >= ?")
        params.append(f"{from_date.strip()} 00:00:00")

    if to_date:
        where_clauses.append("ret.created_at <= ?")
        params.append(f"{to_date.strip()} 23:59:59")

    where_sql = " AND ".join(where_clauses)

    count_sql = f"""
    SELECT COUNT(*)
    FROM order_returns ret
    LEFT JOIN orders orig ON ret.original_order_id = orig.id
    LEFT JOIN contacts c ON ret.customer_id = c.id
    WHERE {where_sql}
    """
    cur.execute(count_sql, params)
    total = cur.fetchone()[0]

    sql = f"""
    SELECT 
        ret.*,
        orig.code as original_order_code,
        exc.code as exchange_order_code,
        c.name as customer_name,
        c.phone as customer_phone,
        s.name as staff_name,
        (SELECT COUNT(*) FROM order_return_items WHERE return_id = ret.id) as return_items_count
    FROM order_returns ret
    LEFT JOIN orders orig ON ret.original_order_id = orig.id
    LEFT JOIN orders exc ON ret.exchange_order_id = exc.id
    LEFT JOIN contacts c ON ret.customer_id = c.id
    LEFT JOIN staff s ON ret.staff_id = s.id
    WHERE {where_sql}
    ORDER BY ret.id DESC
    LIMIT ? OFFSET ?
    """
    list_params = list(params) + [limit, offset]
    cur.execute(sql, list_params)
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    return {
        "total": total,
        "returns": rows,
        "items": rows
    }


@router.get("/api/pos/returns/{code}")
def get_order_return_detail(code: str):
    """Chi tiết 1 phiếu trả/đổi hàng kèm danh sách món trả và món đổi."""
    conn = get_db()
    cur = conn.cursor()
    param_id = int(code) if code.isdigit() else -1

    cur.execute("""
    SELECT 
        ret.*,
        orig.code as original_order_code,
        orig.final_amount as original_order_total,
        orig.created_at as original_order_created_at,
        exc.code as exchange_order_code,
        c.name as customer_name,
        c.phone as customer_phone,
        c.address as customer_address,
        s.name as staff_name
    FROM order_returns ret
    LEFT JOIN orders orig ON ret.original_order_id = orig.id
    LEFT JOIN orders exc ON ret.exchange_order_id = exc.id
    LEFT JOIN contacts c ON ret.customer_id = c.id
    LEFT JOIN staff s ON ret.staff_id = s.id
    WHERE ret.code = ? OR ret.id = ?
    """, (code, param_id))
    ret_row = cur.fetchone()
    if not ret_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Không tìm thấy phiếu trả hàng")

    ret_data = dict(ret_row)

    # Return items
    cur.execute("""
    SELECT ori.*, p.name as product_name, p.code as product_code, p.unit, p.type as product_type
    FROM order_return_items ori
    LEFT JOIN products p ON ori.product_id = p.id
    WHERE ori.return_id = ?
    ORDER BY ori.id ASC
    """, (ret_data["id"],))
    ret_data["return_items"] = [dict(r) for r in cur.fetchall()]

    # Exchange items (nếu có exchange_order_id)
    if ret_data.get("exchange_order_id"):
        cur.execute("""
        SELECT oi.*, p.name as product_name, p.code as product_code, COALESCE(NULLIF(oi.unit, ''), p.unit) as unit, p.type as product_type
        FROM order_items oi
        LEFT JOIN products p ON oi.product_id = p.id
        WHERE oi.order_id = ?
        ORDER BY oi.id ASC
        """, (ret_data["exchange_order_id"],))
        ret_data["exchange_items"] = [dict(r) for r in cur.fetchall()]
    else:
        ret_data["exchange_items"] = []

    conn.close()
    return ret_data



# --- APIs ---



@router.get("/api/staff")
def list_staff():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT id, name, phone, role, commission_rate, is_active, created_at,
               username, device_code, employee_code,
               (CASE WHEN username IS NOT NULL AND TRIM(username) != '' AND password_hash IS NOT NULL THEN 1 ELSE 0 END) as has_account
        FROM staff ORDER BY id ASC
    """)
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows

# Ban hang (POS)
@router.post("/api/orders")
def create_order(req: OrderCreate, user=Depends(require_permission("pos.sell"))):
    conn = get_db()
    cur = conn.cursor()
    try:
        total_amount = sum(item.quantity * item.price for item in req.items)

        # Xử lý Ví Topup Spa (nếu khách chọn dùng ví hoặc có yêu cầu trừ ví)
        wallet_deduction = 0.0
        if req.customer_id and (req.use_spa_wallet or (req.spa_wallet_amount and req.spa_wallet_amount > 0)):
            # Tính T_spa: Tổng tiền dịch vụ spa/grooming (type == 'service' và KHÔNG thuộc nhóm khách sạn / phòng lưu trú)
            t_spa = 0.0
            hotel_keywords = ["hotel", "khách sạn", "khach san", "lưu trú", "luu tru", "phòng", "phong"]
            for item in req.items:
                cur.execute("SELECT type, category FROM products WHERE id = ?", (item.product_id,))
                p_row = cur.fetchone()
                if p_row and p_row["type"] == "service":
                    cat = (p_row["category"] or "").lower()
                    if not any(k in cat for k in hotel_keywords):
                        t_spa += (item.quantity * item.price)

            cur.execute("SELECT spa_wallet_balance FROM contacts WHERE id = ?", (req.customer_id,))
            c_row = cur.fetchone()
            b_balance = c_row["spa_wallet_balance"] if c_row and c_row["spa_wallet_balance"] else 0.0

            # U = min(B, T_spa)
            max_usable = min(b_balance, t_spa)
            if req.spa_wallet_amount and req.spa_wallet_amount > 0:
                wallet_deduction = min(req.spa_wallet_amount, max_usable)
            else:
                wallet_deduction = max_usable

        # Multi-VAT cho từng item (tính trước final_amount để cộng khi bật checkbox add_vat)
        discount_ratio = (req.discount / total_amount) if (total_amount > 0 and req.discount > 0) else 0.0
        discount_ratio = min(1.0, discount_ratio)
        total_vat_amount = 0.0
        item_vat_data = []
        for item in req.items:
            item_vat_rate = float(item.vat_rate or 0.0)
            item_sub = item.quantity * item.price
            item_net = item_sub * (1.0 - discount_ratio)
            item_vat = round(item_net * (item_vat_rate / 100.0), 2) if item_vat_rate > 0 else 0.0
            total_vat_amount += item_vat
            item_vat_data.append((item_vat_rate, item_vat))

        vat_amount = round(total_vat_amount, 2)
        added_vat_amount = vat_amount if req.add_vat else 0.0

        shipping_fee = max(0.0, float(req.shipping_fee or 0.0))
        final_amount = round(max(0.0, total_amount - req.discount - wallet_deduction + shipping_fee + added_vat_amount), 2)
        actual_paid = min(req.paid_amount, final_amount) if req.paid_amount > 0 else 0.0
        debt_amount = round(max(0.0, final_amount - actual_paid), 2)
        
        code = generate_document_code(cur, "order")

        shift_id = req.shift_id
        if not shift_id and user and "id" in user:
            cur.execute("SELECT id FROM shifts WHERE cashier_id = ? AND status = 'open' LIMIT 1", (user["id"],))
            s_row = cur.fetchone()
            if s_row:
                shift_id = s_row["id"]

        if not shift_id:
            role = user.get("role", "") if user else ""
            if role not in ("owner", "admin"):
                from dependencies import check_permission
                if not user or not check_permission(user["id"], role, "shifts.bypass"):
                    raise HTTPException(status_code=400, detail="Bạn chưa mở ca làm việc. Vui lòng mở ca trước khi bán hàng.")

        effective_staff_id = req.staff_id
        if user and user.get("id"):
            if not effective_staff_id or effective_staff_id == 1:
                effective_staff_id = user["id"]
        if not effective_staff_id:
            effective_staff_id = 1

        from services.commission import calc_order_commission
        commission_amount = calc_order_commission(cur, effective_staff_id, total_amount, req.discount)

        warehouse_id = req.warehouse_id or 1
        user_name = (user.get("name") if isinstance(user, dict) else None) or "Quản trị viên"

        # Kiểm tra tùy chọn Chặn bán âm tồn kho (block_negative_stock)
        cur.execute("SELECT value FROM settings WHERE key = 'block_negative_stock'")
        _bns_row = cur.fetchone()
        if _bns_row and str(_bns_row["value"]) == "1":
            _needed_by_pid = {}
            _pname_by_pid = {}
            for item in req.items:
                ratio = float(item.unit_ratio or 1)
                if ratio <= 0:
                    ratio = 1.0
                base_qty = round(item.quantity * ratio, 4)
                cur.execute("SELECT id, name, type, stock, code FROM products WHERE id = ?", (item.product_id,))
                _pr = cur.fetchone()
                if not _pr:
                    continue
                if _pr["type"] == "product":
                    _needed_by_pid[_pr["id"]] = _needed_by_pid.get(_pr["id"], 0.0) + base_qty
                    _pname_by_pid[_pr["id"]] = _pr["name"]
                elif _pr["type"] == "combo":
                    cur.execute("""
                        SELECT ci.product_id, ci.quantity as component_qty, p.name, p.type
                        FROM combo_items ci
                        JOIN combos c ON ci.combo_id = c.id
                        JOIN products p ON p.id = ci.product_id
                        WHERE c.code = ? AND COALESCE(c.is_active, 1) = 1
                    """, (_pr["code"],))
                    for _comp in cur.fetchall():
                        if _comp["type"] == "product":
                            _cid = _comp["product_id"]
                            _needed_by_pid[_cid] = _needed_by_pid.get(_cid, 0.0) + (_comp["component_qty"] * base_qty)
                            _pname_by_pid[_cid] = _comp["name"]
            for _pid, _req_qty in _needed_by_pid.items():
                cur.execute("SELECT stock FROM products WHERE id = ?", (_pid,))
                _sr = cur.fetchone()
                _avail = float(_sr["stock"] or 0.0) if _sr else 0.0
                if _avail < _req_qty:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Sản phẩm '{_pname_by_pid.get(_pid, _pid)}' không đủ tồn kho (Tồn: {_avail:g}, Cần: {_req_qty:g}). Hệ thống đang bật chặn bán âm!"
                    )

        cur.execute("""
        INSERT INTO orders (code, customer_id, staff_id, total_amount, discount, shipping_fee, final_amount, paid_amount, debt_amount, commission_amount, note, shift_id, spa_wallet_deduction, warehouse_id, created_by, vat_amount)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (code, req.customer_id, effective_staff_id, total_amount, req.discount, shipping_fee, final_amount, actual_paid, debt_amount, commission_amount, req.note, shift_id, wallet_deduction, warehouse_id, user_name, vat_amount))
        
        order_id = cur.lastrowid

        # Cấn trừ số dư ví Spa & ghi nhận lịch sử spa_wallet_transactions
        if wallet_deduction > 0 and req.customer_id:
            bal_before = b_balance
            bal_after = bal_before - wallet_deduction
            cur.execute("UPDATE contacts SET spa_wallet_balance = ? WHERE id = ?", (bal_after, req.customer_id))
            cur.execute("""
                INSERT INTO spa_wallet_transactions (contact_id, order_id, type, amount, balance_before, balance_after, note)
                VALUES (?, ?, 'spend', ?, ?, ?, ?)
            """, (req.customer_id, order_id, wallet_deduction, bal_before, bal_after, f"Trừ ví dịch vụ Spa cho đơn hàng {code}"))

        for idx, item in enumerate(req.items):
            subtotal = item.quantity * item.price
            # Quy doi don vi ban: quantity/price theo don vi da chon (vd Thung), ton kho tru theo don vi co ban
            ratio = float(item.unit_ratio or 1)
            if ratio <= 0:
                ratio = 1.0
            base_qty = round(item.quantity * ratio, 4)
            it_vat_r, it_vat_a = item_vat_data[idx]
            cur.execute("""
            INSERT INTO order_items (order_id, product_id, quantity, price, subtotal, unit, unit_ratio, vat_rate, vat_amount)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (order_id, item.product_id, item.quantity, item.price, subtotal, item.unit, ratio, it_vat_r, it_vat_a))

            cur.execute("SELECT type FROM products WHERE id = ?", (item.product_id,))
            prod_type = cur.fetchone()

            if prod_type and prod_type["type"] == "combo":
                cur.execute("""
                SELECT ci.product_id, ci.quantity as component_qty
                FROM combo_items ci
                JOIN combos c ON ci.combo_id = c.id
                WHERE c.code = (SELECT code FROM products WHERE id = ? AND type = 'combo')
                AND c.is_active = 1
                """, (item.product_id,))
                combo_components = cur.fetchall()

                for comp in combo_components:
                    comp_id = comp["product_id"]
                    comp_qty = comp["component_qty"] * base_qty

                    cur.execute("UPDATE products SET stock = stock - ? WHERE id = ? AND type != 'service'", (comp_qty, comp_id))
                    cur.execute("""
                    INSERT INTO product_inventory (warehouse_id, product_id, quantity, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(warehouse_id, product_id) DO UPDATE SET
                        quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP
                    """, (warehouse_id, comp_id, -comp_qty, comp_qty))

                    cur.execute("""
                    SELECT b.ingredient_id, b.quantity, i.type as ingredient_type
                    FROM product_bom b
                    JOIN ingredients i ON b.ingredient_id = i.id
                    WHERE b.product_id = ?
                    """, (comp_id,))
                    bom_rows = cur.fetchall()
                    for bom in bom_rows:
                        if bom["ingredient_type"] == 'SERVICE':
                            continue
                        total_consumed = bom["quantity"] * comp_qty
                        cur.execute("""
                        INSERT INTO inventory (warehouse_id, ingredient_id, quantity, updated_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(warehouse_id, ingredient_id) DO UPDATE SET
                            quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP
                        """, (warehouse_id, bom["ingredient_id"], -total_consumed, total_consumed))
                        cur.execute("SELECT quantity FROM inventory WHERE warehouse_id = ? AND ingredient_id = ?", (warehouse_id, bom["ingredient_id"]))
                        bal_row = cur.fetchone()
                        balance_after = bal_row["quantity"] if bal_row else 0
                        cur.execute("""
                        INSERT INTO inventory_logs (ingredient_id, warehouse_id, change_type, quantity, balance_after, order_id, order_code, note)
                        VALUES (?, ?, 'SALE', ?, ?, ?, ?, ?)
                        """, (bom["ingredient_id"], warehouse_id, -total_consumed, balance_after, order_id, code, f"Combo {code} - thanh phan"))

                cur.execute("""
                INSERT INTO inventory_logs (ingredient_id, warehouse_id, change_type, quantity, balance_after, order_id, order_code, note)
                VALUES (?, ?, 'COMBO_SALE', ?, ?, ?, ?, ?)
                """, (None, warehouse_id, item.quantity, 0, order_id, code, f"Ban combo {code} x{item.quantity}"))

            else:
                cur.execute("UPDATE products SET stock = stock - ? WHERE id = ? AND type != 'service'", (base_qty, item.product_id))
                cur.execute("""
                INSERT INTO product_inventory (warehouse_id, product_id, quantity, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(warehouse_id, product_id) DO UPDATE SET
                    quantity = quantity - ?,
                    updated_at = CURRENT_TIMESTAMP
                """, (warehouse_id, item.product_id, -base_qty, base_qty))

                cur.execute("""
                SELECT b.ingredient_id, b.quantity, i.type as ingredient_type
                FROM product_bom b
                JOIN ingredients i ON b.ingredient_id = i.id
                WHERE b.product_id = ?
                """, (item.product_id,))
                bom_rows = cur.fetchall()

                for bom in bom_rows:
                    if bom["ingredient_type"] == 'SERVICE':
                        continue
                    total_consumed = bom["quantity"] * base_qty
                    cur.execute("""
                    INSERT INTO inventory (warehouse_id, ingredient_id, quantity, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(warehouse_id, ingredient_id) DO UPDATE SET
                        quantity = quantity - ?,
                        updated_at = CURRENT_TIMESTAMP
                    """, (warehouse_id, bom["ingredient_id"], -total_consumed, total_consumed))
                    cur.execute("SELECT quantity FROM inventory WHERE warehouse_id = ? AND ingredient_id = ?", (warehouse_id, bom["ingredient_id"]))
                    bal_row = cur.fetchone()
                    balance_after = bal_row["quantity"] if bal_row else 0
                    cur.execute("""
                    INSERT INTO inventory_logs (ingredient_id, warehouse_id, change_type, quantity, balance_after, order_id, order_code, note)
                    VALUES (?, ?, 'SALE', ?, ?, ?, ?, ?)
                    """, (bom["ingredient_id"], warehouse_id, -total_consumed, balance_after, order_id, code, f"Ban {item.quantity} {item.product_id}"))

        if debt_amount > 0:
            if not req.customer_id or req.customer_id == 1:
                raise HTTPException(status_code=400, detail="Khách lẻ không thể ghi nợ. Vui lòng chọn hoặc thêm khách hàng để lưu công nợ đơn hàng.")
            cur.execute("UPDATE contacts SET debt = debt + ? WHERE id = ?", (debt_amount, req.customer_id))

        if actual_paid > 0:
            cb_code = generate_cashbook_code(cur, "PT-BH")
            ship_str = f" (Gồm phí ship: {int(shipping_fee):,} đ)" if shipping_fee > 0 else ""
            if req.payments:
                # Thanh toán tách nhiều hình thức: ghi 1 dòng order_payments/cashbook cho mỗi hình thức
                total_split = sum(p.amount for p in req.payments if p.amount > 0)
                for p in req.payments:
                    if p.amount <= 0:
                        continue
                    p_amt = p.amount
                    if total_split > actual_paid and total_split > 0:
                        p_amt = round(p.amount * (actual_paid / total_split))
                    p_acc_id = resolve_payment_account(cur, p.method, p.account_id)
                    cur.execute("""
                    INSERT INTO order_payments (order_id, method, amount, account_id)
                    VALUES (?, ?, ?, ?)
                    """, (order_id, p.method, p_amt, p_acc_id))
                    sub_cb_code = generate_cashbook_code(cur, "PT-BH")
                    cur.execute("""
                    INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, note, account_id, shift_id)
                    VALUES (?, 'in', 'Thu tien ban hang', ?, ?, 'order', ?, ?, ?, ?)
                    """, (sub_cb_code, p_amt, req.customer_id, order_id, f"Thu tien don {code} ({p.method}){ship_str}", p_acc_id, shift_id))
            else:
                acc_id = getattr(req, "account_id", None)
                pay_method = getattr(req, "payment_method", None) or "cash"
                # Chuyển khoản/thẻ phải chọn tài khoản đúng loại; tiền mặt vào két. Không tự rơi vào tài khoản mặc định.
                acc_id = resolve_payment_account(cur, pay_method, acc_id)

                cur.execute("""
                INSERT INTO order_payments (order_id, method, amount, account_id)
                VALUES (?, ?, ?, ?)
                """, (order_id, pay_method, actual_paid, acc_id))
                cur.execute("""
                INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, note, account_id, shift_id)
                VALUES (?, 'in', 'Thu tien ban hang', ?, ?, 'order', ?, ?, ?, ?)
                """, (cb_code, actual_paid, req.customer_id, order_id, f"Thu tien don {code} ({pay_method}){ship_str}", acc_id, shift_id))

        # Tích điểm và thăng hạng tự động (Loyalty / Points / Auto-upgrade)
        points_earned = 0
        current_points = 0
        tier_upgraded = None

        if req.customer_id:
            cur.execute("""
                SELECT c.id, c.points, c.segment_id, cs.allow_points, cs.name as segment_name
                FROM contacts c
                LEFT JOIN customer_segments cs ON c.segment_id = cs.id
                WHERE c.id = ?
            """, (req.customer_id,))
            cust_row = cur.fetchone()

            if cust_row:
                cust_points = cust_row["points"] or 0
                allow_pts = cust_row["allow_points"]
                # Khách chưa gắn phân hạng (allow_pts is None) hoặc allow_points == 1 thì cho phép tích điểm
                can_earn_points = (allow_pts is None or allow_pts == 1)

                if can_earn_points and actual_paid > 0:
                    cur.execute("SELECT value FROM settings WHERE key = 'points_exchange_rate'")
                    sett_row = cur.fetchone()
                    try:
                        rate = float(sett_row["value"]) if sett_row and sett_row["value"] else 1000.0
                    except (ValueError, TypeError):
                        rate = 1000.0
                    if rate <= 0:
                        rate = 1000.0

                    points_earned = int(actual_paid // rate)
                    current_points = cust_points + points_earned
                    cur.execute("UPDATE contacts SET points = ? WHERE id = ?", (current_points, req.customer_id))
                    cur.execute("UPDATE orders SET points_earned = ? WHERE id = ?", (points_earned, order_id))

                    # Xét thăng hạng tự động
                    from services.loyalty import apply_tier_by_points
                    tier_upgraded = apply_tier_by_points(cur, req.customer_id, current_points)
                else:
                    current_points = cust_points

        conn.commit()
    except HTTPException:
        # Lỗi nghiệp vụ (400/403/404) giữ nguyên mã và thông báo, không bọc lại
        conn.rollback()
        conn.close()
        raise
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=400, detail=str(e))
    conn.close()
    try:  # Bao don moi len dien thoai (gui o nen sau khi tra response, loi khong anh huong don)
        from services.web_push import queue_new_order
        queue_new_order(code, final_amount, user_name, user.get("id") if isinstance(user, dict) else None)
    except Exception:
        logger.warning("Khong xep hang thong bao don moi", exc_info=True)
    return {
        "status": "ok",
        "order_code": code,
        "order_id": order_id,
        "total_amount": total_amount,
        "spa_wallet_deduction": wallet_deduction,
        "final_amount": final_amount,
        "points_earned": points_earned,
        "current_points": current_points,
        "tier_upgraded": tier_upgraded
    }

@router.delete("/api/orders/{code}")
def delete_order(code: str, user=Depends(require_role("owner"))):
    """
    Xoa/Huy don hang ban:
    - Hoan lai ton kho san pham (products, product_inventory)
    - Hoan lai ton kho nguyen lieu BOM (inventory, inventory_logs)
    - Tru lai cong no khach hang neu co no
    - Xoa phiếu thu tien trong so quỹ (cashbook)
    - Xoa chi tiet order_items va don orders
    """
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM orders WHERE code = ?", (code,))
        order = cur.fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Khong tim thay don hang")
        
        order_id = order["id"]
        customer_id = order["customer_id"]
        debt_amount = order["debt_amount"] or 0

        cur.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,))
        items = cur.fetchall()

        warehouse_id = order["warehouse_id"] if "warehouse_id" in order.keys() and order["warehouse_id"] else 1

        for item in items:
            prod_id = item["product_id"]
            # Hoan tra theo don vi co ban: nhan he so quy doi da chot luc ban
            qty = item["quantity"] * (float(item["unit_ratio"] or 1) if "unit_ratio" in item.keys() else 1.0)

            cur.execute("SELECT type FROM products WHERE id = ?", (prod_id,))
            p_type_row = cur.fetchone()
            p_type = p_type_row["type"] if p_type_row else "product"

            if p_type == "combo":
                cur.execute("""
                    SELECT ci.product_id, ci.quantity as component_qty
                    FROM combo_items ci
                    JOIN combos c ON ci.combo_id = c.id
                    WHERE c.code = (SELECT code FROM products WHERE id = ? AND type = 'combo')
                      AND c.is_active = 1
                """, (prod_id,))
                combo_components = cur.fetchall()
                for comp in combo_components:
                    comp_id = comp["product_id"]
                    comp_qty = comp["component_qty"] * qty
                    cur.execute("UPDATE products SET stock = stock + ? WHERE id = ? AND type != 'service'", (comp_qty, comp_id))
                    cur.execute("""
                        INSERT INTO product_inventory (warehouse_id, product_id, quantity, updated_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(warehouse_id, product_id) DO UPDATE SET
                            quantity = quantity + ?, updated_at = CURRENT_TIMESTAMP
                    """, (warehouse_id, comp_id, comp_qty, comp_qty))

                    cur.execute("""
                        SELECT b.ingredient_id, b.quantity, i.type as ingredient_type
                        FROM product_bom b
                        JOIN ingredients i ON b.ingredient_id = i.id
                        WHERE b.product_id = ?
                    """, (comp_id,))
                    bom_rows = cur.fetchall()
                    for bom in bom_rows:
                        if bom["ingredient_type"] == 'SERVICE':
                            continue
                        total_consumed = bom["quantity"] * comp_qty
                        cur.execute("""
                            INSERT INTO inventory (warehouse_id, ingredient_id, quantity, updated_at)
                            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                            ON CONFLICT(warehouse_id, ingredient_id) DO UPDATE SET
                                quantity = quantity + ?, updated_at = CURRENT_TIMESTAMP
                        """, (warehouse_id, bom["ingredient_id"], total_consumed, total_consumed))
            else:
                cur.execute("UPDATE products SET stock = stock + ? WHERE id = ? AND type != 'service'", (qty, prod_id))
                cur.execute("""
                    INSERT INTO product_inventory (warehouse_id, product_id, quantity, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(warehouse_id, product_id) DO UPDATE SET
                        quantity = quantity + ?, updated_at = CURRENT_TIMESTAMP
                """, (warehouse_id, prod_id, qty, qty))

                cur.execute("""
                    SELECT b.ingredient_id, b.quantity, i.type as ingredient_type
                    FROM product_bom b
                    JOIN ingredients i ON b.ingredient_id = i.id
                    WHERE b.product_id = ?
                """, (prod_id,))
                bom_rows = cur.fetchall()

                for bom in bom_rows:
                    if bom["ingredient_type"] == 'SERVICE':
                        continue
                    total_consumed = bom["quantity"] * qty
                    cur.execute("""
                        INSERT INTO inventory (warehouse_id, ingredient_id, quantity, updated_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(warehouse_id, ingredient_id) DO UPDATE SET
                            quantity = quantity + ?, updated_at = CURRENT_TIMESTAMP
                    """, (warehouse_id, bom["ingredient_id"], total_consumed, total_consumed))

        cur.execute("DELETE FROM inventory_logs WHERE order_id = ? OR order_code = ?", (order_id, code))

        if debt_amount > 0 and customer_id:
            cur.execute("UPDATE contacts SET debt = MAX(0, debt - ?) WHERE id = ?", (debt_amount, customer_id))

        # Hoàn trả số dư ví Spa nếu đơn có trừ ví
        wallet_deduction = order["spa_wallet_deduction"] or 0.0
        if wallet_deduction > 0 and customer_id:
            cur.execute("SELECT spa_wallet_balance FROM contacts WHERE id = ?", (customer_id,))
            c_row = cur.fetchone()
            bal_before = c_row["spa_wallet_balance"] if c_row and c_row["spa_wallet_balance"] else 0.0
            bal_after = bal_before + wallet_deduction
            cur.execute("UPDATE contacts SET spa_wallet_balance = ? WHERE id = ?", (bal_after, customer_id))
            cur.execute("""
                INSERT INTO spa_wallet_transactions (contact_id, order_id, type, amount, balance_before, balance_after, note)
                VALUES (?, ?, 'refund', ?, ?, ?, ?)
            """, (customer_id, order_id, wallet_deduction, bal_before, bal_after, f"Hoàn tiền trừ ví do hủy đơn hàng {code}"))

        # Thu hồi điểm tích lũy & hạ hạng thành viên nếu đủ điều kiện
        pts_earned = int(order["points_earned"] or 0) if "points_earned" in order.keys() else 0
        if pts_earned > 0 and customer_id:
            cur.execute("SELECT points, segment_id FROM contacts WHERE id = ?", (customer_id,))
            c_pts_row = cur.fetchone()
            if c_pts_row:
                cur_pts = c_pts_row["points"] or 0
                new_pts = max(0, cur_pts - pts_earned)
                cur.execute("UPDATE contacts SET points = ? WHERE id = ?", (new_pts, customer_id))

                # Tự động hạ hạng nếu điểm mới dưới ngưỡng hạng hiện tại
                from services.loyalty import apply_tier_by_points
                apply_tier_by_points(cur, customer_id, new_pts)

        cur.execute("DELETE FROM cashbook WHERE ref_type = 'order' AND ref_id = ?", (order_id,))

        cur.execute("DELETE FROM order_payments WHERE order_id = ?", (order_id,))
        cur.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
        cur.execute("DELETE FROM orders WHERE id = ?", (order_id,))

        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=400, detail=str(e))
    conn.close()
    return {"status": "ok", "message": f"Đã xóa đơn hàng {code} thành công"}

@router.put("/api/orders/{code}")
def update_order(code: str, req: OrderUpdate, user=Depends(require_permission("pos.edit_delete_order"))):
    """
    Sua don hang: Cap nhat thong tin khach, nhan vien, ghi chu, thanh toán / cong no.
    Neu co cap nhat danh sach items: hoan kho cũ, áp dụng kho moi.
    """
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM orders WHERE code = ?", (code,))
        order = cur.fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Khong tim thay don hang")
        
        order_id = order["id"]
        old_customer_id = order["customer_id"]
        old_debt = order["debt_amount"] or 0
        old_paid = order["paid_amount"] or 0
        old_final = order["final_amount"] or 0
        warehouse_id = order["warehouse_id"] if "warehouse_id" in order.keys() and order["warehouse_id"] else (req.warehouse_id or 1)

        new_customer_id = req.customer_id if req.customer_id is not None else old_customer_id
        new_staff_id = req.staff_id if req.staff_id is not None else order["staff_id"]
        new_note = req.note if req.note is not None else order["note"]
        new_discount = req.discount if req.discount is not None else order["discount"]

        if req.items is not None:
            cur.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,))
            old_items = cur.fetchall()
            for oitem in old_items:
                old_base_qty = oitem["quantity"] * (float(oitem["unit_ratio"] or 1) if "unit_ratio" in oitem.keys() else 1.0)
                cur.execute("SELECT type FROM products WHERE id = ?", (oitem["product_id"],))
                p_type_row = cur.fetchone()
                p_type = p_type_row["type"] if p_type_row else "product"

                if p_type == "combo":
                    cur.execute("""
                        SELECT ci.product_id, ci.quantity as component_qty
                        FROM combo_items ci
                        JOIN combos c ON ci.combo_id = c.id
                        WHERE c.code = (SELECT code FROM products WHERE id = ? AND type = 'combo')
                          AND c.is_active = 1
                    """, (oitem["product_id"],))
                    combo_components = cur.fetchall()
                    for comp in combo_components:
                        comp_id = comp["product_id"]
                        comp_qty = comp["component_qty"] * old_base_qty
                        cur.execute("UPDATE products SET stock = stock + ? WHERE id = ? AND type != 'service'", (comp_qty, comp_id))
                        cur.execute("""
                            INSERT INTO product_inventory (warehouse_id, product_id, quantity, updated_at)
                            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                            ON CONFLICT(warehouse_id, product_id) DO UPDATE SET
                                quantity = quantity + ?, updated_at = CURRENT_TIMESTAMP
                        """, (warehouse_id, comp_id, comp_qty, comp_qty))

                        cur.execute("""
                            SELECT b.ingredient_id, b.quantity, i.type as ingredient_type
                            FROM product_bom b
                            JOIN ingredients i ON b.ingredient_id = i.id
                            WHERE b.product_id = ?
                        """, (comp_id,))
                        bom_rows = cur.fetchall()
                        for bom in bom_rows:
                            if bom["ingredient_type"] == 'SERVICE':
                                continue
                            total_consumed = bom["quantity"] * comp_qty
                            cur.execute("""
                                INSERT INTO inventory (warehouse_id, ingredient_id, quantity, updated_at)
                                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                                ON CONFLICT(warehouse_id, ingredient_id) DO UPDATE SET
                                    quantity = quantity + ?, updated_at = CURRENT_TIMESTAMP
                            """, (warehouse_id, bom["ingredient_id"], total_consumed, total_consumed))
                else:
                    cur.execute("UPDATE products SET stock = stock + ? WHERE id = ? AND type != 'service'", (old_base_qty, oitem["product_id"]))
                    cur.execute("""
                        INSERT INTO product_inventory (warehouse_id, product_id, quantity, updated_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(warehouse_id, product_id) DO UPDATE SET
                            quantity = quantity + ?, updated_at = CURRENT_TIMESTAMP
                    """, (warehouse_id, oitem["product_id"], old_base_qty, old_base_qty))

                    cur.execute("""
                    SELECT b.ingredient_id, b.quantity, i.type as ingredient_type
                    FROM product_bom b JOIN ingredients i ON b.ingredient_id = i.id WHERE b.product_id = ?
                    """, (oitem["product_id"],))
                    for bom in cur.fetchall():
                        if bom["ingredient_type"] != 'SERVICE':
                            cur.execute("""
                                INSERT INTO inventory (warehouse_id, ingredient_id, quantity, updated_at)
                                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                                ON CONFLICT(warehouse_id, ingredient_id) DO UPDATE SET
                                    quantity = quantity + ?, updated_at = CURRENT_TIMESTAMP
                            """, (warehouse_id, bom["ingredient_id"], bom["quantity"] * old_base_qty, bom["quantity"] * old_base_qty))

            cur.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
            cur.execute("DELETE FROM inventory_logs WHERE order_id = ? OR order_code = ?", (order_id, code))

            total_amount = 0
            for nitem in req.items:
                subtotal = nitem.quantity * nitem.price
                total_amount += subtotal

            eff_discount = new_discount or 0.0
            discount_ratio = (eff_discount / total_amount) if (total_amount > 0 and eff_discount > 0) else 0.0
            discount_ratio = min(1.0, discount_ratio)
            total_vat_amount = 0.0
            item_vat_data = []
            for nitem in req.items:
                item_vat_rate = float(nitem.vat_rate or 0.0)
                item_sub = nitem.quantity * nitem.price
                item_net = item_sub * (1.0 - discount_ratio)
                item_vat = round(item_net * (item_vat_rate / 100.0), 2) if item_vat_rate > 0 else 0.0
                total_vat_amount += item_vat
                item_vat_data.append((item_vat_rate, item_vat))

            vat_amount = round(total_vat_amount, 2)

            for idx, nitem in enumerate(req.items):
                subtotal = nitem.quantity * nitem.price
                n_ratio = float(nitem.unit_ratio or 1)
                if n_ratio <= 0:
                    n_ratio = 1.0
                n_base_qty = round(nitem.quantity * n_ratio, 4)
                it_vat_r, it_vat_a = item_vat_data[idx]
                cur.execute("""
                INSERT INTO order_items (order_id, product_id, quantity, price, subtotal, unit, unit_ratio, vat_rate, vat_amount)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (order_id, nitem.product_id, nitem.quantity, nitem.price, subtotal, nitem.unit, n_ratio, it_vat_r, it_vat_a))

                cur.execute("UPDATE products SET stock = stock - ? WHERE id = ? AND type != 'service'", (n_base_qty, nitem.product_id))
                cur.execute("""
                INSERT INTO product_inventory (warehouse_id, product_id, quantity, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(warehouse_id, product_id) DO UPDATE SET
                    quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP
                """, (warehouse_id, nitem.product_id, -n_base_qty, n_base_qty))

                cur.execute("""
                SELECT b.ingredient_id, b.quantity, i.type as ingredient_type
                FROM product_bom b JOIN ingredients i ON b.ingredient_id = i.id WHERE b.product_id = ?
                """, (nitem.product_id,))
                for bom in cur.fetchall():
                    if bom["ingredient_type"] != 'SERVICE':
                        t_consumed = bom["quantity"] * n_base_qty
                        cur.execute("""
                        INSERT INTO inventory (warehouse_id, ingredient_id, quantity, updated_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(warehouse_id, ingredient_id) DO UPDATE SET
                            quantity = quantity - ?, updated_at = CURRENT_TIMESTAMP
                        """, (warehouse_id, bom["ingredient_id"], -t_consumed, t_consumed))
                        cur.execute("SELECT quantity FROM inventory WHERE warehouse_id = ? AND ingredient_id = ?", (warehouse_id, bom["ingredient_id"]))
                        bal_after = cur.fetchone()["quantity"]
                        cur.execute("""
                        INSERT INTO inventory_logs (ingredient_id, warehouse_id, change_type, quantity, balance_after, order_id, order_code, note)
                        VALUES (?, ?, 'SALE', ?, ?, ?, ?, ?)
                        """, (bom["ingredient_id"], warehouse_id, -t_consumed, bal_after, order_id, code, f"Sua don {code}"))
        else:
            total_amount = order["total_amount"]

        shipping_fee = float(req.shipping_fee) if req.shipping_fee is not None else float(order["shipping_fee"] or 0.0)
        spa_wallet_deduct = float(order["spa_wallet_deduction"] or 0.0)
        old_vat_val = float(order["vat_amount"] or 0.0) if "vat_amount" in order.keys() else 0.0
        old_no_vat = max(0.0, float(order["total_amount"] or 0.0) - float(order["spa_wallet_deduction"] or 0.0) - float(order["discount"] or 0.0) + float(order["shipping_fee"] or 0.0))
        old_was_vat_added = (old_vat_val > 0 and float(order["final_amount"] or 0.0) > old_no_vat + 0.5)
        use_add_vat = req.add_vat if req.add_vat is not None else old_was_vat_added
        if req.add_vat is False and req.items is None:
            new_vat_amount = 0.0
            cur.execute("UPDATE order_items SET vat_rate = 0, vat_amount = 0 WHERE order_id = ?", (order_id,))
        else:
            new_vat_amount = vat_amount if req.items is not None else old_vat_val
        eff_added_vat = new_vat_amount if use_add_vat else 0.0
        final_amount = round(max(0.0, total_amount - spa_wallet_deduct - (new_discount or 0.0) + shipping_fee + eff_added_vat), 2)
        new_paid = req.paid_amount if req.paid_amount is not None else old_paid
        actual_new_paid = min(new_paid, final_amount) if new_paid > 0 else 0.0
        new_debt = round(max(0.0, final_amount - actual_new_paid), 2)
        from services.commission import calc_order_commission
        new_commission = calc_order_commission(cur, new_staff_id, total_amount, new_discount)
        updater_name = (user.get("name") if isinstance(user, dict) else None) or "Quản trị viên"
        now_vn = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("""
        UPDATE orders 
        SET customer_id = ?, staff_id = ?, total_amount = ?, discount = ?, shipping_fee = ?, final_amount = ?, paid_amount = ?, debt_amount = ?, note = ?, vat_amount = ?, commission_amount = ?, updated_by = ?, updated_at = ?
        WHERE id = ?
        """, (new_customer_id, new_staff_id, total_amount, new_discount, shipping_fee, final_amount, actual_new_paid, new_debt, new_note, new_vat_amount, new_commission, updater_name, now_vn, order_id))

        if old_customer_id == new_customer_id:
            diff_debt = new_debt - old_debt
            if diff_debt != 0 and new_customer_id:
                cur.execute("UPDATE contacts SET debt = MAX(0, debt + ?) WHERE id = ?", (diff_debt, new_customer_id))
        else:
            if old_debt > 0 and old_customer_id:
                cur.execute("UPDATE contacts SET debt = MAX(0, debt - ?) WHERE id = ?", (old_debt, old_customer_id))
            if new_debt > 0 and new_customer_id:
                cur.execute("UPDATE contacts SET debt = debt + ? WHERE id = ?", (new_debt, new_customer_id))

        cur.execute("DELETE FROM cashbook WHERE ref_type = 'order' AND ref_id = ?", (order_id,))
        if actual_new_paid > 0:
            cb_code = generate_cashbook_code(cur, "PT-BH")
            ship_str = f" (Gồm phí ship: {int(shipping_fee):,} đ)" if shipping_fee > 0 else ""
            cur.execute("""
            INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, note)
            VALUES (?, 'in', 'Thu tien ban hang', ?, ?, 'order', ?, ?)
            """, (cb_code, actual_new_paid, new_customer_id, order_id, f"Thu tien don {code} (cap nhat){ship_str}"))

        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=400, detail=str(e))
    conn.close()
    return {"status": "ok", "message": f"Đã cập nhật đơn hàng {code}"}

# Nhap hang (Phieu Mua Hang / Nhap Ton)