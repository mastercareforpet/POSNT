"""NV miễn chấm công, khối TTS 1 ca (ngưỡng công theo độ dài ca), nghỉ có bù."""
from datetime import date

from services.payroll_engine import Block, Rules, DayInput, classify_day, parse_punches

VP = Block("Văn Phòng", start=480, end=1050, lunch=90, std_hours=8.0, off_sunday=True, monthly_off_days=0, split=720)
TTS_SANG = Block("TTS Ca Sáng", start=480, end=720, lunch=0, std_hours=4.0, off_sunday=True, monthly_off_days=0, split=600)
TTS_CHIEU = Block("TTS Ca Chiều", start=810, end=1050, lunch=0, std_hours=4.0, off_sunday=True, monthly_off_days=0, split=930)
R = Rules()
TUE, SUN = date(2026, 11, 3), date(2026, 11, 1)


def day(b, d, punches=(), **kw):
    return classify_day(DayInput(work_date=d, punches=parse_punches(punches), **kw), b, R)


def test_exempt_no_punch_full_credit_no_penalty():
    r = day(VP, TUE, exempt=True)
    assert (r.code, r.credit, r.penalty, r.violations) == ("X", 1.0, 0, [])


def test_exempt_respects_leave_sunday_probation():
    assert day(VP, TUE, exempt=True, leave="off").credit == 0.0
    assert day(VP, TUE, exempt=True, leave="off_morning").credit == 0.5
    assert day(VP, SUN, exempt=True).code == "CN"
    assert day(VP, TUE, exempt=True, probation=True).code == "TV"


def test_tts_one_shift_full_credit_no_late():
    m = day(TTS_SANG, TUE, ["08:00", "12:00"])
    a = day(TTS_CHIEU, TUE, ["13:30", "17:30"])
    assert (m.credit, m.penalty) == (1.0, 0)
    assert (a.credit, a.penalty, a.late_min) == (1.0, 0, 0)
    assert day(TTS_SANG, TUE, ["08:00", "10:00"]).credit == 0.5


def test_office_block_thresholds_unchanged():
    assert day(VP, TUE, ["08:00", "12:00"]).credit == 0.5   # TTS 2 ca làm 1 buổi vẫn 0.5
    assert day(VP, TUE, ["08:00", "17:30"]).credit == 1.0


def test_make_up_day():
    assert (day(VP, TUE, leave="off").credit, day(VP, TUE, leave="off").penalty) == (0.0, 0)
    assert day(VP, SUN, ["08:00", "17:30"]).credit == 1.0   # làm bù CN có quẹt = 1 công


def test_tts_grace_30m_and_full_day_2_credits_no_ot():
    # Đi trễ 15p trên ca 4h (225p >= 210p) vẫn đủ 1.0 công (vẫn phạt trễ)
    late_ok = day(TTS_SANG, TUE, ["08:15", "12:00"])
    assert late_ok.credit == 1.0
    assert late_ok.code == "X"
    assert late_ok.late_min == 15
    assert late_ok.penalty > 0

    # Làm full ngày (08:00 -> 17:30) trên khối TTS = 2.0 công (2X), không gợi ý OT
    full_day = day(TTS_SANG, TUE, ["08:00", "17:30"])
    assert full_day.credit == 2.0
    assert full_day.code == "2X"
    assert full_day.ot_suggest_hours == 0.0

    # Hôm sau nghỉ có đơn OFF -> 0 công, 0 phạt; tổng 2 ngày = 2.0 công
    off_next = day(TTS_SANG, date(2026, 11, 4), leave="off")
    assert (off_next.code, off_next.credit, off_next.penalty) == ("OFF", 0.0, 0)
    assert full_day.credit + off_next.credit == 2.0


def test_tts_not_treated_as_probation():
    from services.payroll_service import is_probation
    tts_staff = {"position": "Thực tập sinh", "hire_date": "2026-11-01", "probation_start": None, "official_date": None}
    assert is_probation(tts_staff, TUE, TTS_SANG) is False
    assert is_probation(tts_staff, TUE, VP) is False


def test_tts_credit_override_2x():
    r = day(TTS_SANG, TUE, ["08:00", "12:00"], credit_override=2.0)
    assert (r.code, r.credit) == ("2X", 2.0)


def test_tts_no_attendance_bonus_even_when_full_days():
    from services.payroll_engine import calc_payslip
    days = [day(TTS_SANG, date(2026, 11, 2), ["08:00", "17:30"]) for _ in range(15)]
    p = calc_payslip(
        base_salary=3_000_000,
        allowance=0,
        std_days_month=26,
        std_hours=4.0,
        days=days,
        is_tts=True,
        rules=R,
    )
    assert p["days_official"] == 30.0
    assert p["attendance_bonus"] == 0
