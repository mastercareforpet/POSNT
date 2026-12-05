"""Kiểm thử API & Excel Báo Cáo Chi Tiết Lương Cho Sếp (boss-report & export-boss)."""
import io
import openpyxl
import pytest
from fastapi.testclient import TestClient

import database
from server import app
from tests.auth_helpers import owner_auth_headers, staff_auth_headers

client = TestClient(app, headers=owner_auth_headers())
MONTH = "2025-03"


def _cleanup():
    conn = database.get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM payroll_periods WHERE month = ?", (MONTH,))
    cur.execute("DELETE FROM staff_attendance WHERE staff_id IN (SELECT id FROM staff WHERE employee_code = 'BOSS01')")
    cur.execute("DELETE FROM staff_advances WHERE staff_id IN (SELECT id FROM staff WHERE employee_code = 'BOSS01')")
    cur.execute("DELETE FROM staff_overtime WHERE staff_id IN (SELECT id FROM staff WHERE employee_code = 'BOSS01')")
    cur.execute("DELETE FROM cashbook WHERE note LIKE '%NV Boss Report%'")
    cur.execute("DELETE FROM staff WHERE employee_code = 'BOSS01'")
    conn.commit()
    conn.close()


@pytest.fixture
def boss_report_emp():
    _cleanup()
    conn = database.get_db()
    cur = conn.cursor()
    kho = cur.execute("SELECT id FROM hrm_work_blocks WHERE name='Kho'").fetchone()[0]
    acc = cur.execute("SELECT id FROM payment_accounts WHERE is_active=1 LIMIT 1").fetchone()[0]
    conn.close()

    r = client.post("/api/hrm/employees", json={
        "name": "NV Boss Report",
        "employee_code": "BOSS01",
        "device_code": "9988",
        "work_block_id": kho,
        "base_salary": 8_000_000,
        "allowance": 500_000,
        "hire_date": "2025-01-01",
        "official_date": "2025-02-01",
        "bank_account": "123456789",
        "bank_name": "Vietcombank",
    })
    assert r.status_code == 200, r.text
    sid = r.json()["id"]

    # Thêm 1 ngày công, 1 ngày OT, 1 khoản tạm ứng, 1 khoản thưởng thủ công
    r_att = client.put("/api/hrm/attendance", json={
        "staff_id": sid,
        "work_date": "2025-03-03",
        "code": "X",
        "check_in": "08:00",
        "check_out": "17:00",
    })
    assert r_att.status_code == 200, r_att.text

    r_ot = client.post("/api/hrm/overtime", json={
        "staff_id": sid,
        "work_date": "2025-03-04",
        "hours": 2.5,
        "note": "Kiểm kho tối",
    })
    assert r_ot.status_code == 200, r_ot.text

    r_adv = client.post("/api/hrm/advances", json={
        "staff_id": sid,
        "advance_date": "2025-03-10",
        "amount": 300_000,
        "account_id": acc,
        "note": "Ứng tiền gấp",
    })
    assert r_adv.status_code == 200, r_adv.text

    r_calc = client.post(f"/api/hrm/payroll/{MONTH}/calculate")
    assert r_calc.status_code == 200, r_calc.text

    r_man = client.put(f"/api/hrm/payroll/{MONTH}/lines/{sid}", json={
        "manual_items": [
            {"type": "bonus", "label": "Thưởng KPI kho", "amount": 15_000_000, "note": "Đạt 100%"},
        ],
        "manual_note": "Đề xuất sếp duyệt",
    })
    assert r_man.status_code == 200, r_man.text

    yield sid
    _cleanup()


def test_boss_payroll_report_json_and_excel(boss_report_emp):
    # 1. Nhân viên thường không có quyền xem báo cáo tổng hợp
    staff_client = TestClient(app, headers=staff_auth_headers())
    r_deny = staff_client.get(f"/api/hrm/payroll/{MONTH}/boss-report")
    assert r_deny.status_code in (401, 403)

    # 2. Owner lấy JSON báo cáo chi tiết (kể cả khi đang draft)
    r_json = client.get(f"/api/hrm/payroll/{MONTH}/boss-report")
    assert r_json.status_code == 200, r_json.text
    data = r_json.json()
    assert data["month"] == MONTH
    assert data["status"] == "draft"
    assert data["status_label"] == "TẠM TÍNH"
    assert "shop" in data and data["shop"]["shop_name"]

    emp_line = next((l for l in data["lines"] if l.get("employee_code") == "BOSS01"), None)
    assert emp_line is not None
    assert len(emp_line["days"]) == 31
    assert len(emp_line["advances_detail"]) == 1
    assert emp_line["advances_detail"][0]["amount"] == 300_000
    assert len(emp_line["overtime_detail"]) == 1
    assert emp_line["overtime_detail"][0]["hours"] == 2.5
    assert any(it["label"] == "Thưởng KPI kho" for it in emp_line["manual_items"])
    assert any("Lương công chính thức" in f["item"] for f in emp_line["formulas"])
    assert "commission_sources" in emp_line

    # 3. Xuất Excel 5 sheet cho sếp
    r_xlsx = client.get(f"/api/hrm/payroll/{MONTH}/export-boss")
    assert r_xlsx.status_code == 200
    assert "spreadsheetml" in r_xlsx.headers.get("content-type", "")

    wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
    assert wb.sheetnames == [
        "Tong_Hop_Luong",
        "Dien_Giai_Chi_Tiet",
        "Chi_Tiet_Cham_Cong",
        "Thuong_Phat_Tam_Ung_OT",
        "Chuyen_Khoan",
    ]
    assert any(row[1] == "BOSS01" for row in wb["Tong_Hop_Luong"].iter_rows(values_only=True))
    assert any(row[0] == "BOSS01" for row in wb["Dien_Giai_Chi_Tiet"].iter_rows(values_only=True))
    assert any(row[0] == "BOSS01" for row in wb["Chi_Tiet_Cham_Cong"].iter_rows(values_only=True))
    assert any(row[1] == "BOSS01" for row in wb["Thuong_Phat_Tam_Ung_OT"].iter_rows(values_only=True))
    assert any(row[1] == "BOSS01" for row in wb["Chuyen_Khoan"].iter_rows(values_only=True))
