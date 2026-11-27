"""
Test tai hien dung bug T&D Diamond (brainstorming 2026-11-26): tra no gop qua
/api/cashflow-debts/pay-supplier can tru CA don OEM VA no dau ky cung luc,
roi xoa phieu chi do phai hoan DUNG ve ca hai noi (khong lac vao initial_debt_*
hoac mat luon khoi don).

Truoc khi co cashbook_allocations: xoa phieu gop chi hoan duoc 1 phan (do
ref_type='supplier_debt' khong luu duoc breakdown) -> don OEM khong duoc hoan
lai dung, "no ma" bi cong nham vao initial_debt_company. Test nay dam bao sau
fix, hoan tac dung tung phan.
"""
from starlette.testclient import TestClient
from server import app
from database import get_db, init_db
from dependencies import get_current_user

client = TestClient(app)


def test_pay_supplier_debt_combo_delete_restores_each_allocation():
    saved_overrides = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: {"id": 1, "name": "Admin", "role": "owner"}

    try:
        init_db()
        conn = get_db()
        cur = conn.cursor()

        # NCC có nợ đầu kỳ (Quỹ Cty) + 1 đơn OEM còn nợ (Quỹ Cty) - giống T&D Diamond
        cur.execute("DELETE FROM contacts WHERE name = 'NCC Test Combo Allocation'")
        cur.execute("""
            INSERT INTO contacts (name, type, debt, initial_debt_company, initial_debt_personal)
            VALUES ('NCC Test Combo Allocation', 'supplier', 150000, 50000, 0)
        """)
        supplier_id = cur.lastrowid

        cur.execute("DELETE FROM oem_orders WHERE code = 'OEM-TEST-COMBO-01'")
        cur.execute("""
            INSERT INTO oem_orders (
                code, partner_id, oem_warehouse_id, dest_warehouse_id, status,
                total_final_amount, deposit_amount, remaining_payment, payment_status,
                fund_source, vat_percent
            ) VALUES (
                'OEM-TEST-COMBO-01', ?, 1, 1, 'DEPOSITED',
                100000, 0, 100000, 'PARTIAL',
                'COMPANY', 0
            )
        """, (supplier_id,))
        oem_order_id = cur.lastrowid
        conn.commit()

        # Tổng nợ Quỹ Cty = 100.000 (đơn OEM) + 50.000 (đầu kỳ) = 150.000
        pay_payload = {
            "supplier_id": supplier_id,
            "amount": 150000,
            "fund_source": "COMPANY",
            "payment_date": "2026-11-26",
        }
        res_pay = client.post("/api/cashflow-debts/pay-supplier", json=pay_payload)
        assert res_pay.status_code == 200, res_pay.text

        cur.execute("SELECT remaining_payment, deposit_amount FROM oem_orders WHERE id = ?", (oem_order_id,))
        row = cur.fetchone()
        assert row["remaining_payment"] == 0
        assert row["deposit_amount"] == 100000

        cur.execute("SELECT initial_debt_company, debt FROM contacts WHERE id = ?", (supplier_id,))
        c_row = cur.fetchone()
        assert c_row["initial_debt_company"] == 0
        assert c_row["debt"] == 0

        cur.execute("SELECT id FROM cashbook WHERE contact_id = ? ORDER BY id DESC LIMIT 1", (supplier_id,))
        cb_id = cur.fetchone()["id"]

        # Phiếu gộp phải lưu đúng 2 dòng breakdown: 1 cho OEM, 1 cho INITIAL_DEBT
        cur.execute(
            "SELECT order_type, order_id, amount FROM cashbook_allocations WHERE cashbook_id = ? ORDER BY id",
            (cb_id,),
        )
        allocs = [dict(r) for r in cur.fetchall()]
        assert len(allocs) == 2, f"Expected 2 allocation rows, got: {allocs}"
        oem_alloc = next(a for a in allocs if a["order_type"] == "OEM")
        init_alloc = next(a for a in allocs if a["order_type"] == "INITIAL_DEBT")
        assert oem_alloc["order_id"] == oem_order_id
        assert oem_alloc["amount"] == 100000
        assert init_alloc["order_id"] is None
        assert init_alloc["amount"] == 50000

        # Xóa phiếu chi -> phải hoàn ĐÚNG cả 2 nơi: đơn OEM về lại 100.000 nợ,
        # initial_debt_company về lại 50.000, debt tổng về lại 150.000.
        res_del = client.delete(f"/api/cashbook/{cb_id}")
        assert res_del.status_code == 200, res_del.text

        cur.execute("SELECT remaining_payment, deposit_amount FROM oem_orders WHERE id = ?", (oem_order_id,))
        row_after = cur.fetchone()
        assert row_after["remaining_payment"] == 100000, (
            f"Bug T&D Diamond tai hien: don OEM khong duoc hoan dung, remaining_payment={row_after['remaining_payment']}"
        )
        assert row_after["deposit_amount"] == 0

        cur.execute("SELECT initial_debt_company, debt FROM contacts WHERE id = ?", (supplier_id,))
        c_row_after = cur.fetchone()
        assert c_row_after["initial_debt_company"] == 50000
        assert c_row_after["debt"] == 150000

        # Allocations của phiếu đã xóa phải bị dọn theo (ON DELETE CASCADE)
        cur.execute("SELECT COUNT(*) FROM cashbook_allocations WHERE cashbook_id = ?", (cb_id,))
        assert cur.fetchone()[0] == 0

        conn.close()
    finally:
        app.dependency_overrides = saved_overrides
