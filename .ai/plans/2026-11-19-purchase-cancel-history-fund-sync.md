# Plan: Soft-cancel phiếu nhập + Trang Lịch Sử Nhập Hàng + Đồng bộ Nguồn tiền/Tài khoản

**Ngày:** 2026-11-19 · **Trạng thái:** CHỜ IMPLEMENTATION (đã được anh duyệt 3 câu hỏi: 1b, 2, 3a)

## Bối cảnh (bằng chứng đã trace)

| # | Lỗi | file:line |
|---|---|---|
| 1 | Hủy phiếu nhập = `DELETE FROM purchases` (xóa cứng), không soft-cancel → không có dữ liệu để xem lịch sử | `routers/purchases.py:987-1061` |
| 2 | 2 dropdown độc lập khi trả nợ: "Nguồn tiền" (`fund_source`) và "Chi từ tài khoản" (`account_id`) không đồng bộ → backend tin `fund_source` (có thể sai so với account đã chọn thật) | `templates/index.html:8676-8687` + `routers/purchases.py:1186-1190` |
| 3 | Chưa có trang Lịch sử Nhập Hàng | hệ quả của #1 |

## Quyết định đã chốt

- **1b**: Trang Lịch Sử Nhập Hàng riêng biệt (thêm sub-tab thứ 4 cạnh "Đơn Hàng & Nhập Kho / So Sánh Giá NCC / Biến Động Giá"), có audit trail (ai hủy, lúc nào, lý do).
- **2**: Đổi `DELETE /api/purchases/{code}` thành soft-cancel (`UPDATE status='cancelled'`), giữ lại record + cashbook (đổi note "Đã hủy — hoàn ứng" thay vì xóa).
- **3a**: Khi trả nợ, tự động set "Nguồn tiền" theo đúng `owner_type` của tài khoản đã chọn ở "Chi từ tài khoản"; ẩn dropdown "Nguồn tiền" thủ công (chỉ hiển thị dạng badge read-only phản chiếu theo account).

## Phase 1 — DB migration (database.py)

Thêm vào migration list hiện có (theo pattern dòng ~2566 `ALTER TABLE purchases ADD COLUMN ...`):
```python
"ALTER TABLE purchases ADD COLUMN cancelled_at DATETIME",
"ALTER TABLE purchases ADD COLUMN cancelled_by TEXT",
"ALTER TABLE purchases ADD COLUMN cancel_reason TEXT",
```
Verify: `.venv/Scripts/python.exe -m pytest -q tests/test_checkpoint_integrity.py` (không liên quan trực tiếp, chỉ đảm bảo không vỡ); thực sự verify bằng `python -c "import database; database.init_db()"` rồi `PRAGMA table_info(purchases)` xác nhận có 3 cột mới.

## Phase 2 — Backend: soft-cancel (routers/purchases.py)

Sửa `DELETE /api/purchases/{code}` (dòng 987):
- Đổi route thành nhận thêm optional `reason` (query param hoặc body nhỏ `PurchaseCancelRequest`).
- Logic hoàn kho / hoàn nợ NCC: **giữ nguyên hệt như hiện tại** (dòng 1008-1042).
- Thay dòng 1044-1049:
  - KHÔNG xóa cashbook — thay vào đó `UPDATE cashbook SET note = note || ' (Đã hủy phiếu nhập — hoàn ứng)' WHERE ref_type='purchase' AND ref_id=?`.
  - KHÔNG xóa `purchase_items`/`purchases` — thay bằng:
    ```sql
    UPDATE purchases SET status='cancelled', cancelled_at=?, cancelled_by=?, cancel_reason=? WHERE id=?
    ```
- Giữ nguyên toàn bộ guard quyền (draft → ai cũng xóa được; non-draft → chỉ owner/admin) — áp dụng y hệt cho soft-cancel.
- Response message giữ nguyên format.

## Phase 3 — Backend: API Lịch sử (routers/purchases.py)

Thêm endpoint mới `GET /api/purchases/history` (hoặc filter param `status=cancelled` trên endpoint `/api/purchases` sẵn có — **đơn giản hơn, tái dùng**):
- Kiểm tra `GET /api/purchases` (dòng 90) đã trả về đủ field `cancelled_at`, `cancelled_by`, `cancel_reason` chưa — nếu SELECT liệt kê cột tường minh, bổ sung 3 cột mới vào SELECT.
- Không cần endpoint riêng nếu FE lọc theo `status==='cancelled'` từ cùng 1 API — tái dùng đúng nguyên tắc chống trùng lặp của brainstorming skill.

## Phase 4 — Frontend: Sub-tab "Lịch Sử" (templates/index.html + static/js/modules/purchases.js)

- `templates/index.html`: thêm button thứ 4 trong khối segmented sub-tabs (dòng ~5052-5062): `btn-subtab-po-cancelled` — "Lịch Sử Đã Hủy".
- Thêm `<div id="purchase-cancelled-view" class="hidden">` chứa bảng: Mã phiếu | NCC | Ngày hủy | Người hủy | Lý do | Tổng tiền | Nút "Xem chi tiết".
- `purchases.js`:
  - `togglePurchaseSubView()`: thêm nhánh `'cancelled'` (ẩn/hiện view, active class, gọi `loadCancelledPurchasesHistory()`).
  - `loadCancelledPurchasesHistory()`: fetch `/api/purchases?status=cancelled` (hoặc field filter FE như đã có `currentPurchaseFilterStatus`), render bảng.
  - `deletePurchaseOrder(code)`: thêm prompt lý do hủy (`prompt()` hoặc modal nhỏ tái dùng `customConfirm`) → gửi `reason` trong body DELETE.

## Phase 5 — Frontend: Đồng bộ Nguồn tiền ↔ Tài khoản (templates/index.html + purchases.js)

- `templates/index.html` dòng 8672-8687: Đổi dropdown "Nguồn tiền" (`pay-po-fund`) thành `<input type="hidden" id="pay-po-fund">` + badge read-only hiển thị text (giống pattern `purchase-fund-source` + `purchase-fund-source-native` đã có ở form tạo phiếu, dòng 8373-8377).
- `purchases.js`:
  - `openPayPurchaseModal()`: khi `PayAcc.load()` xong và render xong list account, set badge/hidden input theo `owner_type` của account đang `.value` mặc định.
  - Thêm listener `accSel.addEventListener('change', () => { đồng bộ badge/hidden theo owner_type của account vừa chọn })`.
  - `submitPayPurchaseDebt()`: đọc `fund_source` từ hidden input (đã đồng bộ) thay vì từ `<select>` cũ.

## Test cần chạy sau khi code

- `py_compile routers/purchases.py database.py`
- `node --check static/js/modules/purchases.js`
- Test cũ liên quan nếu có: `grep -rl "purchases" tests/*.py` rồi chạy riêng các file đó
- Test case mới cần viết (nếu chưa có): hủy phiếu `received` → verify tồn kho hoàn lại + `status='cancelled'` (record vẫn tồn tại) + xuất hiện trong `GET /api/purchases?status=cancelled`
- Manual: mở server local (đã chạy sẵn port 8998), test luồng hủy phiếu thật → xem tab Lịch Sử có hiện không; test trả nợ chọn account Cty → verify `initial_debt_company` bị trừ đúng (không phải `initial_debt_personal`).

## RUN-SIZING — tách theo card (nếu giao subagent)

1. Card 1: Phase 1+2 (DB migration + soft-cancel backend) — core, phải xong trước
2. Card 2: Phase 3+4 (API filter + UI tab Lịch Sử) — phụ thuộc card 1
3. Card 3: Phase 5 (đồng bộ fund/account) — độc lập, có thể chạy song song với card 2
