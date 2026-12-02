# Plan: Sửa 3 Lỗi Logic Chấm Công & Tính Lương (Off/Miễn Phạt, Quên Quẹt Nửa Ca, Sửa Công 0.5 → 1.0)

**Ngày tạo:** 2026-12-02  
**Trạng thái:** HOÀN THÀNH (41/41 unit tests pass, `node --check hrm.js` OK)

---

## 1. Phân tích nguyên nhân gốc (3 vấn đề anh nêu + lỗi ngầm liên quan)

| # | Vấn đề | Nguyên nhân trong code hiện tại | Hậu quả thực tế | Vị trí (`file:line`) |
|---|---|---|---|---|
| 1 | **Nhân sự Off tự động bật Miễn phạt** | (a) `POST /api/hrm/leaves` và `POST /api/hrm/leaves/sync-sheets` hardcode `waive = 1` khi đồng bộ sang `staff_attendance`.<br>(b) `build_days()` fallback `waive_val = bool(l)` khi chưa có dòng `staff_attendance`.<br>(c) `DELETE /api/hrm/leaves/{id}` xóa `leave_type = NULL` nhưng không reset `waive = 0`. | Mọi ngày OFF / Off Sáng / Off Chiều đều bật công tắc `Miễn` xanh, lọt vào bảng lọc Vi phạm (`late_viol`), và **nghiêm trọng nhất**: ngày Off nửa ca tự động miễn luôn phạt đi trễ/quên quẹt ở nửa ca đi làm! | `routers/hrm.py:1149-1164`, `1189-1193`, `1269-1277`; `services/payroll_service.py:254`; `static/js/modules/hrm.js:1005, 1086-1094` |
| 2 | **Phi Phụng ngày 21 không chấm công ra nhưng không bị phạt** | **2 lớp chặn chồng nhau** cho ngày có đơn Off nửa ngày (`off_morning` / `off_afternoon`):<br>(a) `classify_day()` bỏ qua `missing_out` khi `leave in ("off_morning", "off_afternoon")` và bỏ qua `missing_in` khi `leave == "off_morning"`.<br>(b) Kể cả có ghi phạt, `waive = 1` từ lỗi #1 vẫn ép `res.penalty = 0`. | NV xin Off nửa ngày, nửa ca còn lại chỉ quẹt 1 lần (quên quẹt ra hoặc quên quẹt vào) → **0 vi phạm, 0đ phạt** thay vì `-50.000đ`. | `services/payroll_engine.py:218-225, 257`; `routers/hrm.py:1155, 1274` |
| 3 | **NV về sớm đang 0.5 công, sửa thành 1.0 công không được** | Bảng `staff_attendance` **không có cột `credit_override`**. Khi mở modal Sửa công ngày (`#modal-hrm-edit-day`), ô giờ quẹt thẻ đang điền sẵn giờ thật (vd `08:00, 15:00`). Anh đổi dropdown sang `X (1.0 công)` và bấm Lưu → `PUT /api/hrm/attendance` thấy `punches` không rỗng nên chỉ lưu lại đúng `punches` cũ + `leave_type = NULL`, **bỏ quên `code = "X"`**. Sau đó `classify_day()` tính lại theo số giờ (`< 7h`) → ép về `0.5 công` (`X/2`). | Không thể chỉnh công lên `1.0` nếu không xóa/sửa giả giờ quẹt thẻ thật. | `services/hrm_schema.py:118-130`; `routers/hrm.py:800-838`; `services/payroll_engine.py:238-242` |
| 4 *(Ẩn)* | **Off Sáng không đi làm chiều cũng không bị phạt Vắng** | `classify_day()` dòng 185-187 loại trừ `d.leave != "off_morning"` khi `punches` rỗng (bất đối xứng với `off_afternoon`). | Xin nghỉ sáng nhưng nghỉ luôn cả chiều không quẹt thẻ nào → `0đ` phạt vắng. | `services/payroll_engine.py:185-187` |
| 5 *(Ẩn)* | **Chọn `L (Nghỉ Lễ)` trong modal Sửa công báo lỗi 400** | HTML dropdown có `<option value="L">` nhưng `PUT /api/hrm/attendance` không xử lý nhánh `lt == "L"`. | Bấm Lưu khi chọn `L` bị báo "Loại công/nghỉ không hợp lệ: L". | `templates/index.html:12003`; `routers/hrm.py:804-826` |

---

## 2. Bản đồ ánh xạ dữ liệu (Data Mapping)

| Trường / Thành phần | Nguồn dữ liệu (Bảng / Cột / API) | File / Vị trí | Thay đổi dự kiến |
|---|---|---|---|
| Cờ miễn phạt ngày công | `staff_attendance.waive` (`0`/`1`) | `routers/hrm.py:1155, 1274`; `services/payroll_service.py:254` | Không tự set `1` khi tạo/sync đơn Off; `build_days` chỉ đọc `bool(a["waive"])` |
| Công ghi đè thủ công | `staff_attendance.credit_override` (`REAL NULL`) — **CỘT MỚI** | `services/hrm_schema.py`, `database.py` (migration idempotent) | Lưu `1.0` / `0.5` / `0.0` khi quản lý chỉnh tay trạng thái công mà giữ nguyên giờ quẹt thật |
| Engine phân loại ngày | `DayInput.credit_override`, `classify_day()` | `services/payroll_engine.py:114-258` | (1) `leave == "off"` luôn `waived = False, penalty = 0`; (2) `off_morning`/`off_afternoon` vẫn check đủ `missing_in`/`missing_out` khi thiếu quẹt; (3) áp `credit_override` nếu có |
| API sửa công ngày | `PUT /api/hrm/attendance` (`AttendanceIn`) | `routers/hrm.py:788-838` | Lưu `credit_override` theo dropdown (`X`/`TV` → `1.0`, `X/2`/`TV/2` → `0.5`, `V` → `0.0`, `OFF`/`off_*` → `NULL`) |
| UI bảng chấm công & modal | `renderHrmAttendanceDetail()`, `openHrmEditDayModal()` | `static/js/modules/hrm.js:1000-1118, 2420-2520` | Ẩn toggle Miễn/Phạt trên ngày `OFF`/`L`/`CN` (chỉ hiện khi có vi phạm hoặc đã miễn); giữ badge hiển thị rõ công đã chỉnh tay |

---

## 3. Ma trận tác động sự kiện (Event Impact Matrix)

| Chiều tác động | Khi tạo/sync đơn Off | Khi sửa công ngày (vd `0.5` → `1.0`) |
|---|---|---|
| **1. Trigger (UI/Payload)** | `POST /api/hrm/leaves`, `POST /api/hrm/leaves/sync-sheets` | `PUT /api/hrm/attendance` + auto `POST /api/hrm/payroll/{month}/calculate` |
| **2. Entity State** | `staff_leaves` + `staff_attendance.leave_type` (`waive = 0`) | `staff_attendance.credit_override = 1.0`, giữ nguyên `punches` thật, `source = 'manual'` |
| **3. Ledger / Financial** | Không tạo phiếu thu/chi; tính đúng phạt nửa ca (`-50k`) nếu quên quẹt vào/ra; ảnh hưởng `penalties`, `attendance_bonus`, `net_pay` khi tính lương | Tăng `days_official` / `days_probation` (+0.5 công) → tăng `pay_days`, `gross`, `net_pay` (kỳ `draft`) |
| **4. Stock / Debt** | Không tác động | Không tác động |
| **5. Reversal & Siblings** | Xóa đơn Off → xóa `leave_type = NULL` (không để kẹt `waive = 1`). Đồng bộ giữa Chấm Công, Bảng Lương, Phiếu Lương (`my-payslip`), Xuất Excel | Đổi lại `X/2` hoặc xóa override → tính lại theo giờ quẹt. Import Excel chấm công giữ nguyên dòng `source = 'manual'` đã chỉnh tay |

---

## 4. Đáp án đã chốt

| # | Câu hỏi | Đáp án đã chốt |
|---|---|---|
| 1 | Dữ liệu đơn Off cũ đang lỡ lưu `waive = 1` trong DB (vd tháng 11 trên Cloudflare) | Có — tự tắt miễn phạt (`waive = 0`) cho các ngày Off cũ do hệ thống/Google Sheet tự bật trước đây, để tính lại tháng 11 chuẩn ngay |
| 2 | Quy tắc phạt Quên quẹt / Vắng cho ngày Off nửa ngày (`Off Sáng` / `Off Chiều`) | Nửa ca đi làm phải quẹt đủ 2 lần (Vào + Ra): thiếu vào hoặc thiếu ra đều phạt Quên quẹt (`-50k`); không quẹt lần nào cả ngày phạt Vắng (`-500k`) |
| 3 | Khi sửa tay ngày về sớm từ `0.5 công` lên `1.0 công` (giữ nguyên giờ quẹt thật) | Chỉ ghi nhận đủ `1.0 công` (giữ giờ quẹt thật); vi phạm `Về sớm` vẫn tách riêng — muốn giữ Thưởng Chuyên Cần (`500k`) thì tích thêm ô Miễn phạt trong cùng modal |
