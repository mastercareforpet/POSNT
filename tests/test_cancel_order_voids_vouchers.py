"""Hủy đơn nhập / đơn OEM phải hủy MỀM các phiếu chi liên quan (cashbook.status='cancelled'):
loại khỏi số dư tài khoản + tổng thu chi, vẫn giữ dòng để tra cứu; phiếu trả nợ gộp chỉ rút phần của đơn bị hủy.
"""
import pytest
from fastapi.testclient import TestClient
from server import app
from database import get_db

client = TestClient(app)


@pytest.fixture(autouse=True)
def override_auth():
    from dependencies import get_current_user, require_permission
    mock_user = {"id": 1, "username": "admin", "role": "owner", "name": "Admin", "permissions": ["oem.manage"]}
    app.dependency_overrides[get_current_user] = lambda: mock_user
    app.dependency_overrides[require_permission("oem.manage")] = lambda: mock_user
    yield
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(require_permission("oem.manage"), None)


def _account_balance(cur, acc_id):
    cur.execute(
        "SELECT COALESCE(SUM(CASE WHEN type IN ('in','THU') THEN amount WHEN type IN ('out','CHI') THEN -amount ELSE 0 END),0) AS s "
        "FROM cashbook WHERE account_id = ? AND COALESCE(status,'active') != 'cancelled'", (acc_id,))
    return cur.fetchone()["s"]


def test_cancel_vouchers_for_order_direct_and_combined():
    from routers.cashbook import cancel_vouchers_for_order
    db = get_db()
    cur = db.cursor()
    cur.execute("INSERT INTO contacts (name, type) VALUES ('NCC Huy Phieu', 'supplier')")
    sup = cur.lastrowid
    cur.execute("INSERT INTO payment_accounts (code, name, owner_type, account_type, initial_balance, is_active) VALUES ('TK-HUY-T', 'TK Huy Test', 'COMPANY', 'bank', 0, 1)")
    acc = cur.lastrowid

    # Phiếu chi trực tiếp cho đơn OEM #901: 500.000
    cur.execute("INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, fund_source, account_id) VALUES ('PC-HUY-1','out','OEM_DEPOSIT',500000,?,'oem_order',901,'COMPANY',?)", (sup, acc))
    direct_id = cur.lastrowid
    # Phiếu trả nợ gộp 1.000.000 = 600.000 (đơn OEM #901) + 400.000 (đơn OEM #902)
    cur.execute("INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, fund_source, account_id) VALUES ('PC-HUY-2','out','Chi trả nợ NCC',1000000,?,'supplier_debt',NULL,'COMPANY',?)", (sup, acc))
    combo_id = cur.lastrowid
    cur.execute("INSERT INTO cashbook_allocations (cashbook_id, order_type, order_id, amount) VALUES (?, 'OEM', 901, 600000)", (combo_id,))
    cur.execute("INSERT INTO cashbook_allocations (cashbook_id, order_type, order_id, amount) VALUES (?, 'OEM', 902, 400000)", (combo_id,))
    db.commit()
    assert _account_balance(cur, acc) == -1500000

    removed = cancel_vouchers_for_order(cur, "oem_order", "OEM", 901, "test huy", "Admin")
    db.commit()

    assert removed == 500000 + 600000
    # Phiếu trực tiếp: hủy mềm, vẫn còn dòng
    cur.execute("SELECT status, cancelled_at FROM cashbook WHERE id = ?", (direct_id,))
    r = cur.fetchone()
    assert r["status"] == "cancelled" and r["cancelled_at"] is not None
    # Phiếu gộp: chỉ rút phần đơn #901, còn 400.000 cho đơn #902, phiếu vẫn active
    cur.execute("SELECT amount, status FROM cashbook WHERE id = ?", (combo_id,))
    r = cur.fetchone()
    assert r["amount"] == 400000 and (r["status"] or "active") == "active"
    cur.execute("SELECT order_id FROM cashbook_allocations WHERE cashbook_id = ?", (combo_id,))
    assert [x["order_id"] for x in cur.fetchall()] == [902]
    # Số dư tài khoản chỉ còn phần đơn #902
    assert _account_balance(cur, acc) == -400000

    # Hủy tiếp đơn #902 -> phiếu gộp về 0 thì hủy luôn
    cancel_vouchers_for_order(cur, "oem_order", "OEM", 902, "", "Admin")
    db.commit()
    cur.execute("SELECT status FROM cashbook WHERE id = ?", (combo_id,))
    assert cur.fetchone()["status"] == "cancelled"
    assert _account_balance(cur, acc) == 0

    # Phiếu đã hủy không được sửa; API danh sách tài khoản không tính phiếu hủy
    res = client.put(f"/api/cashbook/{direct_id}", json={"note": "sua"})
    assert res.status_code in (400, 401, 403)
    cur.execute("DELETE FROM cashbook_allocations WHERE cashbook_id = ?", (combo_id,))
    cur.execute("DELETE FROM cashbook WHERE id IN (?, ?)", (direct_id, combo_id))
    cur.execute("DELETE FROM payment_accounts WHERE id = ?", (acc,))
    cur.execute("DELETE FROM contacts WHERE id = ?", (sup,))
    db.commit()
    db.close()


def test_cancel_pending_purchase_cancels_paid_voucher():
    """Phiếu nhập đã TRẢ TRƯỚC nhưng chưa nhận hàng: hủy phiếu nhập phải hủy mềm phiếu chi."""
    db = get_db()
    cur = db.cursor()
    cur.execute("INSERT INTO contacts (name, type) VALUES ('NCC PO Huy', 'supplier')")
    sup = cur.lastrowid
    cur.execute("INSERT INTO warehouses (name) VALUES ('Kho PO Huy')")
    wh = cur.lastrowid
    cur.execute("INSERT INTO purchases (code, supplier_id, warehouse_id, total_amount, paid_amount, debt_amount, status, fund_source) VALUES ('PN-HUY-TEST', ?, ?, 300000, 300000, 0, 'pending', 'PERSONAL')", (sup, wh))
    pid = cur.lastrowid
    cur.execute("INSERT INTO cashbook (code, type, category, amount, contact_id, ref_type, ref_id, fund_source) VALUES ('PC-PN-HUY','out','Chi tiền nhập hàng',300000,?,'purchase',?,'PERSONAL')", (sup, pid))
    cb_id = cur.lastrowid
    db.commit()
    db.close()

    res = client.delete("/api/purchases/PN-HUY-TEST")
    assert res.status_code == 200, res.text

    db = get_db()
    cur = db.cursor()
    cur.execute("SELECT status FROM purchases WHERE id = ?", (pid,))
    assert cur.fetchone()["status"] == "cancelled"
    cur.execute("SELECT status, cancelled_at FROM cashbook WHERE id = ?", (cb_id,))
    r = cur.fetchone()
    assert r["status"] == "cancelled" and r["cancelled_at"] is not None
    cur.execute("DELETE FROM cashbook WHERE id = ?", (cb_id,))
    cur.execute("DELETE FROM purchase_items WHERE purchase_id = ?", (pid,))
    cur.execute("DELETE FROM purchases WHERE id = ?", (pid,))
    cur.execute("DELETE FROM warehouses WHERE id = ?", (wh,))
    cur.execute("DELETE FROM contacts WHERE id = ?", (sup,))
    db.commit()
    db.close()
