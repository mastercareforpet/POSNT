# Kế hoạch: Xuất Bản Chi Tiết Tính Lương Nhân Sự Cho Sếp Xem

**Ngày:** 2026-12-05  
**Trạng thái:** Đã chốt phương án qua `/brainstorming`

## 1. Yêu cầu đã chốt
- **Định dạng:** Cả 2:
  1. **Excel chi tiết nhiều Sheet** (`Bao_Cao_Luong_Chi_Tiet_{month}.xlsx`)
  2. **Bản in / Lưu PDF chuẩn A4** gộp toàn bộ nhân sự (Trang bìa tổng hợp + Chi tiết từng nhân viên)
- **Mức độ chi tiết:**
  - Diễn giải công thức & tách rõ nguồn (Lương CT/TV, đơn giá ngày, nguồn hoa hồng POS / Pancake / KOC / Spa).
  - Bảng chi tiết 30/31 ngày chấm công, giờ vào/ra, đi trễ & lý do phạt/miễn phạt từng NV.
  - Bảng kê chi tiết các khoản Tạm ứng, Tăng ca (OT), Thưởng/Phụ cấp/Trừ khác (`manual_items`).
  - Bao gồm thông tin cảnh báo bất thường (`anomalies`) & ghi chú.
- **Phạm vi:** Toàn bộ nhân viên có trong Bảng Lương tháng đang chọn (kể cả trạng thái `TẠM TÍNH / draft` để sếp duyệt trước khi Chốt Lương).

## 2. Kiến trúc & Files thay đổi
1. `services/payroll_export_service.py` (Mới):
   - `build_boss_payroll_report(cur, month)`: Gom dữ liệu kỳ lương từ `payroll_service.get_period(cur, month)`, thông tin shop từ `settings`, thông tin nhân sự + ngân hàng từ `staff`, chi tiết hoa hồng theo nguồn (`sales_commission_by_staff`, `pancake_commission_by_staff`, `koc_commission_by_staff`, `spa_commission_by_name`), chi tiết `staff_advances`, `staff_overtime`, `manual_items`, và bảng ngày công `days`.
   - `generate_boss_payroll_excel(report_data)`: Xuất `BytesIO` workbook `.xlsx` 5 sheets (`Tong_Hop_Luong`, `Dien_Giai_Chi_Tiet`, `Chi_Tiet_Cham_Cong`, `Thuong_Phat_Tam_Ung_OT`, `Chuyen_Khoan`).
2. `routers/hrm.py`:
   - `GET /api/hrm/payroll/{month}/boss-report` -> Trả JSON báo cáo chi tiết cho UI in/PDF.
   - `GET /api/hrm/payroll/{month}/export-boss` -> Trả `StreamingResponse` file `.xlsx` 5 sheets.
3. `templates/index.html`:
   - Thêm 2 nút trên thanh công cụ `#hrm-subtab-payroll` (cạnh nút `Xuất Excel` cũ):
     - `Excel Chi Tiết (Sếp)` -> `exportHrmBossPayrollExcel()`
     - `Bản In / PDF (Sếp)` -> `printHrmBossPayrollReport()`
4. `static/js/modules/hrm.js`:
   - `exportHrmBossPayrollExcel()`
   - `printHrmBossPayrollReport()` + `renderBossPayrollPrintHTML(report)` (render Trang bìa tổng hợp + Chi tiết từng NV theo từng trang A4).
5. `tests/test_hrm_boss_payroll_report.py` (Mới):
   - Kiểm thử đầy đủ JSON `boss-report` (tách nguồn hoa hồng, tạm ứng, tăng ca, manual_items, ngày công, bao gồm cả `draft`) và file `.xlsx` từ `export-boss` (đủ 5 sheet, số liệu khớp).
