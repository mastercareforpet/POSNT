"""Service tổng hợp và xuất báo cáo chi tiết tính lương cho Sếp xem (JSON cho In/PDF + Excel 5 sheet)."""

import io
from datetime import date, datetime
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from services import payroll_service as ps
from services.commission import sales_commission_by_staff, spa_commission_by_name


_DOW_VI = ["T2", "T3", "T4", "T5", "T6", "T7", "CN"]
_STATUS_LABEL = {
    "draft": "TẠM TÍNH",
    "locked": "ĐÃ CHỐT",
    "paid": "ĐÃ CHI TRẢ",
}
_VIOLATION_LABEL = {
    "late": "Đi trễ",
    "early": "Về sớm",
    "missing_in": "Quên chấm vào",
    "missing_out": "Quên chấm ra",
    "absent": "Vắng không phép",
}


def _fmt_date_vn(iso_str: str) -> tuple[str, str]:
    """Trả về (DD/MM/YYYY, Thứ) từ chuỗi ISO YYYY-MM-DD."""
    s = str(iso_str or "")[:10]
    try:
        d = date.fromisoformat(s)
        return d.strftime("%d/%m/%Y"), _DOW_VI[d.weekday()]
    except Exception:
        return s, ""


def _fmt_money_vn(val: float) -> str:
    return f"{int(round(float(val or 0))):,}".replace(",", ".") + " đ"


def _load_shop_info(cur) -> dict:
    cur.execute(
        "SELECT key, value FROM settings WHERE key IN ('shop_name', 'shop_address', 'shop_phone')"
    )
    rows = {r["key"]: (r["value"] or "") for r in cur.fetchall()}
    return {
        "shop_name": rows.get("shop_name") or "CỬA HÀNG",
        "shop_address": rows.get("shop_address") or "",
        "shop_phone": rows.get("shop_phone") or "",
    }


def _safe_pancake_commissions(cur, first_iso: str, last_iso: str) -> dict:
    try:
        from services.pancake import commission_by_staff as pancake_commission_by_staff
        return pancake_commission_by_staff(cur, first_iso, last_iso) or {}
    except Exception:
        return {}


def _safe_koc_commissions(cur, month: str) -> dict:
    try:
        from services.koc_service import commission_by_staff as koc_commission_by_staff
        return koc_commission_by_staff(cur, month) or {}
    except Exception:
        return {}


def _build_formula_explanations(line: dict, ot_mult: float, comm_src: dict) -> list[dict]:
    """Tạo danh sách diễn giải công thức tính cho từng khoản thu nhập & giảm trừ của 1 NV."""
    std_days = float(line.get("std_days") or 0)
    std_hours = float(line.get("std_hours") or 8)
    base_sal = float(line.get("base_salary") or 0)
    prob_sal = float(line.get("probation_salary") or 0)
    days_off = float(line.get("days_official") or 0)
    days_prob = float(line.get("days_probation") or 0)
    pay_off = float(line.get("pay_official") or 0)
    pay_prob = float(line.get("pay_probation") or 0)
    daily_off = round(base_sal / std_days) if std_days > 0 else 0
    daily_prob = round(prob_sal / std_days) if std_days > 0 else 0

    rows = []
    if days_off > 0 or pay_off > 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Lương công chính thức",
            "formula": f"{_fmt_money_vn(base_sal)} / {std_days:g} công × {days_off:g} công (đơn giá {_fmt_money_vn(daily_off)}/ngày)",
            "amount": pay_off,
        })
    if days_prob > 0 or pay_prob > 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Lương công thử việc",
            "formula": f"{_fmt_money_vn(prob_sal)} / {std_days:g} công × {days_prob:g} công (đơn giá {_fmt_money_vn(daily_prob)}/ngày)",
            "amount": pay_prob,
        })
    if days_off == 0 and days_prob == 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Lương theo ngày công",
            "formula": f"0 công / {std_days:g} công chuẩn (Lương CB {_fmt_money_vn(base_sal)})",
            "amount": float(line.get("pay_days") or 0),
        })

    if float(line.get("allowance") or 0) > 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Phụ cấp cố định",
            "formula": "Phụ cấp theo hồ sơ nhân sự",
            "amount": float(line.get("allowance") or 0),
        })

    for it in line.get("manual_items") or []:
        if it.get("type") == "fuel" and float(it.get("amount") or 0) > 0:
            rows.append({
                "group": "Thu nhập",
                "item": f"Phụ cấp: {it.get('label') or 'Xăng xe/Khác'}",
                "formula": it.get("note") or "Nhập bổ sung",
                "amount": float(it["amount"]),
            })

    if float(line.get("holiday_pay") or 0) > 0:
        h_off = float(line.get("holiday_days_official") or 0)
        h_prob = float(line.get("holiday_days_probation") or 0)
        rows.append({
            "group": "Thu nhập",
            "item": "Lương ngày lễ",
            "formula": f"{h_off:g} ngày CT + {h_prob:g} ngày TV (ngày lễ có chấm công)",
            "amount": float(line.get("holiday_pay") or 0),
        })

    # Tách rõ nguồn hoa hồng bán hàng
    if comm_src.get("pos_commission", 0) > 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Hoa hồng bán lẻ POS",
            "formula": f"Doanh số thuần {_fmt_money_vn(comm_src.get('pos_net', 0))}",
            "amount": float(comm_src["pos_commission"]),
        })
    if comm_src.get("pancake_commission", 0) > 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Hoa hồng Sàn TMĐT / Pancake",
            "formula": f"Doanh thu Pancake {_fmt_money_vn(comm_src.get('pancake_revenue', 0))}",
            "amount": float(comm_src["pancake_commission"]),
        })
    if comm_src.get("koc_commission", 0) > 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Hoa hồng KOC / KOL TikTok",
            "formula": "Theo chiến dịch & link video KOC trong tháng",
            "amount": float(comm_src["koc_commission"]),
        })
    # Trường hợp bảng lương lưu tổng commission khác tổng 3 nguồn (VD kỳ cũ đã chốt)
    saved_comm = float(line.get("commission") or 0)
    sum_src_comm = (
        float(comm_src.get("pos_commission") or 0)
        + float(comm_src.get("pancake_commission") or 0)
        + float(comm_src.get("koc_commission") or 0)
    )
    if saved_comm > 0 and abs(saved_comm - sum_src_comm) >= 1:
        rows.append({
            "group": "Thu nhập",
            "item": "Hoa hồng bán (chênh lệch / đã chốt)",
            "formula": f"Tổng đã lưu {_fmt_money_vn(saved_comm)} vs nguồn hiện tại {_fmt_money_vn(sum_src_comm)}",
            "amount": saved_comm - sum_src_comm,
        })

    if float(line.get("spa_commission") or 0) > 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Hoa hồng Spa / Dịch vụ",
            "formula": "Theo tỷ lệ dịch vụ Spa hoàn thành",
            "amount": float(line.get("spa_commission") or 0),
        })
    if float(line.get("tips") or 0) > 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Tiền Tip khách tặng",
            "formula": "Tổng Tip ghi nhận trên bill Spa",
            "amount": float(line.get("tips") or 0),
        })
    if float(line.get("attendance_bonus") or 0) > 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Thưởng chuyên cần",
            "formula": f"Đạt công chuẩn ({days_off + days_prob:g}/{std_days:g} công) & không vi phạm",
            "amount": float(line.get("attendance_bonus") or 0),
        })
    if float(line.get("birthday_bonus") or 0) > 0:
        rows.append({
            "group": "Thu nhập",
            "item": "Thưởng sinh nhật",
            "formula": "Sinh nhật trong tháng & có phát sinh ngày công",
            "amount": float(line.get("birthday_bonus") or 0),
        })

    for it in line.get("manual_items") or []:
        if it.get("type") == "bonus" and float(it.get("amount") or 0) > 0:
            rows.append({
                "group": "Thu nhập",
                "item": f"Thưởng: {it.get('label') or 'Thưởng khác'}",
                "formula": it.get("note") or "Nhập bổ sung",
                "amount": float(it["amount"]),
            })

    ot_off = float(line.get("ot_hours_official") or 0)
    ot_prob = float(line.get("ot_hours_probation") or 0)
    if float(line.get("ot_pay") or 0) > 0:
        hourly_off = round(daily_off / std_hours) if std_hours > 0 else 0
        rows.append({
            "group": "Thu nhập",
            "item": "Tiền tăng ca (OT)",
            "formula": f"{ot_off:g}h CT + {ot_prob:g}h TV × hệ số {ot_mult:g} (giờ CT ~{_fmt_money_vn(hourly_off)}/h)",
            "amount": float(line.get("ot_pay") or 0),
        })

    # Giảm trừ
    if float(line.get("penalties") or 0) > 0:
        viol_days = sum(1 for d in (line.get("days") or []) if float(d.get("penalty") or 0) > 0)
        rows.append({
            "group": "Giảm trừ",
            "item": "Phạt đi trễ / quên quẹt / vắng",
            "formula": f"Phát sinh trên {viol_days} ngày chấm công (chi tiết ở bảng ngày công)",
            "amount": -float(line.get("penalties") or 0),
        })
    if float(line.get("advances") or 0) > 0:
        rows.append({
            "group": "Giảm trừ",
            "item": "Tạm ứng trong tháng",
            "formula": "Tổng các phiếu tạm ứng đã duyệt trong kỳ",
            "amount": -float(line.get("advances") or 0),
        })
    for it in line.get("manual_items") or []:
        if it.get("type") == "deduction" and float(it.get("amount") or 0) > 0:
            rows.append({
                "group": "Giảm trừ",
                "item": f"Giảm trừ: {it.get('label') or 'Trừ khác'}",
                "formula": it.get("note") or "Nhập bổ sung",
                "amount": -float(it["amount"]),
            })
    if float(line.get("insurance") or 0) > 0:
        rows.append({
            "group": "Giảm trừ",
            "item": "BHXH / BHYT / BHTN",
            "formula": "Khấu trừ bảo hiểm theo chế độ hợp đồng",
            "amount": -float(line.get("insurance") or 0),
        })
    if float(line.get("pit") or 0) > 0:
        rows.append({
            "group": "Giảm trừ",
            "item": "Thuế TNCN",
            "formula": f"Thu nhập tính thuế {_fmt_money_vn(line.get('assessable_income') or 0)}",
            "amount": -float(line.get("pit") or 0),
        })

    return rows


def build_boss_payroll_report(cur, month: str) -> dict:
    """Tổng hợp toàn bộ dữ liệu chi tiết tính lương cho sếp xem (Excel & In/PDF)."""
    y, m, first, last = ps.parse_month(month)
    period = ps.get_period(cur, month)
    rules = ps.load_rules(cur)
    shop = _load_shop_info(cur)

    # Thông tin nhân sự & ngân hàng
    cur.execute("""
        SELECT s.id, s.employee_code, s.name, s.position, s.department, s.role,
               s.hire_date, s.probation_start, s.official_date,
               s.bank_account, s.bank_name, s.bank_branch,
               COALESCE(s.enable_tmdt_commission, 1) AS enable_tmdt_commission,
               COALESCE(s.enable_spa_commission, 1) AS enable_spa_commission,
               b.name AS block_name
        FROM staff s
        LEFT JOIN hrm_work_blocks b ON b.id = s.work_block_id
    """)
    staff_map = {r["id"]: dict(r) for r in cur.fetchall()}

    # Hoa hồng theo nguồn
    pos_sales = sales_commission_by_staff(cur, f"{first} 00:00:00", f"{last} 23:59:59")
    pancake_sales = _safe_pancake_commissions(cur, first.isoformat(), last.isoformat())
    koc_sales = _safe_koc_commissions(cur, month)
    spa_sales = spa_commission_by_name(cur, first.isoformat(), last.isoformat())

    # Tạm ứng chi tiết theo NV
    cur.execute("""
        SELECT a.staff_id, a.advance_date, a.amount, a.note, a.created_by, c.code AS cashbook_code
        FROM staff_advances a
        LEFT JOIN cashbook c ON c.id = a.cashbook_id
        WHERE a.advance_date BETWEEN ? AND ?
        ORDER BY a.advance_date ASC, a.id ASC
    """, (first.isoformat(), last.isoformat()))
    adv_by_staff = {}
    for r in cur.fetchall():
        d_fmt, dow = _fmt_date_vn(r["advance_date"])
        adv_by_staff.setdefault(r["staff_id"], []).append({
            "date": r["advance_date"],
            "date_vn": d_fmt,
            "dow": dow,
            "amount": float(r["amount"] or 0),
            "note": r["note"] or "",
            "cashbook_code": r["cashbook_code"] or "",
            "created_by": r["created_by"] or "",
        })

    # Tăng ca chi tiết theo NV
    cur.execute("""
        SELECT work_date, staff_id, hours, note, approved_by
        FROM staff_overtime
        WHERE work_date BETWEEN ? AND ?
        ORDER BY work_date ASC, id ASC
    """, (first.isoformat(), last.isoformat()))
    ot_by_staff = {}
    for r in cur.fetchall():
        d_fmt, dow = _fmt_date_vn(r["work_date"])
        ot_by_staff.setdefault(r["staff_id"], []).append({
            "date": r["work_date"],
            "date_vn": d_fmt,
            "dow": dow,
            "hours": float(r["hours"] or 0),
            "note": r["note"] or "",
            "approved_by": r["approved_by"] or "",
        })

    ot_mult = float(rules.ot_multiplier)
    enriched_lines = []
    sum_pos_comm = sum_pk_comm = sum_koc_comm = sum_deduct_all = 0.0

    for raw in period.get("lines") or []:
        line = dict(raw)
        sid = line.get("staff_id")
        st = staff_map.get(sid, {})
        tmdt_on = int(st.get("enable_tmdt_commission", 1) or 0) == 1
        spa_on = int(st.get("enable_spa_commission", 1) or 0) == 1

        pos_rec = pos_sales.get(sid, {})
        pk_rec = pancake_sales.get(sid, {}) if tmdt_on else {}
        koc_rec = koc_sales.get(sid, {}) if tmdt_on else {}
        spa_rec = spa_sales.get((st.get("name") or line.get("name") or "").strip().lower(), {}) if spa_on else {}

        comm_src = {
            "pos_net": float(pos_rec.get("net") or 0),
            "pos_commission": float(pos_rec.get("commission") or 0),
            "pancake_revenue": float(pk_rec.get("revenue") or 0),
            "pancake_commission": float(pk_rec.get("commission") or 0),
            "koc_commission": float(koc_rec.get("commission") or 0),
            "spa_commission": float(line.get("spa_commission") or spa_rec.get("commission") or 0),
            "tips": float(line.get("tips") or spa_rec.get("tips") or 0),
        }
        sum_pos_comm += comm_src["pos_commission"]
        sum_pk_comm += comm_src["pancake_commission"]
        sum_koc_comm += comm_src["koc_commission"]

        std_days = float(line.get("std_days") or 0)
        base_sal = float(line.get("base_salary") or 0)
        prob_sal = float(line.get("probation_salary") or 0)
        total_deduct = (
            float(line.get("penalties") or 0)
            + float(line.get("advances") or 0)
            + float(line.get("deduction_other") or 0)
            + float(line.get("insurance") or 0)
            + float(line.get("pit") or 0)
        )
        sum_deduct_all += total_deduct

        days_enriched = []
        for d in line.get("days") or []:
            d_fmt, dow = _fmt_date_vn(d.get("date"))
            viols = [_VIOLATION_LABEL.get(v, v) for v in (d.get("violations") or [])]
            days_enriched.append({
                **d,
                "date_vn": d_fmt,
                "dow": dow,
                "violations_label": ", ".join(viols) if viols else "Đúng giờ",
            })

        line["position"] = line.get("position") or st.get("position") or ""
        line["department"] = st.get("department") or ""
        line["block"] = line.get("block") or st.get("block_name") or ""
        line["bank_account"] = st.get("bank_account") or ""
        line["bank_name"] = st.get("bank_name") or ""
        line["bank_branch"] = st.get("bank_branch") or ""
        line["daily_rate_official"] = round(base_sal / std_days) if std_days > 0 else 0
        line["daily_rate_probation"] = round(prob_sal / std_days) if std_days > 0 else 0
        line["total_deductions"] = total_deduct
        line["commission_sources"] = comm_src
        line["advances_detail"] = adv_by_staff.get(sid, [])
        line["overtime_detail"] = ot_by_staff.get(sid, [])
        line["days"] = days_enriched
        line["formulas"] = _build_formula_explanations(line, ot_mult, comm_src)
        enriched_lines.append(line)

    totals = dict(period.get("totals") or {})
    totals["pos_commission"] = sum_pos_comm
    totals["pancake_commission"] = sum_pk_comm
    totals["koc_commission"] = sum_koc_comm
    totals["total_deductions"] = sum_deduct_all
    totals["headcount"] = len(enriched_lines)

    return {
        "month": month,
        "month_vn": f"{month[5:]}/{month[:4]}",
        "period_from": first.strftime("%d/%m/%Y"),
        "period_to": last.strftime("%d/%m/%Y"),
        "status": period.get("status") or "draft",
        "status_label": _STATUS_LABEL.get(period.get("status") or "draft", "TẠM TÍNH"),
        "locked_at": period.get("locked_at"),
        "locked_by": period.get("locked_by"),
        "generated_at": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "shop": shop,
        "ot_multiplier": ot_mult,
        "lines": enriched_lines,
        "totals": totals,
    }


def generate_boss_payroll_excel(report: dict) -> io.BytesIO:
    """Sinh file Excel 5 sheet chuẩn chỉnh cho sếp duyệt lương."""
    wb = openpyxl.Workbook()

    font_title = Font(name="Arial", size=14, bold=True, color="0F172A")
    font_sub = Font(name="Arial", size=10, italic=True, color="475569")
    font_hdr = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    font_sec = Font(name="Arial", size=10, bold=True, color="0F172A")
    font_body = Font(name="Arial", size=10, color="1E293B")
    font_bold = Font(name="Arial", size=10, bold=True, color="0F172A")
    font_net = Font(name="Arial", size=10, bold=True, color="065F46")
    font_deduct = Font(name="Arial", size=10, color="BE123C")

    fill_hdr = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    fill_total = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    fill_sec = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")
    fill_zebra = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    fill_net = PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid")

    thin = Side(style="thin", color="CBD5E1")
    border_all = Border(left=thin, right=thin, top=thin, bottom=thin)

    month_vn = report["month_vn"]
    shop_name = report["shop"]["shop_name"]
    lines = report["lines"]
    totals = report["totals"]

    # ── Sheet 1: Tong_Hop_Luong ──
    ws1 = wb.active
    ws1.title = "Tong_Hop_Luong"
    ws1.append([f"{shop_name} — BÁO CÁO TỔNG HỢP LƯƠNG THÁNG {month_vn} ({report['status_label']})"])
    ws1["A1"].font = font_title
    ws1.append([f"Kỳ công: {report['period_from']} - {report['period_to']} | Tổng nhân sự: {len(lines)} | Xuất lúc: {report['generated_at']}"])
    ws1["A2"].font = font_sub
    ws1.append([])

    cols1 = [
        ("STT", "stt", "int"),
        ("Mã NV", "employee_code", "text"),
        ("Họ và tên", "name", "text"),
        ("Khối / Vị trí", "block_pos", "text"),
        ("Công chuẩn", "std_days", "num"),
        ("Công CT", "days_official", "num"),
        ("Công TV", "days_probation", "num"),
        ("Tổng công", "total_days", "num"),
        ("Lương CB", "base_salary", "money"),
        ("Đơn giá/ngày", "daily_rate_official", "money"),
        ("Lương CT", "pay_official", "money"),
        ("Lương TV", "pay_probation", "money"),
        ("Tổng lương công", "pay_days", "money"),
        ("Phụ cấp CĐ", "allowance", "money"),
        ("PC Xăng/Khác", "fuel_other", "money"),
        ("Lương lễ", "holiday_pay", "money"),
        ("HH Bán POS", "pos_commission", "money"),
        ("HH Pancake", "pancake_commission", "money"),
        ("HH KOC", "koc_commission", "money"),
        ("HH Spa", "spa_commission", "money"),
        ("Tiền Tip", "tips", "money"),
        ("Chuyên cần", "attendance_bonus", "money"),
        ("Sinh nhật", "birthday_bonus", "money"),
        ("Thưởng khác", "bonus_other", "money"),
        ("Giờ OT", "ot_hours_total", "num"),
        ("Tiền OT", "ot_pay", "money"),
        ("Tổng Thu Nhập (Gross)", "gross", "money"),
        ("Phạt chấm công", "penalties", "money"),
        ("Tạm ứng", "advances", "money"),
        ("Trừ khác", "deduction_other", "money"),
        ("BHXH", "insurance", "money"),
        ("Thuế TNCN", "pit", "money"),
        ("THỰC LÃNH (NET)", "net_pay", "money"),
        ("Phiếu chi", "cashbook_code", "text"),
        ("Cảnh báo / Ghi chú", "note_all", "text"),
    ]
    ws1.append([c[0] for c in cols1])
    hdr_row = 4
    for idx in range(1, len(cols1) + 1):
        c = ws1.cell(row=hdr_row, column=idx)
        c.font = font_hdr
        c.fill = fill_hdr
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border_all
    ws1.row_dimensions[hdr_row].height = 28

    for i, ln in enumerate(lines, start=1):
        cs = ln.get("commission_sources") or {}
        notes = []
        if ln.get("manual_note"):
            notes.append(ln["manual_note"])
        if ln.get("anomalies"):
            notes.append(" | ".join(ln["anomalies"]))
        row_map = {
            **ln,
            "stt": i,
            "block_pos": f"{ln.get('block') or ''} - {ln.get('position') or ''}".strip(" -"),
            "pos_commission": cs.get("pos_commission", 0),
            "pancake_commission": cs.get("pancake_commission", 0),
            "koc_commission": cs.get("koc_commission", 0),
            "ot_hours_total": float(ln.get("ot_hours_official") or 0) + float(ln.get("ot_hours_probation") or 0),
            "note_all": "; ".join(notes),
        }
        ws1.append([row_map.get(k, "") for _, k, _ in cols1])
        r_idx = hdr_row + i
        for col_idx, (_, k, kind) in enumerate(cols1, start=1):
            cell = ws1.cell(row=r_idx, column=col_idx)
            cell.border = border_all
            cell.font = font_net if k == "net_pay" else (font_deduct if k in ("penalties", "advances", "deduction_other", "insurance", "pit") and (cell.value or 0) > 0 else font_body)
            if k == "net_pay":
                cell.fill = fill_net
            elif i % 2 == 0:
                cell.fill = fill_zebra
            if kind == "money":
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif kind == "num":
                cell.number_format = "0.##"
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif kind == "int":
                cell.alignment = Alignment(horizontal="center", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")

    # Dòng tổng cộng
    tot_row = hdr_row + len(lines) + 1
    sum_keys = {
        "days_official", "days_probation", "total_days", "base_salary", "pay_official", "pay_probation",
        "pay_days", "allowance", "fuel_other", "holiday_pay", "pos_commission", "pancake_commission",
        "koc_commission", "spa_commission", "tips", "attendance_bonus", "birthday_bonus", "bonus_other",
        "ot_pay", "gross", "penalties", "advances", "deduction_other", "insurance", "pit", "net_pay"
    }
    tot_vals = []
    for _, k, kind in cols1:
        if k == "name":
            tot_vals.append("TỔNG CỘNG")
        elif k == "ot_hours_total":
            tot_vals.append(sum(float(l.get("ot_hours_official") or 0) + float(l.get("ot_hours_probation") or 0) for l in lines))
        elif k in sum_keys:
            tot_vals.append(totals.get(k, 0))
        else:
            tot_vals.append("")
    ws1.append(tot_vals)
    for col_idx, (_, k, kind) in enumerate(cols1, start=1):
        cell = ws1.cell(row=tot_row, column=col_idx)
        cell.font = font_bold
        cell.fill = fill_total
        cell.border = border_all
        if kind == "money":
            cell.number_format = "#,##0"
            cell.alignment = Alignment(horizontal="right", vertical="center")
        elif kind == "num":
            cell.number_format = "0.##"
            cell.alignment = Alignment(horizontal="center", vertical="center")

    ws1.freeze_panes = "D5"
    for col_idx, (title, k, _) in enumerate(cols1, start=1):
        w = 24 if k in ("name", "block_pos", "note_all") else (16 if "gross" in k or "net" in k else max(11, len(title) + 3))
        ws1.column_dimensions[get_column_letter(col_idx)].width = w

    # ── Sheet 2: Dien_Giai_Chi_Tiet ──
    ws2 = wb.create_sheet("Dien_Giai_Chi_Tiet")
    ws2.append([f"DIỄN GIẢI CHI TIẾT CÁCH TÍNH LƯƠNG THÁNG {month_vn}"])
    ws2["A1"].font = font_title
    ws2.append([])
    hdr2 = ["Mã NV", "Họ và tên", "Khối", "Nhóm", "Khoản mục", "Diễn giải công thức / Nguồn gốc", "Số tiền (VNĐ)"]
    ws2.append(hdr2)
    for idx in range(1, len(hdr2) + 1):
        c = ws2.cell(row=3, column=idx)
        c.font = font_hdr
        c.fill = fill_hdr
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border_all

    r2 = 4
    for ln in lines:
        for f_row in ln.get("formulas") or []:
            ws2.append([
                ln.get("employee_code") or "",
                ln.get("name") or "",
                ln.get("block") or "",
                f_row.get("group") or "",
                f_row.get("item") or "",
                f_row.get("formula") or "",
                float(f_row.get("amount") or 0),
            ])
            for c_idx in range(1, 8):
                cell = ws2.cell(row=r2, column=c_idx)
                cell.border = border_all
                cell.font = font_deduct if f_row.get("group") == "Giảm trừ" and c_idx == 7 else font_body
                if c_idx == 7:
                    cell.number_format = "#,##0"
                    cell.alignment = Alignment(horizontal="right", vertical="center")
            r2 += 1
        # Dòng Thực lãnh của NV
        ws2.append([
            ln.get("employee_code") or "",
            ln.get("name") or "",
            ln.get("block") or "",
            "TỔNG KẾT",
            "THỰC LÃNH NET",
            f"Gross {_fmt_money_vn(ln.get('gross') or 0)} - Tổng giảm trừ {_fmt_money_vn(ln.get('total_deductions') or 0)}",
            float(ln.get("net_pay") or 0),
        ])
        for c_idx in range(1, 8):
            cell = ws2.cell(row=r2, column=c_idx)
            cell.border = border_all
            cell.font = font_net
            cell.fill = fill_net
            if c_idx == 7:
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right", vertical="center")
        r2 += 1

    ws2.freeze_panes = "A4"
    for col_idx, w in enumerate([12, 24, 16, 12, 28, 52, 18], start=1):
        ws2.column_dimensions[get_column_letter(col_idx)].width = w

    # ── Sheet 3: Chi_Tiet_Cham_Cong ──
    ws3 = wb.create_sheet("Chi_Tiet_Cham_Cong")
    ws3.append([f"CHI TIẾT CHẤM CÔNG & VI PHẠM TỪNG NGÀY THÁNG {month_vn}"])
    ws3["A1"].font = font_title
    ws3.append([])
    hdr3 = ["Mã NV", "Họ và tên", "Ngày", "Thứ", "Mã công", "Giờ vào", "Giờ ra", "Số giờ", "Trễ (phút)", "Về sớm (phút)", "Vi phạm", "Tiền phạt (đ)", "Miễn phạt", "Ghi chú"]
    ws3.append(hdr3)
    for idx in range(1, len(hdr3) + 1):
        c = ws3.cell(row=3, column=idx)
        c.font = font_hdr
        c.fill = fill_hdr
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border_all

    r3 = 4
    for ln in lines:
        for d in ln.get("days") or []:
            worked_h = round(float(d.get("worked_min") or 0) / 60, 2) if d.get("worked_min") else 0
            ws3.append([
                ln.get("employee_code") or "",
                ln.get("name") or "",
                d.get("date_vn") or d.get("date") or "",
                d.get("dow") or "",
                d.get("code") or "",
                d.get("check_in") or "",
                d.get("check_out") or "",
                worked_h,
                int(d.get("late_min") or 0),
                int(d.get("early_min") or 0),
                d.get("violations_label") or "",
                float(d.get("penalty") or 0),
                "Có" if d.get("waived") else "Không",
                d.get("note") or "",
            ])
            for c_idx in range(1, len(hdr3) + 1):
                cell = ws3.cell(row=r3, column=c_idx)
                cell.border = border_all
                cell.font = font_deduct if float(d.get("penalty") or 0) > 0 and c_idx == 12 else font_body
                if c_idx == 12:
                    cell.number_format = "#,##0"
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                elif c_idx in (3, 4, 5, 6, 7, 8, 9, 10, 13):
                    cell.alignment = Alignment(horizontal="center", vertical="center")
            r3 += 1

    ws3.freeze_panes = "C4"
    for col_idx, w in enumerate([12, 24, 13, 7, 10, 10, 10, 10, 11, 13, 24, 15, 11, 28], start=1):
        ws3.column_dimensions[get_column_letter(col_idx)].width = w

    # ── Sheet 4: Thuong_Phat_Tam_Ung_OT ──
    ws4 = wb.create_sheet("Thuong_Phat_Tam_Ung_OT")
    ws4.append([f"BẢNG KÊ CHI TIẾT TẠM ỨNG, TĂNG CA & THƯỞNG/PHỤ CẤP/TRỪ KHÁC THÁNG {month_vn}"])
    ws4["A1"].font = font_title
    ws4.append([])
    hdr4 = ["Loại phát sinh", "Mã NV", "Họ và tên", "Ngày", "Khoản mục / Lý do", "Số lượng / Giờ", "Số tiền (VNĐ)", "Chứng từ / Người duyệt"]
    ws4.append(hdr4)
    for idx in range(1, len(hdr4) + 1):
        c = ws4.cell(row=3, column=idx)
        c.font = font_hdr
        c.fill = fill_hdr
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border_all

    r4 = 4
    type_label = {"fuel": "Phụ cấp Xăng/Khác", "bonus": "Thưởng khác", "deduction": "Giảm trừ khác"}
    for ln in lines:
        for adv in ln.get("advances_detail") or []:
            ws4.append(["Tạm ứng", ln.get("employee_code") or "", ln.get("name") or "", adv.get("date_vn") or "", adv.get("note") or "Tạm ứng lương", "", float(adv.get("amount") or 0), adv.get("cashbook_code") or adv.get("created_by") or ""])
            for c_idx in range(1, 9):
                cell = ws4.cell(row=r4, column=c_idx)
                cell.border = border_all
                cell.font = font_body
                if c_idx == 7:
                    cell.number_format = "#,##0"
            r4 += 1
        for ot in ln.get("overtime_detail") or []:
            ws4.append(["Tăng ca (OT)", ln.get("employee_code") or "", ln.get("name") or "", ot.get("date_vn") or "", ot.get("note") or "Tăng ca", float(ot.get("hours") or 0), "", ot.get("approved_by") or ""])
            for c_idx in range(1, 9):
                cell = ws4.cell(row=r4, column=c_idx)
                cell.border = border_all
                cell.font = font_body
                if c_idx == 6:
                    cell.number_format = "0.##"
            r4 += 1
        for it in ln.get("manual_items") or []:
            ws4.append([type_label.get(it.get("type"), "Khác"), ln.get("employee_code") or "", ln.get("name") or "", "", f"{it.get('label') or ''} {('(' + it['note'] + ')') if it.get('note') else ''}".strip(), "", float(it.get("amount") or 0), ""])
            for c_idx in range(1, 9):
                cell = ws4.cell(row=r4, column=c_idx)
                cell.border = border_all
                cell.font = font_body
                if c_idx == 7:
                    cell.number_format = "#,##0"
            r4 += 1

    ws4.freeze_panes = "A4"
    for col_idx, w in enumerate([20, 12, 24, 13, 36, 15, 18, 22], start=1):
        ws4.column_dimensions[get_column_letter(col_idx)].width = w

    # ── Sheet 5: Chuyen_Khoan ──
    ws5 = wb.create_sheet("Chuyen_Khoan")
    ws5.append([f"DANH SÁCH CHUYỂN KHOẢN LƯƠNG THÁNG {month_vn}"])
    ws5["A1"].font = font_title
    ws5.append([])
    hdr5 = ["STT", "Mã NV", "Tên thụ hưởng", "Số tài khoản", "Ngân hàng", "Chi nhánh", "Số tiền (VNĐ)", "Nội dung chuyển khoản"]
    ws5.append(hdr5)
    for idx in range(1, len(hdr5) + 1):
        c = ws5.cell(row=3, column=idx)
        c.font = font_hdr
        c.fill = fill_hdr
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border_all

    r5 = 4
    stt5 = 0
    total_bank = 0.0
    for ln in lines:
        net = float(ln.get("net_pay") or 0)
        if net <= 0:
            continue
        stt5 += 1
        total_bank += net
        ws5.append([
            stt5,
            ln.get("employee_code") or "",
            ln.get("name") or "",
            ln.get("bank_account") or "",
            ln.get("bank_name") or "",
            ln.get("bank_branch") or "",
            net,
            f"Luong T{month_vn} {ln.get('employee_code') or ''}".strip(),
        ])
        for c_idx in range(1, 9):
            cell = ws5.cell(row=r5, column=c_idx)
            cell.border = border_all
            cell.font = font_body
            if c_idx == 7:
                cell.number_format = "#,##0"
        r5 += 1

    ws5.append(["", "", "TỔNG CHI CHUYỂN KHOẢN", "", "", "", total_bank, ""])
    for c_idx in range(1, 9):
        cell = ws5.cell(row=r5, column=c_idx)
        cell.border = border_all
        cell.font = font_bold
        cell.fill = fill_total
        if c_idx == 7:
            cell.number_format = "#,##0"

    ws5.freeze_panes = "A4"
    for col_idx, w in enumerate([8, 12, 24, 20, 18, 18, 18, 30], start=1):
        ws5.column_dimensions[get_column_letter(col_idx)].width = w

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
