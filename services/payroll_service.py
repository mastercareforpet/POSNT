"""Glue DB <-> payroll_engine: dựng dữ liệu tháng, tính / chốt / trả lương."""
import calendar
import json
import re
from datetime import date, datetime
from decimal import Decimal

from fastapi import HTTPException

from services.payroll_engine import Block, Rules, DayInput, classify_day, calc_payslip, std_days, to_min, fmt_min
from services.commission import sales_commission_by_staff, spa_commission_by_name

PAYROLL_CATEGORY = "Chi lương & hoa hồng nhân viên"
ADVANCE_CATEGORY = "Tạm ứng lương"
MANUAL_FIELDS = ("bonus_other", "fuel_other", "deduction_other")
MANUAL_TYPE_DEFAULTS = {
    "fuel": "Phụ cấp xăng xe / khác",
    "bonus": "Thưởng khác",
    "deduction": "Giảm trừ khác",
}


def normalize_manual_items(items) -> list:
    out = []
    for raw in (items or []):
        if not isinstance(raw, dict):
            continue
        t = str(raw.get("type") or "").strip().lower()
        if t == "deduct":
            t = "deduction"
        if t not in MANUAL_TYPE_DEFAULTS:
            continue
        amt = round(max(0.0, float(raw.get("amount") or 0)))
        if amt <= 0:
            continue
        lbl = str(raw.get("label") or "").strip() or MANUAL_TYPE_DEFAULTS[t]
        out.append({"type": t, "label": lbl, "amount": amt})
    return out


def parse_manual_items(raw_json, row_dict: dict = None) -> list:
    items = []
    if raw_json:
        try:
            parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
            items = normalize_manual_items(parsed)
        except Exception:
            items = []
    if items or not row_dict:
        return items
    # Tương thích dữ liệu cũ chỉ lưu 3 cột tổng mà chưa có manual_items_json
    fuel = round(max(0.0, float(row_dict.get("fuel_other") or 0)))
    bonus = round(max(0.0, float(row_dict.get("bonus_other") or 0)))
    deduct = round(max(0.0, float(row_dict.get("deduction_other") or 0)))
    note = str(row_dict.get("manual_note") or "").strip()
    non_zero = sum(1 for v in (fuel, bonus, deduct) if v > 0)
    if fuel > 0:
        items.append({"type": "fuel", "label": note if (note and non_zero == 1) else MANUAL_TYPE_DEFAULTS["fuel"], "amount": fuel})
    if bonus > 0:
        items.append({"type": "bonus", "label": note if (note and non_zero == 1) else MANUAL_TYPE_DEFAULTS["bonus"], "amount": bonus})
    if deduct > 0:
        items.append({"type": "deduction", "label": note if (note and non_zero == 1) else MANUAL_TYPE_DEFAULTS["deduction"], "amount": deduct})
    return items


def summarize_manual_items(items: list) -> str:
    parts = []
    for it in (items or []):
        sign = "-" if it["type"] == "deduction" else "+"
        amt_str = f"{int(round(it['amount'])):,}".replace(",", ".")
        parts.append(f"{it['label']}: {sign}{amt_str}đ")
    return "; ".join(parts)


def calculate_tenure(hire_date, end_date=None) -> str:
    """Tính thâm niên từ hire_date tới end_date (hoặc hôm nay) theo định dạng: X năm Y tháng Z ngày."""
    start = _d(hire_date)
    if not start:
        return "—"
    end = _d(end_date) or date.today()
    if end < start:
        return "0 năm 0 tháng 0 ngày"

    y = end.year - start.year
    m = end.month - start.month
    d = end.day - start.day

    if d < 0:
        m -= 1
        prev_m = 12 if end.month == 1 else end.month - 1
        prev_y = end.year - 1 if end.month == 1 else end.year
        days_in_prev_m = calendar.monthrange(prev_y, prev_m)[1]
        d += days_in_prev_m

    if m < 0:
        y -= 1
        m += 12

    return f"{y} năm {m} tháng {d} ngày"


def compute_staff_virtual_fields(cur, staff: dict, as_of_date: date = None) -> dict:
    """Tính toán động các trường biến thiên theo thời gian cho nhân viên."""
    target_d = as_of_date or date.today()
    target_iso = target_d.isoformat()

    leave_d = _d(staff.get("leave_date"))
    calc_end_d = leave_d if (leave_d and leave_d < target_d) else target_d
    tenure = calculate_tenure(staff.get("hire_date") or staff.get("probation_start"), calc_end_d)

    # Tình trạng hợp đồng
    if leave_d and leave_d <= target_d:
        contractual_status = "Nghỉ việc"
    else:
        off_d = _d(staff.get("official_date"))
        prob_d = _d(staff.get("probation_start")) or _d(staff.get("hire_date"))
        if off_d and target_d >= off_d:
            contractual_status = "Chính thức"
        elif prob_d and target_d >= prob_d:
            contractual_status = "Thử việc"
        else:
            contractual_status = "Chính thức" if staff.get("is_active", 1) else "Nghỉ việc"

    # Lũy kế điều chỉnh lương có hiệu lực đến target_d
    staff_id = staff.get("id")
    total_base_delta = 0.0
    total_allowance_delta = 0.0
    if staff_id and cur:
        cur.execute("""
            SELECT COALESCE(SUM(base_delta), 0) as b, COALESCE(SUM(allowance_delta), 0) as a
            FROM hrm_salary_adjustments
            WHERE staff_id = ? AND effective_date <= ?
        """, (staff_id, target_iso))
        adj = cur.fetchone()
        if adj:
            total_base_delta = float(adj["b"])
            total_allowance_delta = float(adj["a"])

    base_orig = float(staff.get("base_salary") or 0)
    allowance_orig = float(staff.get("allowance") or 0)
    base_effective = base_orig + total_base_delta
    allowance_effective = allowance_orig + total_allowance_delta
    total_salary = base_effective + allowance_effective
    probation_salary_85 = round(base_effective * 0.85)

    return {
        "tenure": tenure,
        "contractual_status": contractual_status,
        "total_base_delta": total_base_delta,
        "total_allowance_delta": total_allowance_delta,
        "base_salary_effective": base_effective,
        "allowance_effective": allowance_effective,
        "total_salary": total_salary,
        "probation_salary_85": probation_salary_85,
    }


def parse_month(month: str):
    if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", month or ""):
        raise HTTPException(400, "Tháng không hợp lệ, định dạng YYYY-MM")
    y, m = int(month[:4]), int(month[5:])
    return y, m, date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _d(s):
    return date.fromisoformat(str(s)[:10]) if s else None


def load_rules(cur) -> Rules:
    cur.execute("SELECT value FROM settings WHERE key = 'hrm_rules'")
    row = cur.fetchone()
    data = json.loads(row["value"]) if row and row["value"] else {}
    r = Rules()
    for k, v in data.items():
        if hasattr(r, k):
            cur_val = getattr(r, k)
            setattr(r, k, Decimal(str(v)) if isinstance(cur_val, Decimal) else type(cur_val)(v))
    return r


def row_to_block(row) -> Block:
    return Block(name=row["name"], start=to_min(row["start_time"]), end=to_min(row["end_time"]),
                 lunch=int(row["lunch_minutes"] or 0), std_hours=float(row["std_hours"] or 8),
                 off_sunday=bool(row["off_sunday"]), monthly_off_days=int(row["monthly_off_days"] or 0),
                 split=to_min(row["split_time"]) or 720)


def load_blocks(cur) -> dict:
    cur.execute("SELECT * FROM hrm_work_blocks")
    return {r["id"]: row_to_block(r) for r in cur.fetchall()}


def month_status(cur, y: int, m: int) -> str:
    cur.execute("SELECT status FROM payroll_periods WHERE month = ?", (f"{y:04d}-{m:02d}",))
    row = cur.fetchone()
    return row["status"] if row else "draft"


def assert_month_open(cur, d) -> None:
    d = _d(d)
    if month_status(cur, d.year, d.month) != "draft":
        raise HTTPException(400, f"Bảng lương tháng {d.month:02d}/{d.year} đã chốt, không sửa được dữ liệu của tháng này")


def is_tts_staff(staff, block: Block = None) -> bool:
    """Thực tập sinh (theo chức vụ hoặc khối ca ~4h) hưởng 100% mức lương hồ sơ, không áp 85% thử việc."""
    s = dict(staff)
    pos = (s.get("position") or "").lower()
    if "thực tập" in pos or "tts" in pos:
        return True
    if block is not None and ((0 < block.std_hours <= 4.5) or ("tts" in (block.name or "").lower())):
        return True
    return False


def is_probation(staff, d: date, block: Block = None) -> bool:
    if is_tts_staff(staff, block):
        return False
    start = _d(staff["probation_start"]) or _d(staff["hire_date"])
    official = _d(staff["official_date"])
    return bool(start) and d >= start and (official is None or d < official)


def is_employed(staff, d: date) -> bool:
    hire, leave = _d(staff["hire_date"]), _d(staff["leave_date"])
    return (hire is None or d >= hire) and (leave is None or d <= leave)


def salary_at(cur, staff, last_day: date):
    cur.execute("""SELECT COALESCE(SUM(base_delta),0) b, COALESCE(SUM(allowance_delta),0) a
                   FROM hrm_salary_adjustments WHERE staff_id = ? AND effective_date <= ?""",
                (staff["id"], last_day.isoformat()))
    adj = cur.fetchone()
    return int(round(float(staff["base_salary"] or 0) + float(adj["b"]))), int(round(float(staff["allowance"] or 0) + float(adj["a"])))


def build_days(cur, staff, block: Block, rules: Rules, first: date, last: date, today: date) -> list:
    cur.execute("SELECT * FROM staff_attendance WHERE staff_id = ? AND work_date BETWEEN ? AND ?",
                (staff["id"], first.isoformat(), last.isoformat()))
    att = {r["work_date"]: dict(r) for r in cur.fetchall()}
    cur.execute("SELECT holiday_date FROM hrm_holidays WHERE holiday_date BETWEEN ? AND ?", (first.isoformat(), last.isoformat()))
    holidays = {r["holiday_date"] for r in cur.fetchall()}
    cur.execute("SELECT * FROM staff_leaves WHERE staff_id = ? AND work_date BETWEEN ? AND ?",
                (staff["id"], first.isoformat(), last.isoformat()))
    leaves = {r["work_date"]: dict(r) for r in cur.fetchall()}
    exempt = bool(dict(staff).get("is_attendance_exempt"))  # staff có thể là sqlite3.Row (không có .get)
    parsed_punches = {
        wd: sorted(to_min(p) for p in json.loads(a["punches"] or "[]") if to_min(p) is not None)
        for wd, a in att.items()
    }
    has_any_punch = any(bool(plist) for plist in parsed_punches.values())
    has_manual_absent = any(
        a.get("source") == "manual" and not parsed_punches.get(wd) and not a.get("leave_type") and not a.get("waive")
        for wd, a in att.items()
    )
    period_no_att = not has_any_punch and not has_manual_absent
    out = []
    for n in range(1, last.day + 1):
        d = date(first.year, first.month, n)
        if d > today:
            break
        iso = d.isoformat()
        a = att.get(iso)
        l = leaves.get(iso)
        punches = parsed_punches.get(iso, [])
        leave_val = (
            a.get("leave_type")
            if (a and (a.get("leave_type") or a.get("source") == "manual"))
            else (l["leave_type"] if l else None)
        )
        waive_val = bool(a["waive"]) if a else False
        credit_ov = a.get("credit_override") if a else None
        out.append(classify_day(DayInput(
            work_date=d, punches=punches, leave=leave_val,
            is_holiday=iso in holidays, waive=waive_val,
            employed=is_employed(staff, d), probation=is_probation(staff, d, block),
            exempt=exempt, no_attendance_data=period_no_att,
            credit_override=credit_ov), block, rules))
    return out


def day_to_dict(r) -> dict:
    return {"date": r.work_date.isoformat(), "code": r.code, "credit": r.credit, "probation": r.probation,
            "check_in": fmt_min(r.check_in), "check_out": fmt_min(r.check_out), "worked_min": r.worked_min,
            "late_min": r.late_min, "early_min": r.early_min, "violations": r.violations, "penalty": r.penalty,
            "ot_suggest_hours": r.ot_suggest_hours, "holiday": r.holiday, "employed": r.employed, "waived": r.waived}


def payroll_staff(cur, first: date, last: date = None) -> list:
    if last is None:
        last = date(first.year, first.month, calendar.monthrange(first.year, first.month)[1])
    last_iso = last.isoformat()
    cur.execute("""SELECT * FROM staff
                   WHERE COALESCE(is_payroll_staff, 1) = 1
                     AND COALESCE(is_active, 1) = 1
                     AND (leave_date IS NULL OR TRIM(leave_date) = '' OR substr(TRIM(leave_date), 1, 10) >= ?)
                     AND (
                         (NULLIF(TRIM(COALESCE(hire_date, '')), '') IS NULL AND NULLIF(TRIM(COALESCE(probation_start, '')), '') IS NULL)
                         OR (NULLIF(TRIM(COALESCE(hire_date, '')), '') IS NOT NULL AND substr(TRIM(hire_date), 1, 10) <= ?)
                         OR (NULLIF(TRIM(COALESCE(probation_start, '')), '') IS NOT NULL AND substr(TRIM(probation_start), 1, 10) <= ?)
                     )
                   ORDER BY COALESCE(NULLIF(TRIM(employee_code), ''), 'zz'), id""",
                (first.isoformat(), last_iso, last_iso))
    return cur.fetchall()


def compute_line(cur, staff, y, m, first, last, today, rules, blocks, sales, spa, manual, prev_net=None) -> dict:
    s = dict(staff)
    anomalies = []
    block = blocks.get(s["work_block_id"])
    if not block:
        return {"staff_id": s["id"], "name": s["name"], "employee_code": s["employee_code"] or "",
                "block": "", "anomalies": ["Chưa gán khối làm việc"], "net_rounded": 0, "days": []}
    days = build_days(cur, s, block, rules, first, last, today)
    base, allowance = salary_at(cur, s, last)
    cur.execute("SELECT work_date, hours FROM staff_overtime WHERE staff_id = ? AND work_date BETWEEN ? AND ?",
                (s["id"], first.isoformat(), last.isoformat()))
    ot_off = ot_prob = 0.0
    for o in cur.fetchall():
        if is_probation(s, _d(o["work_date"]), block):
            ot_prob += float(o["hours"])
        else:
            ot_off += float(o["hours"])
    cur.execute("SELECT COALESCE(SUM(amount),0) FROM staff_advances WHERE staff_id = ? AND advance_date BETWEEN ? AND ?",
                (s["id"], first.isoformat(), last.isoformat()))
    advances = int(round(float(cur.fetchone()[0])))
    bday = _d(s["birthday"])
    spa_rec = spa.get((s["name"] or "").strip().lower(), {}) if int(s.get("enable_spa_commission", 1) or 0) else {}
    p = calc_payslip(
        base_salary=base, allowance=allowance, std_days_month=std_days(block, y, m), std_hours=block.std_hours,
        days=days, ot_hours_official=ot_off, ot_hours_probation=ot_prob,
        commission=int(sales.get(s["id"], {}).get("commission", 0)),
        spa_commission=int(spa_rec.get("commission", 0)), tips=int(spa_rec.get("tips", 0)),
        advances=advances, fuel_other=int(manual.get("fuel_other", 0)), bonus_other=int(manual.get("bonus_other", 0)),
        deduction_other=int(manual.get("deduction_other", 0)), birthday_in_month=bool(bday and bday.month == m),
        has_contract=bool(s.get("has_contract")),
        dependents_count=int(s.get("dependents_count") or 0),
        insurance_salary=float(s.get("insurance_salary") or 0),
        is_insurance_exempt=bool(s.get("is_insurance_exempt")),
        attendance_exempt=bool(s.get("is_attendance_exempt")),
        is_tts=is_tts_staff(s, block),
        rules=rules)
    if p["net_rounded"] > 0 and not (s["bank_account"] or "").strip():
        anomalies.append("Thiếu số tài khoản ngân hàng")
    if p["net_rounded"] < 0:
        anomalies.append("Thực lãnh âm (phạt + tạm ứng lớn hơn lương)")
    if (s["probation_start"] or s["hire_date"]) and not s["official_date"] and any(d.probation for d in days):
        anomalies.append("Đang thử việc nhưng chưa có ngày chính thức")
    if not (s["device_code"] or "").strip() and not s["is_spa_worker"] and not s.get("is_attendance_exempt") and not s.get("allow_remote_checkin"):
        anomalies.append("Chưa có mã máy chấm công")
    if s.get("is_attendance_exempt") and p["days_official"] + p["days_probation"] > p["std_days"]:
        anomalies.append(f"Miễn chấm công: {p['days_official'] + p['days_probation']:g} công > {p['std_days']} chuẩn, chưa nhập ngày nghỉ?")
    credit = p["days_official"] + p["days_probation"]
    if base > 0 and credit == 0 and any(d.employed for d in days):
        anomalies.append("Có lương nhưng 0 công — thiếu dữ liệu chấm công?")
    # TTS không ký HĐLĐ nên không áp lương tối thiểu vùng
    if 0 < base < rules.min_wage and "thực tập" not in (s["position"] or "").lower():
        anomalies.append(f"Lương CB {base:,} thấp hơn lương tối thiểu vùng {rules.min_wage:,}".replace(",", "."))
    if prev_net and prev_net > 0:
        pct = (p["net_rounded"] - prev_net) * 100 / prev_net
        if abs(pct) >= rules.alert_change_pct:
            anomalies.append(f"Thực lãnh {pct:+.0f}% so với tháng trước ({prev_net:,.0f} → {p['net_rounded']:,})".replace(",", "."))
    in_prob = (p["days_probation"] > 0 and p["days_official"] == 0) or is_probation(s, last, block)
    p.update({"staff_id": s["id"], "name": s["name"], "employee_code": s["employee_code"] or "",
              "position": s["position"] or "", "block": block.name,
              "contractual_status": "Thử việc" if in_prob else "Chính thức",
              "total_days": round(float(credit), 2),
              "anomalies": anomalies,
              "sales_net": int(sales.get(s["id"], {}).get("net", 0)),
              "days": [day_to_dict(x) for x in days]})
    return p


def _period(cur, month, create=False):
    cur.execute("SELECT * FROM payroll_periods WHERE month = ?", (month,))
    row = cur.fetchone()
    if not row and create:
        cur.execute("INSERT INTO payroll_periods (month, status) VALUES (?, 'draft')", (month,))
        cur.execute("SELECT * FROM payroll_periods WHERE month = ?", (month,))
        row = cur.fetchone()
    return row


def calculate_period(cur, month: str, today: date = None) -> dict:
    y, m, first, last = parse_month(month)
    today = today or date.today()
    period = _period(cur, month, create=True)
    if period["status"] != "draft":
        raise HTTPException(400, "Bảng lương đã chốt, mở khóa trước khi tính lại")
    rules, blocks = load_rules(cur), load_blocks(cur)
    cur.execute("SELECT id, COALESCE(enable_tmdt_commission, 1) as tmdt_on FROM staff")
    tmdt_flags = {r["id"]: int(r["tmdt_on"]) for r in cur.fetchall()}
    sales = sales_commission_by_staff(cur, f"{first} 00:00:00", f"{last} 23:59:59")
    # Cộng hoa hồng Sales Pancake (đơn POSCAKE theo NV đã gán ở TMĐT > Pancake) vào dòng "Hoa hồng bán"
    from services.pancake import commission_by_staff as pancake_commission_by_staff
    for sid, pc in pancake_commission_by_staff(cur, first.isoformat(), last.isoformat()).items():
        if not tmdt_flags.get(sid, 1):
            continue
        rec = sales.setdefault(sid, {"commission": 0, "net": 0})
        rec["commission"] = rec.get("commission", 0) + pc["commission"]
        rec["net"] = rec.get("net", 0) + pc["revenue"]
    # Cộng hoa hồng KOC/KOL TikTok (theo nguồn/chiến dịch đã gán nhân viên phụ trách ở TMĐT > KOC/KOL)
    from services.koc_service import commission_by_staff as koc_commission_by_staff
    for sid, kc in koc_commission_by_staff(cur, month).items():
        if not tmdt_flags.get(sid, 1):
            continue
        rec = sales.setdefault(sid, {"commission": 0, "net": 0})
        rec["commission"] = rec.get("commission", 0) + kc["commission"]
    spa = spa_commission_by_name(cur, first.isoformat(), last.isoformat())
    cur.execute("SELECT * FROM payroll_lines WHERE period_id = ?", (period["id"],))
    existing = {r["staff_id"]: r for r in cur.fetchall()}
    # Thực lãnh tháng trước (bất kỳ trạng thái) để cảnh báo biến động
    prev_y, prev_m = (y - 1, 12) if m == 1 else (y, m - 1)
    cur.execute("""SELECT pl.staff_id, pl.net_pay FROM payroll_lines pl JOIN payroll_periods pp ON pp.id = pl.period_id
                   WHERE pp.month = ?""", (f"{prev_y:04d}-{prev_m:02d}",))
    prev_net = {r["staff_id"]: float(r["net_pay"] or 0) for r in cur.fetchall()}
    seen = set()
    for s in payroll_staff(cur, first, last):
        ex = existing.get(s["id"])
        ex_dict = dict(ex) if ex else {}
        manual = {k: float(ex_dict.get(k) or 0) for k in MANUAL_FIELDS} if ex_dict else {}
        line = compute_line(cur, s, y, m, first, last, today, rules, blocks, sales, spa, manual, prev_net.get(s["id"]))
        if ex_dict:
            line["manual_items"] = parse_manual_items(ex_dict.get("manual_items_json"), ex_dict)
        seen.add(s["id"])
        cur.execute("""INSERT INTO payroll_lines (period_id, staff_id, data_json, net_pay) VALUES (?, ?, ?, ?)
                       ON CONFLICT(period_id, staff_id) DO UPDATE SET data_json = excluded.data_json, net_pay = excluded.net_pay""",
                    (period["id"], s["id"], json.dumps(line, ensure_ascii=False), line["net_rounded"]))
    for sid, ex in existing.items():
        if sid not in seen and not ex["cashbook_id"]:
            cur.execute("DELETE FROM payroll_lines WHERE id = ?", (ex["id"],))
    return get_period(cur, month)


def get_period(cur, month: str) -> dict:
    parse_month(month)
    period = _period(cur, month)
    if not period:
        return {"month": month, "status": "draft", "lines": [], "totals": {}}
    cur.execute("""SELECT pl.*, c.code AS cashbook_code FROM payroll_lines pl
                   LEFT JOIN cashbook c ON c.id = pl.cashbook_id WHERE pl.period_id = ? ORDER BY pl.id""", (period["id"],))
    lines = []
    for r in cur.fetchall():
        r_dict = dict(r)
        data = json.loads(r_dict.get("data_json") or "{}")
        data.update({k: float(r_dict.get(k) or 0) for k in MANUAL_FIELDS})
        if "total_days" not in data:
            data["total_days"] = round(float(data.get("days_official") or 0) + float(data.get("days_probation") or 0), 2)
        manual_items = parse_manual_items(r_dict.get("manual_items_json"), r_dict)
        data.update({"line_id": r_dict["id"], "net_pay": float(r_dict.get("net_pay") or 0),
                     "manual_note": r_dict.get("manual_note") or "", "manual_items": manual_items,
                     "cashbook_id": r_dict.get("cashbook_id"), "cashbook_code": r_dict.get("cashbook_code"),
                     "paid_at": r_dict.get("paid_at")})
        lines.append(data)
    keys = ("days_official", "days_probation", "total_days", "base_salary", "probation_salary",
            "pay_official", "pay_probation", "pay_days", "allowance", "fuel_other", "holiday_pay",
            "commission", "spa_commission", "tips", "ot_pay", "attendance_bonus", "birthday_bonus",
            "bonus_other", "gross", "penalties", "advances", "deduction_other", "insurance", "pit", "net_pay")
    totals = {k: sum(float(l.get(k) or 0) for l in lines) for k in keys}
    return {"month": month, "status": period["status"], "locked_at": period["locked_at"],
            "locked_by": period["locked_by"], "lines": lines, "totals": totals}


def update_manual(cur, month: str, staff_id: int, fields: dict, today: date = None) -> dict:
    y, m, first, last = parse_month(month)
    period = _period(cur, month)
    if period and period["status"] != "draft":
        raise HTTPException(400, "Chỉ sửa được khi bảng lương đang ở trạng thái tạm tính")
    if not period:
        calculate_period(cur, month, today)
        period = _period(cur, month)
    cur.execute("SELECT * FROM payroll_lines WHERE period_id = ? AND staff_id = ?", (period["id"], staff_id))
    row = cur.fetchone()
    if not row:
        calculate_period(cur, month, today)
        cur.execute("SELECT * FROM payroll_lines WHERE period_id = ? AND staff_id = ?", (period["id"], staff_id))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Nhân viên không có trong bảng lương tháng này")
    row_dict = dict(row)
    cur.execute("PRAGMA table_info(payroll_lines)")
    if "manual_items_json" not in {c[1] for c in cur.fetchall()}:
        cur.execute("ALTER TABLE payroll_lines ADD COLUMN manual_items_json TEXT DEFAULT '[]'")

    sets, vals = [], []
    if fields.get("manual_items") is not None:
        items = normalize_manual_items(fields["manual_items"])
        fuel_sum = float(sum(it["amount"] for it in items if it["type"] == "fuel"))
        bonus_sum = float(sum(it["amount"] for it in items if it["type"] == "bonus"))
        deduct_sum = float(sum(it["amount"] for it in items if it["type"] == "deduction"))
        note_in = str(fields.get("manual_note") or "").strip()
        final_note = note_in if note_in else summarize_manual_items(items)
        sets.extend(["fuel_other = ?", "bonus_other = ?", "deduction_other = ?", "manual_note = ?", "manual_items_json = ?"])
        vals.extend([fuel_sum, bonus_sum, deduct_sum, final_note, json.dumps(items, ensure_ascii=False)])
    else:
        updated_row = dict(row_dict)
        for k in MANUAL_FIELDS:
            if fields.get(k) is not None:
                sets.append(f"{k} = ?")
                vals.append(float(fields[k]))
                updated_row[k] = float(fields[k])
        if fields.get("manual_note") is not None:
            sets.append("manual_note = ?")
            vals.append(fields["manual_note"])
            updated_row["manual_note"] = fields["manual_note"]
        synced_items = parse_manual_items(None, updated_row)
        sets.append("manual_items_json = ?")
        vals.append(json.dumps(synced_items, ensure_ascii=False))

    if sets:
        cur.execute(f"UPDATE payroll_lines SET {', '.join(sets)} WHERE period_id = ? AND staff_id = ?", (*vals, period["id"], staff_id))
    return calculate_period(cur, month, today)


def lock_period(cur, month: str, user_name: str) -> dict:
    period = _period(cur, month)
    if not period or period["status"] != "draft":
        raise HTTPException(400, "Chỉ chốt được bảng lương đang tạm tính")
    cur.execute("SELECT COUNT(*) FROM payroll_lines WHERE period_id = ?", (period["id"],))
    if cur.fetchone()[0] == 0:
        raise HTTPException(400, "Bảng lương trống, bấm Tính lương trước")
    cur.execute("SELECT value FROM settings WHERE key = 'hrm_rules'")
    rules = cur.fetchone()
    cur.execute("UPDATE payroll_periods SET status = 'locked', rules_json = ?, locked_at = ?, locked_by = ? WHERE id = ?",
                (rules["value"] if rules else "{}", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), user_name, period["id"]))
    return get_period(cur, month)


def unlock_period(cur, month: str) -> dict:
    period = _period(cur, month)
    if not period or period["status"] != "locked":
        raise HTTPException(400, "Chỉ mở khóa được bảng lương đã chốt và chưa trả")
    cur.execute("SELECT COUNT(*) FROM payroll_lines WHERE period_id = ? AND cashbook_id IS NOT NULL", (period["id"],))
    if cur.fetchone()[0]:
        raise HTTPException(400, "Đã có phiếu chi lương, xóa phiếu chi trước khi mở khóa")
    cur.execute("UPDATE payroll_periods SET status = 'draft', locked_at = NULL, locked_by = NULL WHERE id = ?", (period["id"],))
    return get_period(cur, month)


def pay_period(cur, month: str, account_id: int, staff_ids, user_name: str) -> dict:
    from routers.cashbook import generate_cashbook_code
    period = _period(cur, month)
    if not period or period["status"] not in ("locked", "paid"):
        raise HTTPException(400, "Phải chốt bảng lương trước khi trả")
    cur.execute("SELECT id FROM payment_accounts WHERE id = ? AND is_active = 1", (account_id,))
    if not cur.fetchone():
        raise HTTPException(400, "Tài khoản chi không hợp lệ")
    y, m = int(month[:4]), int(month[5:])
    cur.execute("""SELECT pl.*, s.name FROM payroll_lines pl JOIN staff s ON s.id = pl.staff_id
                   WHERE pl.period_id = ? AND pl.cashbook_id IS NULL AND pl.net_pay > 0""", (period["id"],))
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    paid = 0
    for line in cur.fetchall():
        if staff_ids and line["staff_id"] not in staff_ids:
            continue
        code = generate_cashbook_code(cur, "PC-LG")
        cur.execute("""INSERT INTO cashbook (code, type, category, amount, ref_type, ref_id, note, account_id, fund_source, created_by, created_at)
                       VALUES (?, 'out', ?, ?, 'payroll', ?, ?, ?, 'COMPANY', ?, ?)""",
                    (code, PAYROLL_CATEGORY, line["net_pay"], line["id"], f"Lương {m:02d}/{y} - {line['name']}", account_id, user_name, now))
        cur.execute("UPDATE payroll_lines SET cashbook_id = ?, paid_at = ? WHERE id = ?", (cur.lastrowid, now, line["id"]))
        paid += 1
    cur.execute("SELECT COUNT(*) FROM payroll_lines WHERE period_id = ? AND cashbook_id IS NULL AND net_pay > 0", (period["id"],))
    if cur.fetchone()[0] == 0:
        cur.execute("UPDATE payroll_periods SET status = 'paid' WHERE id = ?", (period["id"],))
    res = get_period(cur, month)
    res["paid_count"] = paid
    return res


def on_cashbook_deleted(cur, voucher_id: int) -> None:
    """Gọi từ delete_cashbook_voucher: hoàn tác phiếu chi lương / tạm ứng."""
    cur.execute("SELECT period_id FROM payroll_lines WHERE cashbook_id = ?", (voucher_id,))
    row = cur.fetchone()
    if row:
        cur.execute("UPDATE payroll_lines SET cashbook_id = NULL, paid_at = NULL WHERE cashbook_id = ?", (voucher_id,))
        cur.execute("UPDATE payroll_periods SET status = 'locked' WHERE id = ? AND status = 'paid'", (row["period_id"],))
    cur.execute("DELETE FROM staff_advances WHERE cashbook_id = ?", (voucher_id,))
