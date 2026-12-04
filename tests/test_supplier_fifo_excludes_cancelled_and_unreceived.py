"""Kiểm thử chuẩn FIFO công nợ NCC:
- Loại bỏ đơn Đã hủy (kể cả lệch hoa/thường) và Nháp (draft/DRAFT).
- Tính công nợ cho tất cả đơn CHÍNH THỨC chưa hủy: đã nhận hàng (PO received, OEM RECEIVED/COMPLETED)
  LẪN chờ nhận/đã cọc (PO pending, OEM DEPOSITED/PRODUCING), xếp chung theo created_at ASC, id ASC.
- Nhận hàng từ đơn pending không cộng trùng contacts.debt.
- Hủy phiếu nhập đưa debt_amount = 0, không ăn vào initial_debt_*.
- Đồng bộ /api/contacts/{id}/pay-debt, /api/cashflow-debts/pay-supplier, /api/cashflow-debts/pay-order,
  /api/contacts?type=supplier, /api/contacts/{id} và /api/cashflow-debts/suppliers.
"""
from starlette.testclient import TestClient
from server import app
from database import get_db, init_db
from dependencies import get_current_user

client = TestClient(app)


def test_fifo_excludes_cancelled_draft_includes_pending_and_sorts_by_created_at():
    saved_overrides = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: {"id": 1, "name": "Admin", "role": "owner"}

    conn = None
    supp_id = None
    try:
        init_db()
        conn = get_db()
        cur = conn.cursor()

        cur.execute("DELETE FROM contacts WHERE name = 'NCC KK Test FIFO'")
        cur.execute(
            """
            INSERT INTO contacts (name, type, debt, initial_debt_company, initial_debt_personal)
            VALUES ('NCC KK Test FIFO', 'supplier', 0, 100000, 50000)
            """
        )
        supp_id = cur.lastrowid

        # 2 đơn đã hủy (1 PO 'CANCELLED' hoa còn nợ tồn, 1 OEM 'cancelled' thường còn nợ tồn) -> PHẢI LOẠI
        cur.execute(
            """
            INSERT INTO purchases (code, supplier_id, warehouse_id, total_amount, paid_amount, debt_amount, status, fund_source, created_at)
            VALUES ('PN-KK-HUY-1', ?, 1, 500000, 0, 500000, 'CANCELLED', 'COMPANY', '2026-10-01 08:00:00')
            """,
            (supp_id,),
        )
        po_cancel_id = cur.lastrowid

        cur.execute(
            """
            INSERT INTO oem_orders (code, partner_id, oem_warehouse_id, dest_warehouse_id, status, total_final_amount, deposit_amount, remaining_payment, payment_status, fund_source, created_at)
            VALUES ('OEM-KK-HUY-2', ?, 1, 1, 'cancelled', 400000, 0, 400000, 'UNPAID', 'COMPANY', '2026-10-02 08:00:00')
            """,
            (supp_id,),
        )
        oem_cancel_id = cur.lastrowid

        # Đơn nháp (draft / DRAFT) -> PHẢI LOẠI khỏi công nợ
        cur.execute(
            """
            INSERT INTO purchases (code, supplier_id, warehouse_id, total_amount, paid_amount, debt_amount, status, fund_source, created_at)
            VALUES ('PN-KK-DRAFT', ?, 1, 300000, 0, 300000, 'draft', 'COMPANY', '2026-10-03 08:00:00')
            """,
            (supp_id,),
        )
        po_draft_id = cur.lastrowid

        cur.execute(
            """
            INSERT INTO oem_orders (code, partner_id, oem_warehouse_id, dest_warehouse_id, status, total_final_amount, deposit_amount, remaining_payment, payment_status, fund_source, created_at)
            VALUES ('OEM-KK-DRAFT', ?, 1, 1, 'DRAFT', 220000, 0, 220000, 'UNPAID', 'COMPANY', '2026-10-03 09:00:00')
            """,
            (supp_id,),
        )
        oem_draft_id = cur.lastrowid

        # Đơn chính thức chờ nhận / đã cọc (pending / DEPOSITED) -> ĐƯỢC TÍNH vào công nợ NCC
        cur.execute(
            """
            INSERT INTO purchases (code, supplier_id, warehouse_id, total_amount, paid_amount, debt_amount, vat_rate, vat_amount, status, fund_source, created_at)
            VALUES ('PN-KK-PENDING', ?, 1, 250000, 0, 250000, 0, 0, 'pending', 'COMPANY', '2026-10-04 08:00:00')
            """,
            (supp_id,),
        )
        po_pending_id = cur.lastrowid
        cur.execute(
            """
            INSERT INTO oem_orders (code, partner_id, oem_warehouse_id, dest_warehouse_id, status, total_final_amount, deposit_amount, remaining_payment, payment_status, fund_source, created_at)
            VALUES ('OEM-KK-DEP', ?, 1, 1, 'DEPOSITED', 350000, 0, 350000, 'UNPAID', 'COMPANY', '2026-10-05 08:00:00')
            """,
            (supp_id,),
        )
        oem_dep_id = cur.lastrowid

        # 2 đơn đã nhận hàng hợp lệ (OEM cũ hơn PO -> FIFO phải xếp theo created_at ASC)
        cur.execute(
            """
            INSERT INTO oem_orders (code, partner_id, oem_warehouse_id, dest_warehouse_id, status, total_final_amount, deposit_amount, remaining_payment, payment_status, fund_source, created_at)
            VALUES ('OEM-KK-REC-OLD', ?, 1, 1, 'RECEIVED', 200000, 0, 200000, 'UNPAID', 'COMPANY', '2026-10-10 08:00:00')
            """,
            (supp_id,),
        )
        oem_rec_id = cur.lastrowid

        cur.execute(
            """
            INSERT INTO purchases (code, supplier_id, warehouse_id, total_amount, paid_amount, debt_amount, status, fund_source, created_at)
            VALUES ('PN-KK-REC-NEW', ?, 1, 150000, 0, 150000, 'received', 'COMPANY', '2026-10-12 08:00:00')
            """,
            (supp_id,),
        )
        po_rec_id = cur.lastrowid
        conn.commit()

        # 1. Tổng hợp nợ 2 màn phải khớp: Quỹ Cty = 250k (PO pending) + 350k (OEM dep) + 200k (OEM rec) + 150k (PO rec) + 100k (đầu kỳ) = 1.050k; Cá nhân = 50k
        res_cfd = client.get("/api/cashflow-debts/suppliers")
        assert res_cfd.status_code == 200
        cfd_s = next(x for x in res_cfd.json() if x["id"] == supp_id)
        assert cfd_s["debt_company"] == 1050000
        assert cfd_s["debt_personal"] == 50000
        assert cfd_s["total_debt"] == 1100000

        res_contacts = client.get("/api/contacts?type=supplier&search=NCC%20KK%20Test%20FIFO")
        assert res_contacts.status_code == 200
        c_s = next(x for x in res_contacts.json() if x["id"] == supp_id)
        assert c_s["debt_company"] == 1050000
        assert c_s["debt_personal"] == 50000
        assert c_s["total_debt"] == 1100000

        res_detail = client.get(f"/api/contacts/{supp_id}")
        assert res_detail.status_code == 200
        assert res_detail.json()["debt"] == 1100000
        assert any(h.get("status") == "pending" for h in res_detail.json()["history"])

        # Danh sách đơn nợ có đủ 4 đơn chính thức xếp theo created_at ASC, loại bỏ đơn hủy & nháp
        res_orders = client.get(f"/api/cashflow-debts/suppliers/{supp_id}/orders")
        assert res_orders.status_code == 200
        orders_json = res_orders.json()
        codes = [o["code"] for o in orders_json]
        assert codes == ["PN-KK-PENDING", "OEM-KK-DEP", "OEM-KK-REC-OLD", "PN-KK-REC-NEW"], f"Unexpected orders: {codes}"
        # PO pending chọn fund_source=COMPANY dù vat_rate=0 phải trả fund_source_required='COMPANY'
        assert orders_json[0]["fund_source_required"] == "COMPANY"

        # 2. pay-order phải chặn đơn đã hủy và đơn nháp
        assert client.post("/api/cashflow-debts/pay-order", json={"order_type": "PO", "order_id": po_cancel_id, "amount": 10000, "fund_source": "COMPANY"}).status_code == 400
        assert client.post("/api/cashflow-debts/pay-order", json={"order_type": "OEM", "order_id": oem_cancel_id, "amount": 10000, "fund_source": "COMPANY"}).status_code == 400
        assert client.post("/api/cashflow-debts/pay-order", json={"order_type": "PO", "order_id": po_draft_id, "amount": 10000, "fund_source": "COMPANY"}).status_code == 400
        assert client.post("/api/cashflow-debts/pay-order", json={"order_type": "OEM", "order_id": oem_draft_id, "amount": 10000, "fund_source": "COMPANY"}).status_code == 400

        # Nhận hàng cho PN-KK-PENDING (không có items) -> không được cộng trùng contacts.debt
        res_rec_pend = client.post("/api/purchases/PN-KK-PENDING/receive")
        assert res_rec_pend.status_code == 200, res_rec_pend.text
        cur.execute("SELECT status, debt_amount FROM purchases WHERE id = ?", (po_pending_id,))
        r_pend_after = cur.fetchone()
        assert r_pend_after["status"] == "received" and r_pend_after["debt_amount"] == 0
        # Khi PN-KK-PENDING có subtotal 0, receive_purchase đưa debt_amount về 0 -> tổng nợ còn 850k
        cur.execute("SELECT debt FROM contacts WHERE id = ?", (supp_id,))
        assert cur.fetchone()["debt"] == 850000

        # 3. Trả 400k Quỹ Cty qua /pay-supplier -> trừ hết OEM-KK-DEP (350k) + 50k của OEM-KK-REC-OLD; 2 đơn hủy giữ nguyên
        res_pay = client.post(
            "/api/cashflow-debts/pay-supplier",
            json={"supplier_id": supp_id, "amount": 400000, "fund_source": "COMPANY"},
        )
        assert res_pay.status_code == 200, res_pay.text

        cur.execute("SELECT remaining_payment, deposit_amount FROM oem_orders WHERE id = ?", (oem_dep_id,))
        r_dep = cur.fetchone()
        assert r_dep["remaining_payment"] == 0
        assert r_dep["deposit_amount"] == 350000

        cur.execute("SELECT remaining_payment, deposit_amount FROM oem_orders WHERE id = ?", (oem_rec_id,))
        r_oem = cur.fetchone()
        assert r_oem["remaining_payment"] == 150000
        assert r_oem["deposit_amount"] == 50000

        # Đơn hủy KHÔNG bị đụng tới
        cur.execute("SELECT debt_amount, paid_amount FROM purchases WHERE id = ?", (po_cancel_id,))
        assert cur.fetchone()["paid_amount"] == 0
        cur.execute("SELECT remaining_payment, deposit_amount FROM oem_orders WHERE id = ?", (oem_cancel_id,))
        assert cur.fetchone()["deposit_amount"] == 0

        # 4. Trả tiếp 350k Quỹ Cty qua nút Danh bạ NCC (/api/contacts/{id}/pay-debt) -> trừ nốt 150k OEM-KK-REC-OLD + 150k PN-KK-REC-NEW + 50k đầu kỳ
        res_contact_pay = client.post(
            f"/api/contacts/{supp_id}/pay-debt",
            json={"amount": 350000, "fund_source": "COMPANY"},
        )
        assert res_contact_pay.status_code == 200, res_contact_pay.text

        cur.execute("SELECT debt_amount, paid_amount FROM purchases WHERE id = ?", (po_rec_id,))
        r_po2 = cur.fetchone()
        assert r_po2["debt_amount"] == 0
        assert r_po2["paid_amount"] == 150000

        cur.execute("SELECT initial_debt_company, initial_debt_personal, debt FROM contacts WHERE id = ?", (supp_id,))
        c_after = cur.fetchone()
        assert c_after["initial_debt_company"] == 50000
        assert c_after["initial_debt_personal"] == 50000
        assert c_after["debt"] == 100000

        # Xóa phiếu vừa trả ở /pay-debt -> hoàn lại đúng 150k OEM + 150k PO + 50k đầu kỳ Cty
        cur.execute("SELECT id FROM cashbook WHERE contact_id = ? ORDER BY id DESC LIMIT 1", (supp_id,))
        cb_last_id = cur.fetchone()["id"]
        res_del_cb = client.delete(f"/api/cashbook/{cb_last_id}")
        assert res_del_cb.status_code == 200, res_del_cb.text

        cur.execute("SELECT debt_amount FROM purchases WHERE id = ?", (po_rec_id,))
        assert cur.fetchone()["debt_amount"] == 150000
        cur.execute("SELECT initial_debt_company, debt FROM contacts WHERE id = ?", (supp_id,))
        c_restored = cur.fetchone()
        assert c_restored["initial_debt_company"] == 100000
        assert c_restored["debt"] == 450000  # 150k OEM-REC + 150k PO-REC + 100k init Cty + 50k init CN

        # 5. Hủy phiếu nhập received còn nợ -> debt_amount về 0 và initial_debt_company KHÔNG bị trừ nhầm
        res_del_po = client.delete("/api/purchases/PN-KK-REC-NEW")
        assert res_del_po.status_code == 200, res_del_po.text
        cur.execute("SELECT status, debt_amount FROM purchases WHERE id = ?", (po_rec_id,))
        r_po_cancelled = cur.fetchone()
        assert r_po_cancelled["status"] == "cancelled"
        assert r_po_cancelled["debt_amount"] == 0

        cur.execute("SELECT initial_debt_company, debt FROM contacts WHERE id = ?", (supp_id,))
        c_final = cur.fetchone()
        assert c_final["initial_debt_company"] == 100000
        assert c_final["debt"] == 300000  # 150k OEM-REC + 100k init Cty + 50k init Ca nhan

        # 6. init_db() dọn sạch nợ tồn trên 2 đơn hủy cũ và giữ đúng debt
        init_db()
        cur.execute("SELECT debt_amount, paid_amount FROM purchases WHERE id = ?", (po_cancel_id,))
        r_c_po = cur.fetchone()
        assert r_c_po["debt_amount"] == 0 and r_c_po["paid_amount"] == 0
        cur.execute("SELECT remaining_payment, deposit_amount FROM oem_orders WHERE id = ?", (oem_cancel_id,))
        r_c_oem = cur.fetchone()
        assert r_c_oem["remaining_payment"] == 0 and r_c_oem["deposit_amount"] == 0
        cur.execute("SELECT debt FROM contacts WHERE id = ?", (supp_id,))
        assert cur.fetchone()["debt"] == 300000
    finally:
        if conn is not None and supp_id is not None:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM cashbook_allocations WHERE cashbook_id IN (SELECT id FROM cashbook WHERE contact_id = ?)",
                (supp_id,),
            )
            cur.execute("DELETE FROM cashbook WHERE contact_id = ?", (supp_id,))
            cur.execute("DELETE FROM purchases WHERE supplier_id = ?", (supp_id,))
            cur.execute("DELETE FROM oem_orders WHERE partner_id = ?", (supp_id,))
            cur.execute("DELETE FROM contacts WHERE id = ?", (supp_id,))
            conn.commit()
            conn.close()
        app.dependency_overrides = saved_overrides


def test_cancel_order_resets_paid_amount_and_cleans_legacy_vouchers():
    saved_overrides = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: {"id": 1, "name": "Admin", "role": "owner"}

    conn = None
    supp_id = None
    try:
        init_db()
        conn = get_db()
        cur = conn.cursor()

        cur.execute("DELETE FROM contacts WHERE name = 'NCC Cancel Paid Test'")
        cur.execute("INSERT INTO contacts (name, type, debt) VALUES ('NCC Cancel Paid Test', 'supplier', 0)")
        supp_id = cur.lastrowid

        # 1. PO chờ nhận đã trả 100% (960.012đ) -> hủy đơn phải hủy mềm phiếu chi & đưa paid_amount = 0
        cur.execute(
            """
            INSERT INTO purchases (code, supplier_id, warehouse_id, total_amount, paid_amount, debt_amount, status, fund_source)
            VALUES ('PN-CANCEL-PAID-01', ?, 1, 960012, 960012, 0, 'pending', 'COMPANY')
            """,
            (supp_id,),
        )
        po_id = cur.lastrowid
        cur.execute(
            """
            INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, fund_source)
            VALUES ('PC-CANCEL-PAID-01', 'out', 'Chi tiền nhập hàng', 960012, ?, 'purchase', ?, 'COMPANY')
            """,
            (supp_id, po_id),
        )
        cb_po_id = cur.lastrowid
        conn.commit()

        res_del_po = client.delete("/api/purchases/PN-CANCEL-PAID-01")
        assert res_del_po.status_code == 200, res_del_po.text

        cur.execute("SELECT status, paid_amount, debt_amount FROM purchases WHERE id = ?", (po_id,))
        r_po = cur.fetchone()
        assert r_po["status"] == "cancelled"
        assert r_po["paid_amount"] == 0
        assert r_po["debt_amount"] == 0

        cur.execute("SELECT status FROM cashbook WHERE id = ?", (cb_po_id,))
        assert cur.fetchone()["status"] == "cancelled"

        # list_purchases không gắn cashbook_code đã hủy
        res_list = client.get("/api/purchases?status=cancelled&limit=200")
        assert res_list.status_code == 200
        po_listed = next(x for x in res_list.json() if x["id"] == po_id)
        assert po_listed["cashbook_code"] is None

        # 2. Đơn hủy cũ trước 27/11 vẫn còn paid_amount > 0 và phiếu chi active ->
        #    (a) nếu xóa tay phiếu chi thì paid_amount phải giảm về 0
        cur.execute(
            """
            INSERT INTO purchases (code, supplier_id, warehouse_id, total_amount, paid_amount, debt_amount, status, fund_source)
            VALUES ('PN-LEGACY-PAID-02', ?, 1, 500000, 500000, 0, 'cancelled', 'COMPANY')
            """,
            (supp_id,),
        )
        po_legacy_id = cur.lastrowid
        cur.execute(
            """
            INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, fund_source)
            VALUES ('PC-LEGACY-PAID-02', 'out', 'Chi tiền nhập hàng', 500000, ?, 'purchase', ?, 'COMPANY')
            """,
            (supp_id, po_legacy_id),
        )
        cb_legacy_id = cur.lastrowid
        conn.commit()

        res_del_cb = client.delete(f"/api/cashbook/{cb_legacy_id}")
        assert res_del_cb.status_code == 200, res_del_cb.text
        cur.execute("SELECT paid_amount, debt_amount FROM purchases WHERE id = ?", (po_legacy_id,))
        r_leg = cur.fetchone()
        assert r_leg["paid_amount"] == 0 and r_leg["debt_amount"] == 0

        #    (b) nếu chưa xóa phiếu chi thì init_db() tự dọn paid_amount = 0 & hủy mềm phiếu chi cũ
        cur.execute(
            """
            INSERT INTO purchases (code, supplier_id, warehouse_id, total_amount, paid_amount, debt_amount, status, fund_source)
            VALUES ('PN-LEGACY-INIT-03', ?, 1, 700000, 700000, 700000, 'cancelled', 'COMPANY')
            """,
            (supp_id,),
        )
        po_init_id = cur.lastrowid
        cur.execute(
            """
            INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, fund_source)
            VALUES ('PC-LEGACY-INIT-03', 'out', 'Chi tiền nhập hàng', 700000, ?, 'purchase', ?, 'COMPANY')
            """,
            (supp_id, po_init_id),
        )
        cb_init_id = cur.lastrowid
        conn.commit()

        init_db()
        cur.execute("SELECT paid_amount, debt_amount FROM purchases WHERE id = ?", (po_init_id,))
        r_init = cur.fetchone()
        assert r_init["paid_amount"] == 0 and r_init["debt_amount"] == 0
        cur.execute("SELECT status FROM cashbook WHERE id = ?", (cb_init_id,))
        assert cur.fetchone()["status"] == "cancelled"
    finally:
        if conn is not None and supp_id is not None:
            cur = conn.cursor()
            cur.execute("DELETE FROM cashbook WHERE contact_id = ?", (supp_id,))
            cur.execute("DELETE FROM purchases WHERE supplier_id = ?", (supp_id,))
            cur.execute("DELETE FROM contacts WHERE id = ?", (supp_id,))
            conn.commit()
            conn.close()
        app.dependency_overrides = saved_overrides
