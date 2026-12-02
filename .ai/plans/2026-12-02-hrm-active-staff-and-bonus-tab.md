# Plan: Sửa lệch số lượng NV trên Bảng Lương & Tách tab Thưởng, Phạt & Phụ Cấp

**Ngày tạo:** 2026-12-02  
**Trạng thái:** HOÀN THÀNH (23/23 unit tests pass)

---

## 1. Phân tích lỗi sai số lượng nhân viên trên Bảng Lương (và Chấm Công)

Đối chiếu ảnh chụp màn hình Tháng 11/2026 (`14 NV`, trong đó 7 NV có 0 công và 2 NV 0 công vẫn nhảy Thưởng SN 200k) với code hiện tại:

| # | Lỗi ngầm phát hiện | Hậu quả thực tế | Vị trí (`file:line`) |
|---|---|---|---|
| 1 | `payroll_staff(cur, first)` viết `WHERE (COALESCE(is_active, 1) = 1 OR (leave_date IS NOT NULL AND leave_date >= ?))` | NV đã nhập `leave_date` trước tháng 11 nhưng `is_active` vẫn = 1 (nhập ở form Sửa hồ sơ / import Sheet thay vì bấm nút "Nghỉ việc") vẫn bị kéo vào Bảng Lương & Chấm Công → dư dòng 0 công | `services/payroll_service.py:270-276` |
| 2 | `payroll_staff` không nhận `last` (ngày cuối tháng) và không kiểm tra `hire_date` / `probation_start` | NV mới vào làm ở tháng sau (vd tháng 12) vẫn bị kéo vào Bảng Lương tháng 11 (0 công) | `services/payroll_service.py:270-276`, `routers/hrm.py:734` |
| 3 | `update_profile` khi cập nhật `leave_date` không đồng bộ `is_active` | Nhập `leave_date` đã qua trong modal Sửa NV nhưng `is_active` vẫn = 1 → tab Nhân Sự tính là "Nghỉ việc" (`contractual_status`), còn Bảng Lương vẫn tính là "Đang làm" | `routers/hrm.py:298-335` |
| 4 | `payroll_staff` lọc thêm `(base_salary > 0 OR is_spa_worker = 1 OR employee_code != '')` còn `list_employees` (tab Nhân Sự) thì không | NV đang làm việc chưa gán mã NV & lương CB = 0 hiện ở tab Nhân Sự nhưng mất trên Bảng Lương | `services/payroll_service.py:274` vs `routers/hrm.py:269` |
| 5 | `calc_payslip` cộng `birthday_bonus` (200k) chỉ cần `birthday_in_month=True`, không kiểm tra có ngày công nào không | NV 0 công trong tháng (vd NV10 Hoàng Phi Phụng, NV15 Mai Phúc Lộc trong ảnh) vẫn nhận 200.000đ Thực lãnh | `services/payroll_engine.py:298` |

### Quy tắc lọc nhân viên chuẩn hóa cho kỳ `[first, last]`
1. `COALESCE(is_payroll_staff, 1) = 1`
2. Trạng thái nghỉ việc so với kỳ lương:
   - Có `leave_date`: chỉ lấy khi `leave_date >= first` (nghỉ từ trong kỳ trở về sau).
   - Không có `leave_date`: chỉ lấy khi `COALESCE(is_active, 1) = 1`.
3. Ngày vào làm so với kỳ lương:
   - Nếu có `hire_date` hoặc `probation_start`: chỉ lấy khi `min/coalesce(hire_date, probation_start) <= last` (đã vào làm trong hoặc trước kỳ).
4. Đồng bộ `update_profile`: khi lưu `leave_date <= today` tự gán `is_active = 0`; khi xóa `leave_date` (nếu không truyền `is_active` riêng) cân nhắc giữ/bật đúng trạng thái.
5. Tự dọn dòng thừa: khi bấm **Tính Lương** (`calculate_period`), các dòng `payroll_lines` không thuộc danh sách hợp lệ và chưa có `cashbook_id` sẽ tự bị xóa (cơ chế `lines 400-402` đã có sẵn).

---

## 2. Bản đồ ánh xạ dữ liệu (Data Mapping) — Tách tab `Thưởng, Phạt & Phụ Cấp`

| Thành phần | Nguồn dữ liệu (Bảng / Cột / API) | File / Vị trí | Ghi chú |
|---|---|---|---|
| Phụ cấp phát sinh theo tháng (`PC Xăng/Khác`) | `payroll_lines.fuel_other` + `manual_items_json` (`type="fuel"`) | `services/hrm_schema.py:197,200` | Sẵn có, giữ nguyên để không mất dữ liệu cũ |
| Thưởng khác | `payroll_lines.bonus_other` + `manual_items_json` (`type="bonus"`) | `services/hrm_schema.py:196,200` | Sẵn có |
| Phạt / Giảm trừ khác | `payroll_lines.deduction_other` + `manual_items_json` (`type="deduction"`) | `services/hrm_schema.py:198,200` | Sẵn có |
| Ghi chú khoản mục | `payroll_lines.manual_note` | `services/hrm_schema.py:199` | Sẵn có |
| API cập nhật khoản mục | `PUT /api/hrm/payroll/{month}/lines/{staff_id}` | `routers/hrm.py:2187` | Cần bổ sung: tự tạo period/line nếu kỳ chưa bấm Tính Lương |
| API liệt kê theo kỳ cho tab mới | `GET /api/hrm/payroll/{month}` (hoặc endpoint chuyên dụng `GET /api/hrm/manual-items?month=`) | `routers/hrm.py:2154` | Tái sử dụng trực tiếp hoặc thêm endpoint gọn nhẹ |
| Modal nhập/sửa nhiều dòng | `#modal-hrm-edit-line` (`openHrmManualItemsModal`) | `templates/index.html:11955`, `static/js/modules/hrm.js:2548` | Tái sử dụng & mở rộng chọn nhân viên khi mở từ tab mới |
| Format tiền realtime | `formatCurrencyInputRealtime` / `_parseMoneyRaw` | `static/js/modules/hrm.js` | Sẵn có |
| Sub-tab mới | `#btn-hrm-tab-bonuses` + `#hrm-subtab-bonuses` | `templates/index.html:7540`, `static/js/modules/hrm.js:324` | Đặt giữa `Tạm Ứng` và `Điều Chỉnh Lương` |

---

## 3. Ma trận tác động sự kiện (Event Impact Matrix)

| Chiều tác động | Khi thêm / sửa / xóa khoản Thưởng, Phạt khác, Phụ cấp ở tab mới |
|---|---|
| **1. Trigger (UI/Payload)** | Chọn NV + Loại (`fuel`/`bonus`/`deduction`) + Tên khoản + Số tiền → `PUT /api/hrm/payroll/{month}/lines/{staff_id}` (chỉ cho phép khi kỳ đang `draft`). |
| **2. Entity State** | Cập nhật `manual_items_json`, tự cộng tổng lại `fuel_other`, `bonus_other`, `deduction_other`, `manual_note` trên `payroll_lines`, và gọi `calculate_period` cập nhật `gross`, `net`, `net_rounded`, `net_pay`. |
| **3. Ledger / Financial** | Không tạo phiếu thu/chi riêng (giống hiện tại); chỉ tác động vào `net_pay` khi bấm **Chốt Lương → Trả Lương** (`PC-LG`). |
| **4. Stock / Debt** | Không tác động kho/công nợ. |
| **5. Reversal & Siblings** | Xóa 1 dòng khoản mục → trừ lại vào tổng và tính lại `net_pay`. Đồng bộ 100% với: Bảng Lương, Phiếu Lương NV, `my-payslip`, Xuất Excel, Xuất Google Sheet Mobile (vì đọc cùng nguồn `payroll_lines`). |

---

## 4. Đáp án đã chốt

| # | Câu hỏi | Đáp án đã chốt |
|---|---|---|
| 1 | Thao tác trên 3 cột `PC Xăng/Khác`, `Thưởng khác`, `Trừ khác` ở tab `Bảng Lương` | Bỏ nút sửa trực tiếp trên Bảng Lương; bấm vào số sẽ nhảy nhanh sang tab `Thưởng, Phạt & Phụ Cấp` lọc sẵn NV đó |
| 2 | Phạm vi mục "Phụ cấp" trong tab mới | Chỉ quản lý Phụ cấp phát sinh theo tháng (`PC Xăng/Khác`); Phụ cấp cố định vẫn giữ ở `Nhân Sự` & `Điều Chỉnh Lương` |
| 3 | Thưởng sinh nhật (200.000đ) khi NV có 0 công trong tháng | Chỉ cộng Thưởng sinh nhật khi nhân viên có công làm việc trong tháng (`tổng công > 0`) |
