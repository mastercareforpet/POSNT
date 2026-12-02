"""Test lọc nhân viên đang làm việc trên Bảng Lương/Chấm Công, thưởng sinh nhật 0 công, và tab Thưởng/Phạt/Phụ Cấp."""
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import database
from dependencies import get_current_user, require_permission
from server import app
from services import payroll_service as ps
from services.payroll_engine import DayResult, Rules, calc_payslip


@pytest.fixture
def isolated_hrm_client(tmp_path, monkeypatch):
    db_path = tmp_path / "test_hrm_bonuses.db"
    monkeypatch.setenv("POS_DB_PATH", str(db_path))
    database.init_db()

    admin = {"id": 1, "name": "Admin", "username": "admin", "role": "owner"}
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[require_permission("payroll.manage")] = lambda: admin
    client = TestClient(app)
    yield client
    app.dependency_overrides.clear()


def _insert_staff(cur, name, **kw):
    cols = ["name", "role", "is_active", "is_payroll_staff"]
    vals = [name, kw.pop("role", "staff"), kw.pop("is_active", 1), kw.pop("is_payroll_staff", 1)]
    for k, v in kw.items():
        cols.append(k)
        vals.append(v)
    q = f"INSERT INTO staff ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
    cur.execute(q, vals)
    return cur.lastrowid


def test_payroll_staff_matches_active_working_staff_for_month(isolated_hrm_client):
    conn = database.get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM hrm_work_blocks LIMIT 1")
    blk_id = cur.fetchone()["id"]

    # 1. Đang làm việc bình thường
    s_active = _insert_staff(cur, "NV Active", employee_code="NV01", base_salary=8000000, work_block_id=blk_id, hire_date="2026-01-10")
    # 2. Đã nghỉ việc TRƯỚC tháng 11 nhưng is_active vẫn = 1 (lỗi cũ kéo vào bảng lương!)
    s_resigned_stale = _insert_staff(cur, "NV Resigned Stale", employee_code="NV02", base_salary=7000000, work_block_id=blk_id, is_active=1, leave_date="2026-10-15")
    # 3. Đã bấm Nghỉ việc (is_active=0) dù leave_date nằm giữa tháng 11 -> loại luôn khỏi kỳ tạm tính
    s_resigned_mid = _insert_staff(cur, "NV Resigned Mid Nov", employee_code="NV03", base_salary=7000000, work_block_id=blk_id, is_active=0, leave_date="2026-11-12")
    # 4. Mới vào làm tháng 12 -> phải loại khỏi tháng 11, có ở tháng 12
    s_future_hire = _insert_staff(cur, "NV Future Dec", employee_code="NV04", base_salary=7000000, work_block_id=blk_id, hire_date="2026-12-01")
    # 5. Đang làm việc nhưng chưa nhập lương CB & chưa có mã NV -> vẫn phải có (khớp tab Nhân Sự)
    s_no_code = _insert_staff(cur, "NV No Code", employee_code=None, base_salary=0, work_block_id=blk_id)
    # 6. Tắt is_active=0 không có leave_date -> loại
    s_inactive = _insert_staff(cur, "NV Inactive", employee_code="NV06", base_salary=7000000, work_block_id=blk_id, is_active=0)
    # 7. Tài khoản hệ thống is_payroll_staff=0 -> loại
    s_sys = _insert_staff(cur, "System Bot", employee_code="SYS01", base_salary=0, work_block_id=blk_id, is_payroll_staff=0)
    conn.commit()

    nov_ids = {r["id"] for r in ps.payroll_staff(cur, date(2026, 11, 1), date(2026, 11, 30))}
    dec_ids = {r["id"] for r in ps.payroll_staff(cur, date(2026, 12, 1), date(2026, 12, 31))}
    conn.close()

    assert s_active in nov_ids
    assert s_no_code in nov_ids
    assert s_resigned_mid not in nov_ids
    assert s_resigned_stale not in nov_ids
    assert s_future_hire not in nov_ids
    assert s_inactive not in nov_ids
    assert s_sys not in nov_ids

    assert s_active in dec_ids
    assert s_future_hire in dec_ids
    assert s_resigned_mid not in dec_ids
    assert s_resigned_stale not in dec_ids


def test_update_profile_syncs_is_active_when_past_leave_date(isolated_hrm_client):
    conn = database.get_db()
    cur = conn.cursor()
    sid = _insert_staff(cur, "NV Sync Leave", employee_code="NV99", base_salary=6000000, is_active=1)
    conn.commit()
    conn.close()

    r = isolated_hrm_client.put(f"/api/hrm/employees/{sid}", json={"leave_date": "2026-10-01"})
    assert r.status_code == 200, r.text

    conn = database.get_db()
    row = conn.execute("SELECT is_active, leave_date FROM staff WHERE id = ?", (sid,)).fetchone()
    conn.close()
    assert row["leave_date"] == "2026-10-01"
    assert row["is_active"] == 0


def test_birthday_bonus_requires_worked_days():
    zero_days = [DayResult(work_date=date(2026, 11, 1), code="", credit=0.0, employed=True)]
    res_zero = calc_payslip(
        base_salary=7000000, allowance=0, std_days_month=26, std_hours=8,
        days=zero_days, birthday_in_month=True, rules=Rules(),
    )
    assert res_zero["birthday_bonus"] == 0

    worked_days = [DayResult(work_date=date(2026, 11, 1), code="X/2", credit=0.5, employed=True)]
    res_worked = calc_payslip(
        base_salary=7000000, allowance=0, std_days_month=26, std_hours=8,
        days=worked_days, birthday_in_month=True, rules=Rules(),
    )
    assert res_worked["birthday_bonus"] == Rules().birthday_bonus


def test_bonuses_tab_api_and_auto_init_before_calculate(isolated_hrm_client):
    conn = database.get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM hrm_work_blocks LIMIT 1")
    blk_id = cur.fetchone()["id"]
    sid = _insert_staff(cur, "Nguyễn Trung Hiếu", employee_code="NV11", base_salary=8000000, work_block_id=blk_id)
    conn.commit()
    conn.close()

    # Trước khi bấm Tính Lương, GET /bonuses vẫn trả về active_staff và items rỗng
    r0 = isolated_hrm_client.get("/api/hrm/bonuses/2026-11")
    assert r0.status_code == 200, r0.text
    b0 = r0.json()
    assert b0["status"] == "draft"
    assert any(s["id"] == sid for s in b0["active_staff"])
    assert b0["items"] == []

    # Thêm khoản Thưởng / PC / Phạt khác trực tiếp TRƯỚC khi bấm Tính Lương -> tự khởi tạo kỳ & tính lại
    r1 = isolated_hrm_client.put(
        f"/api/hrm/payroll/2026-11/lines/{sid}",
        json={
            "manual_items": [
                {"type": "fuel", "label": "Phụ cấp xăng xe", "amount": 250000},
                {"type": "bonus", "label": "Thưởng nóng KPI", "amount": 300000},
                {"type": "deduction", "label": "Phạt làm vỡ ly", "amount": 100000},
            ],
            "manual_note": "",
        },
    )
    assert r1.status_code == 200, r1.text

    r2 = isolated_hrm_client.get("/api/hrm/bonuses/2026-11")
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert len(b2["items"]) == 3
    assert b2["totals"]["fuel"] == 250000
    assert b2["totals"]["bonus"] == 300000
    assert b2["totals"]["deduction"] == 100000
    assert b2["totals"]["net_impact"] == 450000


def test_frontend_has_bonuses_tab_and_readonly_payroll_jump():
    root = Path(__file__).resolve().parents[1]
    html = (root / "templates" / "index.html").read_text(encoding="utf-8")
    js = (root / "static" / "js" / "modules" / "hrm.js").read_text(encoding="utf-8")

    assert 'id="btn-hrm-tab-bonuses"' in html
    assert 'id="hrm-subtab-bonuses"' in html
    assert 'id="hrm-line-staff-picker-wrap"' in html
    assert 'value="off_afternoon"' in html
    assert 'value="off_morning"' in html
    assert "jumpToHrmBonusesTab(" in js
    assert "loadHrmBonuses(" in js


def test_half_day_leave_before_excel_import_still_imports_punches_and_credits_half_day(isolated_hrm_client):
    import io
    import openpyxl

    conn = database.get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM hrm_work_blocks WHERE name = 'Văn Phòng' LIMIT 1")
    blk_id = cur.fetchone()["id"]
    sid = _insert_staff(
        cur, "Hoàng Phi Phụng", employee_code="NV10", device_code="7",
        base_salary=8000000, work_block_id=blk_id, hire_date="2026-03-05", official_date="2026-04-04",
    )
    # Giả lập dòng cũ trên Cloudflare đã bị tạo với source='manual' và punches='[]' từ đơn Xin Off chiều 21/11
    cur.execute("""
        INSERT INTO staff_leaves (staff_id, work_date, leave_type, reason, approved_by)
        VALUES (?, '2026-11-21', 'off_afternoon', 'Xin off chieu', 'Admin')
    """, (sid,))
    cur.execute("""
        INSERT INTO staff_attendance (staff_id, work_date, punches, leave_type, waive, note, source)
        VALUES (?, '2026-11-21', '[]', 'off_afternoon', 1, 'Xin off chieu', 'manual')
    """, (sid,))
    conn.commit()
    conn.close()

    # Tạo thêm đơn Xin Off sáng 04/11 qua API mới -> phải ghi source='device'
    r_lv = isolated_hrm_client.post("/api/hrm/leaves", json={
        "staff_id": sid, "work_date": "2026-11-04", "leave_type": "off_morning", "reason": "Off sang",
    })
    assert r_lv.status_code == 200, r_lv.text

    # Import Excel chấm công có giờ vào 08:00 ngày 21/11 và 13:30 ngày 04/11
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Mã chấm công", "Tên nhân viên", "Ngày", "Vào 1", "Ra 1"])
    ws.append(["7", "Hoàng Phi Phụng", "21/11/2026", "08:00", ""])
    ws.append(["7", "Hoàng Phi Phụng", "04/11/2026", "13:30", ""])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    r_imp = isolated_hrm_client.post(
        "/api/hrm/attendance/import",
        files={"file": ("chamcong.xlsx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r_imp.status_code == 200, r_imp.text
    imp = r_imp.json()
    assert imp["imported"] == 2
    assert imp["skipped_manual"] == 0

    r_calc = isolated_hrm_client.post("/api/hrm/payroll/2026-11/calculate")
    assert r_calc.status_code == 200, r_calc.text
    line = next(l for l in r_calc.json()["lines"] if l["staff_id"] == sid)
    d21 = next(d for d in line["days"] if d["date"] == "2026-11-21")
    d04 = next(d for d in line["days"] if d["date"] == "2026-11-04")
    assert d21["code"] == "X/2"
    assert d21["credit"] == 0.5
    assert d21["penalty"] == 0  # dòng này được gán waive=1 thủ công trong fixture
    assert "missing_out" in d21["violations"]
    assert d04["code"] == "X/2"
    assert d04["credit"] == 0.5
    assert "missing_out" in d04["violations"]
    assert d04["penalty"] == 50000  # tạo qua /leaves không tự bật waive=1 -> phạt quên quẹt ra 50k


def test_zero_attendance_data_gets_no_holiday_pay():
    from services.payroll_engine import Block, DayInput, classify_day

    blk = Block("Sales", 930, 1410, 0, 8.0, False, 4, 1170)
    r = Rules()
    hol_no_att = classify_day(DayInput(work_date=date(2026, 11, 24), is_holiday=True, no_attendance_data=True), blk, r)
    assert hol_no_att.code == ""
    p = calc_payslip(base_salary=5_525_000, allowance=0, std_days_month=26, std_hours=8, days=[hol_no_att], rules=r)
    assert p["holiday_pay"] == 0
    assert p["net_rounded"] == 0


def test_resign_auto_cleans_draft_payroll_lines_but_keeps_locked_history(isolated_hrm_client):
    conn = database.get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM hrm_work_blocks LIMIT 1")
    blk_id = cur.fetchone()["id"]
    sid = _insert_staff(cur, "Tăng Văn Tấn", employee_code="NV18", base_salary=7000000, work_block_id=blk_id)
    conn.commit()
    conn.close()

    # Tính lương tháng 10 rồi chốt (locked); tính lương tháng 11 để tạm tính (draft)
    assert isolated_hrm_client.post("/api/hrm/payroll/2026-10/calculate").status_code == 200
    assert isolated_hrm_client.post("/api/hrm/payroll/2026-10/lock").status_code == 200
    assert isolated_hrm_client.post("/api/hrm/payroll/2026-11/calculate").status_code == 200

    # Cho nghỉ việc với ngày nghỉ thực tế 28/10/2026
    r = isolated_hrm_client.post(f"/api/hrm/employees/{sid}/resign", json={"leave_date": "2026-10-28"})
    assert r.status_code == 200, r.text
    assert r.json()["removed_draft_lines"] == 1

    # Tháng 11 (draft) đã tự mất dòng NV18 mà không cần bấm Tính Lương lại
    p11 = isolated_hrm_client.get("/api/hrm/payroll/2026-11").json()
    assert all(l["staff_id"] != sid for l in p11["lines"])

    # Tháng 10 (locked) vẫn giữ nguyên lịch sử
    p10 = isolated_hrm_client.get("/api/hrm/payroll/2026-10").json()
    assert any(l["staff_id"] == sid for l in p10["lines"])


