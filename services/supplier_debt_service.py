"""Dịch vụ công nợ Nhà cung cấp dùng chung (chuẩn FIFO, tách Quỹ Cty / Cá Nhân).

Quy tắc chuẩn:
1. Tính công nợ cho tất cả đơn CHÍNH THỨC chưa hủy (bao gồm cả đã nhận hàng lẫn chờ nhận/đã cọc):
   - Phiếu nhập (purchases): LOWER(COALESCE(status, '')) NOT IN ('cancelled', 'draft') AND debt_amount > 0
   - Đơn gia công (oem_orders): UPPER(COALESCE(status, '')) NOT IN ('CANCELLED', 'DRAFT') AND remaining_payment > 0
   - Loại bỏ hoàn toàn đơn Nháp (draft/DRAFT) và Đã hủy (cancelled/CANCELLED).
2. Phân quỹ theo đúng fund_source đã chọn trên đơn ('COMPANY' vs khác 'COMPANY').
3. Thứ tự FIFO khi trả nợ gộp: gộp chung PO + OEM, sắp theo ngày tạo tăng dần (created_at ASC, id ASC).
4. Phần tiền dư sau khi cấn trừ hết đơn mới trừ vào nợ đầu kỳ (initial_debt_company / initial_debt_personal).
5. Mọi giao dịch trả nợ gộp đều ghi cashbook_allocations để xóa phiếu chi hoàn tác đúng từng phần.
"""

from typing import Optional, List, Dict, Any
from fastapi import HTTPException
from routers.cashbook import generate_cashbook_code

PO_DEBT_WHERE = "LOWER(COALESCE(p.status, '')) NOT IN ('cancelled', 'draft') AND COALESCE(p.debt_amount, 0) > 0"
OEM_DEBT_WHERE = "UPPER(COALESCE(o.status, '')) NOT IN ('CANCELLED', 'DRAFT') AND COALESCE(o.remaining_payment, 0) > 0"


def fund_company_sql(alias: str = "") -> str:
    col = f"{alias}.fund_source" if alias else "fund_source"
    return f"UPPER(COALESCE({col}, '')) = 'COMPANY'"


def fund_personal_sql(alias: str = "") -> str:
    col = f"{alias}.fund_source" if alias else "fund_source"
    return f"UPPER(COALESCE({col}, '')) != 'COMPANY'"


def is_po_received(status: Optional[str]) -> bool:
    return (status or "").strip().lower() == "received"


def is_po_draft(status: Optional[str]) -> bool:
    return (status or "").strip().lower() == "draft"


def is_po_cancelled(status: Optional[str]) -> bool:
    return (status or "").strip().lower() == "cancelled"


def is_po_payable(status: Optional[str]) -> bool:
    return not is_po_cancelled(status) and not is_po_draft(status)


def is_oem_received(status: Optional[str]) -> bool:
    return (status or "").strip().upper() in ("RECEIVED", "COMPLETED")


def is_oem_draft(status: Optional[str]) -> bool:
    return (status or "").strip().upper() == "DRAFT"


def is_oem_cancelled(status: Optional[str]) -> bool:
    return (status or "").strip().upper() == "CANCELLED"


def is_oem_payable(status: Optional[str]) -> bool:
    return not is_oem_cancelled(status) and not is_oem_draft(status)


def sync_supplier_debt(cur, supplier_id: Optional[int] = None) -> None:
    """Đồng bộ contacts.debt = initial_debt_company + initial_debt_personal + đơn PO/OEM chính thức còn nợ."""
    where_clause = "type = 'supplier' AND id = ?" if supplier_id is not None else "type = 'supplier'"
    params = (supplier_id,) if supplier_id is not None else ()
    cur.execute(
        f"""
        UPDATE contacts
        SET debt = ROUND(
            COALESCE(initial_debt_company, 0) + COALESCE(initial_debt_personal, 0) +
            COALESCE((
                SELECT SUM(p.debt_amount) FROM purchases p
                WHERE p.supplier_id = contacts.id AND {PO_DEBT_WHERE}
            ), 0) +
            COALESCE((
                SELECT SUM(o.remaining_payment) FROM oem_orders o
                WHERE o.partner_id = contacts.id AND {OEM_DEBT_WHERE}
            ), 0),
            2
        )
        WHERE {where_clause}
        """,
        params,
    )


def list_eligible_supplier_debt_orders(
    cur, supplier_id: int, fund_source: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Lấy danh sách đơn PO + OEM chính thức (chưa hủy, không phải nháp) còn nợ của NCC, sắp theo FIFO (created_at ASC, id ASC)."""
    po_fund_sql = ""
    oem_fund_sql = ""
    if fund_source is not None:
        is_company = fund_source.upper() == "COMPANY"
        po_fund_sql = f" AND {fund_company_sql('p') if is_company else fund_personal_sql('p')}"
        oem_fund_sql = f" AND {fund_company_sql('o') if is_company else fund_personal_sql('o')}"

    cur.execute(
        f"""
        SELECT
            p.id, p.code, p.created_at, p.total_amount, p.paid_amount, p.debt_amount, p.status,
            'PURCHASE' as order_type,
            p.vat_rate, p.vat_amount,
            CASE WHEN {fund_company_sql('p')} THEN 'COMPANY' ELSE 'PERSONAL' END as fund_source,
            CASE WHEN (p.vat_rate > 0 OR p.vat_amount > 0) THEN 1 ELSE 0 END as has_vat
        FROM purchases p
        WHERE p.supplier_id = ? AND {PO_DEBT_WHERE}{po_fund_sql}
        ORDER BY COALESCE(p.created_at, '') ASC, p.id ASC
        """,
        (supplier_id,),
    )
    po_orders = [dict(r) for r in cur.fetchall()]

    cur.execute(
        f"""
        SELECT
            o.id, o.code, o.created_at, o.total_final_amount as total_amount, o.deposit_amount as paid_amount,
            o.remaining_payment as debt_amount, o.status,
            'OEM' as order_type,
            o.vat_percent as vat_rate, 0 as vat_amount,
            CASE WHEN {fund_company_sql('o')} THEN 'COMPANY' ELSE 'PERSONAL' END as fund_source,
            CASE WHEN (o.vat_percent > 0) THEN 1 ELSE 0 END as has_vat
        FROM oem_orders o
        WHERE o.partner_id = ? AND {OEM_DEBT_WHERE}{oem_fund_sql}
        ORDER BY COALESCE(o.created_at, '') ASC, o.id ASC
        """,
        (supplier_id,),
    )
    oem_orders = [dict(r) for r in cur.fetchall()]

    combined = po_orders + oem_orders
    combined.sort(key=lambda o: (o.get("created_at") or "", int(o.get("id") or 0)))
    return combined


def execute_supplier_debt_payment(
    cur,
    *,
    supplier_id: int,
    amount: float,
    fund_source: str = "COMPANY",
    account_id: Optional[int] = None,
    payment_date: Optional[str] = None,
    note: Optional[str] = None,
    user_name: str = "Quản trị viên",
) -> Dict[str, Any]:
    """Thực thi thanh toán nợ gộp NCC theo FIFO (PO + OEM gộp theo ngày tạo -> nợ đầu kỳ) + ghi Sổ Quỹ & Allocations."""
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Số tiền thanh toán phải lớn hơn 0")

    cur.execute(
        "SELECT id, name, debt, initial_debt_company, initial_debt_personal FROM contacts WHERE id = ? AND type = 'supplier'",
        (supplier_id,),
    )
    supp = cur.fetchone()
    if not supp:
        raise HTTPException(status_code=404, detail="Không tìm thấy nhà cung cấp")

    norm_fund = (fund_source or "COMPANY").strip().upper()
    if norm_fund not in ("COMPANY", "PERSONAL"):
        norm_fund = "PERSONAL"
    is_company = norm_fund == "COMPANY"
    fund_label = "Quỹ Công Ty" if is_company else "Quỹ Cá Nhân"

    target_orders = list_eligible_supplier_debt_orders(cur, supplier_id, fund_source=norm_fund)
    total_basket_debt = sum(float(o["debt_amount"] or 0.0) for o in target_orders)

    init_c = float(supp["initial_debt_company"] or 0.0)
    init_p = float(supp["initial_debt_personal"] or 0.0)
    init_fund_debt = init_c if is_company else init_p
    total_allowed_debt = round(total_basket_debt + init_fund_debt, 2)

    if total_allowed_debt <= 0:
        raise HTTPException(
            status_code=400,
            detail=f"Nhà cung cấp này hiện không có công nợ đã nhận hàng hoặc nợ đầu kỳ nào thuộc {fund_label}",
        )

    if amount > total_allowed_debt + 1.0:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Số tiền thanh toán ({amount:,.0f} đ) vượt quá tổng nợ thuộc {fund_label} "
                f"({total_allowed_debt:,.0f} đ). Vui lòng nhập tối đa {total_allowed_debt:,.0f} đ."
            ),
        )

    rem = float(amount)
    if abs(total_allowed_debt - rem) <= 1.0:
        rem = total_allowed_debt

    allocated_codes = []
    allocated_order_count = 0
    allocations = []  # (order_type: PURCHASE|OEM|INITIAL_DEBT, order_id, amount)

    for o in target_orders:
        if rem <= 0:
            break
        o_debt = float(o["debt_amount"] or 0.0)
        alloc = min(rem, o_debt)
        if (o_debt - alloc) <= 1.0:
            alloc = o_debt
        rem -= alloc
        if alloc <= 0:
            continue

        allocated_order_count += 1
        allocated_codes.append(o["code"])
        if o["order_type"] == "PURCHASE":
            new_po_debt = max(0.0, o_debt - alloc)
            if new_po_debt <= 1.0:
                new_po_debt = 0.0
            cur.execute(
                "UPDATE purchases SET debt_amount = ?, paid_amount = paid_amount + ? WHERE id = ?",
                (new_po_debt, alloc, o["id"]),
            )
            allocations.append(("PURCHASE", o["id"], alloc))
        else:
            new_remaining = max(0.0, o_debt - alloc)
            if new_remaining <= 1.0:
                new_remaining = 0.0
            new_deposit = float(o["paid_amount"] or 0.0) + alloc
            payment_status = "PAID" if new_remaining <= 0 else "PARTIAL"
            cur.execute(
                "UPDATE oem_orders SET remaining_payment = ?, deposit_amount = ?, payment_status = ? WHERE id = ?",
                (new_remaining, new_deposit, payment_status, o["id"]),
            )
            allocations.append(("OEM", o["id"], alloc))

    # Phần tiền còn dư sau khi cấn trừ hết đơn -> trừ tiếp vào nợ đầu kỳ của đúng quỹ
    if rem > 0:
        if is_company:
            cur.execute(
                "UPDATE contacts SET initial_debt_company = CASE WHEN (initial_debt_company - ?) <= 1.0 THEN 0.0 ELSE MAX(0.0, initial_debt_company - ?) END WHERE id = ?",
                (rem, rem, supplier_id),
            )
        else:
            cur.execute(
                "UPDATE contacts SET initial_debt_personal = CASE WHEN (initial_debt_personal - ?) <= 1.0 THEN 0.0 ELSE MAX(0.0, initial_debt_personal - ?) END WHERE id = ?",
                (rem, rem, supplier_id),
            )
        allocations.append(("INITIAL_DEBT", None, rem))

    sync_supplier_debt(cur, supplier_id)
    cur.execute("SELECT debt FROM contacts WHERE id = ?", (supplier_id,))
    row_new_debt = cur.fetchone()
    new_debt = float(row_new_debt["debt"] or 0.0) if row_new_debt else 0.0

    cb_code = generate_cashbook_code(cur, "PC-NH")
    po_desc = f" (cấn trừ {', '.join(allocated_codes)})" if allocated_codes else ""
    final_note = (note or "").strip() or f"Thanh toán nợ cho {supp['name']} ({fund_label}){po_desc}"

    if len(allocations) == 1 and allocations[0][0] == "PURCHASE":
        ref_type = "purchase"
        ref_id = allocations[0][1]
    elif len(allocations) == 1 and allocations[0][0] == "OEM":
        ref_type = "oem_order"
        ref_id = allocations[0][1]
    else:
        ref_type = "supplier_debt"
        ref_id = None

    acc_id = account_id
    if not acc_id:
        cur.execute(
            "SELECT id FROM payment_accounts WHERE owner_type = ? AND is_active = 1 ORDER BY is_default DESC, id ASC LIMIT 1",
            (norm_fund,),
        )
        row_acc = cur.fetchone()
        acc_id = row_acc[0] if row_acc else None

    if payment_date:
        cb_created_at = payment_date if " " in payment_date else f"{payment_date} 12:00:00"
        cur.execute(
            """
            INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, fund_source, note, account_id, created_by, created_at)
            VALUES (?, 'out', 'Chi trả nợ NCC', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cb_code, amount, supplier_id, ref_type, ref_id, norm_fund, final_note, acc_id, user_name, cb_created_at),
        )
    else:
        cur.execute(
            """
            INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, fund_source, note, account_id, created_by)
            VALUES (?, 'out', 'Chi trả nợ NCC', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cb_code, amount, supplier_id, ref_type, ref_id, norm_fund, final_note, acc_id, user_name),
        )

    new_cashbook_id = cur.lastrowid
    for alloc_type, alloc_order_id, alloc_amount in allocations:
        if alloc_amount <= 0:
            continue
        cur.execute(
            "INSERT INTO cashbook_allocations (cashbook_id, order_type, order_id, amount) VALUES (?, ?, ?, ?)",
            (new_cashbook_id, alloc_type, alloc_order_id, alloc_amount),
        )

    return {
        "success": True,
        "status": "ok",
        "paid_amount": amount,
        "new_debt": new_debt,
        "cashbook_id": new_cashbook_id,
        "cashbook_code": cb_code,
        "allocated_count": allocated_order_count,
        "allocated_codes": allocated_codes,
        "fund_label": fund_label,
        "supplier_name": supp["name"],
        "message": f"Đã thanh toán {amount:,.0f} đ cho {supp['name']} bằng {fund_label} (đã cấn trừ {allocated_order_count} đơn)",
    }
