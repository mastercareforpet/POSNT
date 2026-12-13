# PROJECT STATE — POS Petcare & Retail (Cloud D1 + Vercel + Local dual-server)

**Checkpoint:** 2026-12-05 — Sua loi HTTP 500 Cloudflare Worker khi doc cot & dong bo Google Sheet KOC 42 tab (`_load_xlsx_sheets_fast` chi doc XML dung tab can dung, giam 250.72 MB -> 5.31 MB RAM)
**Checkpoint truoc:** 2026-12-05 — Sua tinh cong Thuc tap sinh (1 ca = 1 cong du di 30p, full ngay >= 7h = 2 cong 2X, bo ap 85% TV, ho tro chinh tay 2X) & Bao cao chi tiet tinh luong cho Sep (Excel 5 sheet + In/PDF A4)
**Lich su checkpoint:** .ai/checkpoints/PROJECT_STATE.json, .ai/checkpoints/CHECKPOINT_2026_10_25.md
**Server:** Local http://127.0.0.1:8998 (MCare, data/pos.db) + :8997 (PetNT, data/pos_instance2.db)
**Cloud:** https://mcare.mastercareforpet.com & https://petnt.mastercareforpet.com (Cloudflare Workers + Durable Object SQLite) | Vercel cu: mcarepet.vercel.app, petnt.vercel.app
**Remote:** https://github.com/mastercareforpet/pos-pet-oem.git (nhanh hien tai: merge-main-into-cloudflare)
**Version:** v3.6.121+ (version_helper.py + git)

---

## 1. Phiên Hiện Tại (2026-12-13) — Hoan tat deploy Cloudflare dang do (fix KOC OOM)
- **Da deploy ca hai Worker** mang ban fix `_load_xlsx_sheets_fast()` (sua HTTP 500 OOM khi doc Google Sheet KOC 42 tab):
  - `pos-mcare`: `.venv/Scripts/python.exe cloudflare/build.py --deps` + `npx wrangler deploy` -> Version `f1d0951e-8873-4483-bc2a-a40524fdd1f9`.
  - `pos-petnt`: `npx wrangler deploy --name pos-petnt --var POS_STORE:petnt` -> Version `775ed2da-bc19-4c4e-9bec-339f903f9827`.
- **Xac minh song that:** `GET /api/ping` tren ca `mcare.mastercareforpet.com` va `petnt.mastercareforpet.com` tra `{"app":"pos-offline-petcare",...}` HTTP 200. Test fix KOC (`tests/test_activity_log_koc_columns_excel_po_perf.py` + `tests/test_koc_management_and_commission.py`) 5/5 pass truoc khi build.
- **Luu y version hien thi:** `/api/ping` tra `version: v3.6.5` (doc tu `version.json` tinh, khong co git o Cloudflare Worker runtime) trong khi STATE.md cu ghi `v3.6.121+` (dem dong git local qua `version_helper.py`). Day la hanh vi da biet, khong phai loi deploy — hai co che khac nhau giua local va Cloudflare.
- **Chua lam (deploy xong khong co nghia het viec):** dong bo don thuc te Thang 10/2026 Ban Hang San TMDT -> Pancake, doi soat bang luong thang 10 (van con trong "Viec Ke Tiep" cu).

---

## Phien 2026-12-05 — Sửa lỗi HTTP 500 Worker threw exception khi đọc cột & đồng bộ Google Sheet KOC 42 tab
- **Van de (anh bao tren Cloudflare `mcare.mastercareforpet.com`):** Khi dan link Google Sheet 42 tab (`THANH 112026`), `1. Tai DS Tab` chay duoc (`read_only=True`, 5.86 MB RAM) nhung chon tab o muc 2 (`POST /api/marketplace/koc/inspect-columns`) bi `HTTP 500 (Worker threw exception)`. Nguyen nhan: `inspect_sheet_tab_columns` va `sync_source_from_xlsx_bytes` dung `openpyxl.load_workbook(..., data_only=True)` nap toan bo 42 tab (24.73 MB XML) -> ton **250.72 MB RAM & 29.80s**, vuot tran 128 MB RAM cua Cloudflare Worker.
- **Fix (`services/koc_service.py`):** Them `_load_xlsx_sheets_fast()` (`zipfile` + streaming `ET.iterparse`) chi doc dung XML cua 1-2 tab can dung, ho tro day du `sharedStrings`, `inlineStr`, ngay thang (`styles.xml`) va link an `cell.hyperlink.target` (`_rels/*.rels`). Giam dinh RAM xuong **~5.3 MB** (`~2.0s`), khop 1-1 `openpyxl` (153 KOC / 498 video o `THANH 112026`, 423 video o tab `2`); gioi han `_SHEET_BYTES_CACHE` con 1 entry tranh phinh RAM isolate; dong bo `cloudflare/build.py`.

## 2. Bằng Chứng Kiểm Thử
- `tests/test_activity_log_koc_columns_excel_po_perf.py` + `tests/test_koc_management_and_commission.py`: 5/5 pass (co test hyperlink an + workbook 45 tab chan `openpyxl.load_workbook`); doi chieu 1-1 tren file that 42 tab (`THANH 112026`, `THANH 72026`, `2`).
- Da deploy Cloudflare (`cd cloudflare && npx wrangler deploy` cho `pos-mcare` va `pos-petnt`, xem Phien 2026-12-13 o tren) — ban sua da len may chu Cloud.

---

## Phien 2026-12-04 — Khoi phuc cong no don cho nhan/da coc NCC & trang thai don Chi tiet NCC

- **Van de (anh bao kem anh Chanh Nemo):** Sau ban sua `7e2aa9e`, tat ca NCC bi hien thi thieu cong no (vd Anh Chanh Nemo co tong phieu no 30.393.000d nhung Chi tiet chi hien 18.470.730d) do `PO_DEBT_WHERE`/`OEM_DEBT_WHERE` chi tinh `received`/`RECEIVED`/`COMPLETED`, loai ca phieu chinh thuc `pending` (Cho nhan) va `DEPOSITED` (Da coc); bang Lich su trong `Chi tiet NCC` thieu cot Trang thai va `Xem don no` nhan quy PO theo VAT thay vi `fund_source`.

---

## Phien 2026-12-03 — Chuan hoa FIFO cong no NCC & dong bo huy don / Danh ba NCC

- **Van de (anh bao tren Cloudflare — NCC `kk`):** Khi bam thanh toan no NCC, FIFO bi tru nham vao 2 don da huy. Nguyen nhan: (1) ban va `85d1265` (27/11) chua duoc deploy len Cloudflare; (2) tren code hien tai, `delete_purchase` (`routers/purchases.py`) khong reset `debt_amount = 0` khi huy phieu nhap va lai tru nham vao `initial_debt_*`; loc `status` phan biet hoa/thuong va khong loai `draft`/`pending`/`DEPOSITED`; `POST /api/contacts/{id}/pay-debt` (`routers/partners.py`) di luong cu loc theo VAT + bo qua OEM + tru 2 lan `initial_debt_*`; FIFO xep `pos + oems` thay vi theo ngay tao.
- **Fix (chuan hoa dung chung `services/supplier_debt_service.py`):**
  - Chi tinh no thuc te & cho phep FIFO tru vao don **da nhan hang** (`purchases`: `received`, `oem_orders`: `RECEIVED`/`COMPLETED`), loai bo hoan toan `cancelled`/`CANCELLED`, `draft`/`DRAFT`, `pending`/`DEPOSITED`.
  - Gop chung PO + OEM sap theo `COALESCE(created_at, '') ASC, id ASC` khi tra no gop FIFO.
  - Dong bo `POST /api/contacts/{id}/pay-debt` (Danh ba NCC), `POST /api/cashflow-debts/pay-supplier`, `GET /api/contacts?type=supplier`, `GET /api/contacts/export-excel`, `GET /api/contacts/{id}`, `GET /api/cashflow-debts/suppliers`, `GET /api/cashflow-debts/summary` dung chung `fund_source` & `PO_DEBT_WHERE`/`OEM_DEBT_WHERE`; cap nhat `static/js/modules/contacts.js` (`openPayDebtModal`) hien tach quy Cty/Ca nhan va tu chon quy/tai khoan phu hop.
  - `delete_purchase` set `debt_amount = 0, paid_amount = 0` khi huy (tuong tu `delete_oem_order` set `remaining_payment = 0, deposit_amount = 0, payment_status = 'UNPAID'`); `pay_purchase_debt` khong tru vao `initial_debt_*`; `pay_single_order_debt` chan don huy/nhap/chua nhan; `list_purchases` loc bo `cashbook` da huy khi lay `cashbook_code`; `delete_cashbook_voucher` giam `paid_amount`/`deposit_amount` ke ca khi don da `cancelled`; `database.py:init_db()` don `debt_amount=0`/`paid_amount=0`/`remaining_payment=0`/`deposit_amount=0` va huy mem phieu chi cu gan don huy truoc 27/11; UI `purchases.js` & `productions.js` hien `Da huy don` o cot thanh toan va an nut `Huy phieu` tren dong da huy.
- **Kiem thu:** `tests/test_supplier_fifo_excludes_cancelled_and_unreceived.py` + 7 bo test cong no/cashbook/OEM/huy don/security: 14/14 pass; `node --check` `contacts.js`, `purchases.js`, `productions.js` OK.
- **Deploy:** Da deploy ca `pos-mcare` va `pos-petnt` len Cloudflare.

---

## Phien 2026-12-02 — Sua lech so luong NV Bang Luong & Tach tab Thuong, Phat & Phu Cap

- **Loi #1 (anh bao):** So luong nhan vien tren Bang Luong chua dung voi so luong NV dang lam viec (du 7 dong 0 cong, 2 dong 0 cong van cong Thuong SN 200k).
- **Nguyen nhan:** `payroll_staff()` (`services/payroll_service.py`) dung `is_active = 1 OR leave_date >= first` (bo qua `leave_date < first` khi `is_active = 1`), khong loc `hire_date <= last`, loc cung `base_salary > 0`, `update_profile` khong dong bo `is_active = 0` khi nhap `leave_date` da qua, va `calc_payslip` cong `birthday_bonus` ke ca 0 cong.
- **Fix #1:** Chuan hoa `payroll_staff(cur, first, last)` cho ca Bang Luong va Cham Cong; dong bo `is_active = 0` khi `leave_date <= today` trong `update_profile`; `birthday_bonus` yeu cau `worked_credit > 0`.
- **Tinh nang #2 (anh yeu cau):** Tach `PC Xang/Khac`, `Thuong khac`, `Tru/Phat khac` ra sub-tab rieng `Thuong, Phat & PC` (`GET /api/hrm/bonuses/{month}`, `#hrm-subtab-bonuses`, KPI 3 the, loc loai/NV, nhom theo NV / phang, modal chon NV + auto-init ky/dong khi them truoc luc Tinh Luong). Tren Bang Luong bo nut sua truc tiep, bam vao so nhay sang tab moi loc san NV do.
- **Loi #3 (anh bao & xac nhan tren Cloudflare):** Don Xin Off nua ngay (`POST /api/hrm/leaves`, `sync-sheets`) ghi `source='manual', punches='[]'` khien import Excel cham cong bi `skipped_manual` bo qua gio quet the (mat 0.5 cong ngay 04/11 & 21/11 cua Hoang Phi Phung); modal sua cong ngay reset dropdown/waive va khong tu tinh lai bang luong; NV 0 cham cong van cong luong ngay le.
- **Fix #3:** `import_attendance` chi bo qua `source='manual'` khi da co punches that hoac `leave_type='off'`, giu nguyen `leave_type`/`waive`/`note` khi nap punches; `leaves` tao dong `source='device'`; `classify_day` kiem tra `no_attendance_data` truoc `is_holiday` (0 cong -> 0 luong le); `openHrmEditDayModal` nap dung `employees`/`leave_type`/`punches`/`waive` (them option `off_morning`/`off_afternoon`) va `submitHrmEditDay` tu goi `POST /payroll/{month}/calculate`.
- **Bao mat (2026-12-02):** Va 4 nhom lo hong CAO/TRUNG BINH: (1) An `web_push_vapid_keys` & `gemini_api_key` khoi `GET /api/settings` voi moi role, va an webhook/sheet/secret keys voi NV thuong; (2) Gan `require_role`/`require_permission`/`require_any_permission` cho AI config, cashbook/reports, BOM, products bulk/convert/units, purchases; (3) Gioi han CORS theo domain that, tat `/docs`/`/openapi.json` tren Cloudflare; (4) Khoa `/project-map`/`/roadmap` (owner-only, 404 tren CF) va chan spoof `X-Forwarded-For` o `/server-status`. Test `tests/test_security_hardening.py` + HRM + hygiene: 21/21 pass.
- **Loi #4 (anh bao — logic tinh luong/cham cong):** (1) Don Xin Off (`POST /leaves`, `sync-sheets`, `build_days`) tu dong gan `waive=1` khien ngay Off bat Mien Phat & mien luon phat nua ca con lai; (2) NV Off nua ngay nhung quen cham cong ra/vao (vd Phi Phung ngay 21) khong bi phat -50k do `classify_day` bo qua `missing_out`/`missing_in` va `waive=1` de ve 0; (3) NV ve som dang 0.5 cong sua thanh `X` (1.0 cong) trong modal nhung giu gio quet that bi tinh lai ve 0.5 cong do thieu cot `credit_override`.
- **Fix #4:** Them cot `staff_attendance.credit_override REAL` + migration 1 lan `hrm_reset_leave_auto_waive_v1` tat `waive=0` cho ngay Off cu (`services/hrm_schema.py`); `POST /leaves` & `sync-sheets` khong tu bat `waive=1`, `build_days` bo fallback `bool(l)`; `classify_day` tinh du `missing_in`/`missing_out` (-50k) va `absent` (-500k) cho Off nua ngay, ap `credit_override` nhung van giu gio quet that & vi pham `early` tach rieng; `PUT /api/hrm/attendance` luu `credit_override` theo dropdown (`X`/`TV`->1.0, `X/2`/`TV/2`->0.5, `V`->0.0); `hrm.js` an cong tac Mien/Phat tren ngay `OFF`/`L`/`CN` va nap dung `credit_override` khi mo modal.
- **Kiem thu:** `tests/test_hrm_active_staff_and_bonuses_tab.py` + `test_payroll_engine.py` + `test_payroll_manual_items_and_koc_scan.py` + `test_hrm_leaves_and_six_col_punches.py`: 41/41 pass; `node --check static/js/modules/hrm.js` OK.

---

## Phien 2026-11-27 — Bo VAT 8% mac dinh o don OEM

- **Loi (anh bao):** tao don OEM, chon Quy Ca Nhan, them SP van bi tu cong VAT 8%.
- **Nguyen nhan:** `list_factory_products` khong tra `vat_rate` -> `productions.js` roi vao fallback `: 8`; server `routers/oem.py` fallback `or 8.0`; o VAT don mac dinh 8 trong HTML.
- **Fix:** `productions.js` them `getOEMDefaultItemVat` (Ca Nhan=0, Cty=theo o VAT don) + `onOEMFundChange` (chon Ca Nhan -> VAT don & moi dong ve 0, doi lai Cty khong tu dien); `index.html` select quy goi `onOEMFundChange()`, o VAT don mac dinh 0; `oem.py` 4 cho `or 8.0` -> `or 0.0`.
- **Chua lam:** don cu da luu 8% (can so lieu that tu may chu); `DEFAULT 8.0` cot `oem_order_items.vat_rate` giu nguyen.
- **Cung working tree (phien truoc, chua commit):** cashbook_allocations + pay-supplier breakdown + cf_admin `/fix-td-diamond-debt`.

---

## Phien 2026-11-20 & 2026-11-19 — Soft-cancel PO/OEM, Dong bo Nguon tien & Merge Cloudflare

- **2026-11-20:** Chuyen `DELETE /api/purchases/{code}` & `/api/oem/orders/{id}` sang soft-cancel (`cancelled`/`CANCELLED`), them tab Lich Su Da Huy, dong bo badge Nguon tien theo `owner_type` tai khoan; xac nhan `POS_DB_BACKEND=do_fake`.
- **2026-11-19:** Gop `petcare2/main` vao `merge-main-into-cloudflare` (commit `13a2d2a`), giu tinh nang Cloudflare (Web Push, PWA, Durable Object) + gatekeeper `AGENTS.md`.
- **Ha tang Cloudflare (tu 2026-11-10):** `pos-mcare` & `pos-petnt` (Python Workers + Durable Object SQLite, `do_db.py`, `cloudflare/entry.py`, `cloudflare/build.py`), Web Push + cron keep-warm.

---

## 4. Việc Kế Tiếp
- [x] Deploy `cloudflare/build.py` + `npx wrangler deploy` cho `pos-mcare` va `pos-petnt` — xong 2026-12-13.
- [PAUSED] Dong bo don thuc te Thang 10/2026 tren Ban Hang San TMDT -> Pancake va doi soat bang luong thang 10 — **tam dung vo thoi han theo yeu cau cua anh (2026-12-13)**, khong phai da lam xong, chi khong uu tien hien tai. Mo lai khi anh yeu cau ro rang.

---

## Phien Ban & Ha Tang
- Chay: Cloudflare Workers + Durable Object (chinh) | Vercel Edge Static CDN (cu, du phong) | Nhanh Git: `merge-main-into-cloudflare`.
