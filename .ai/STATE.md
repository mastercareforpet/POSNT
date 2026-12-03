# PROJECT STATE — POS Petcare & Retail (Cloud D1 + Vercel + Local dual-server)

**Checkpoint:** 2026-12-03 — Chuan hoa logic tru no FIFO NCC: chi tru don da nhan hang (loai huy/nhap/chua nhan), xep chung PO+OEM theo ngay tao, sua huy phieu nhap khong an no dau ky, dong bo Danh ba NCC & Dong Tien
**Checkpoint truoc:** 2026-12-02 — Sua loc nhan vien dang lam viec tren Bang Luong/Cham Cong, thuong sinh nhat > 0 cong, va tach tab rieng Thuong, Phat & Phu Cap
**Lich su checkpoint:** .ai/checkpoints/PROJECT_STATE.json, .ai/checkpoints/CHECKPOINT_2026_10_25.md
**Server:** Local http://127.0.0.1:8998 (MCare, data/pos.db) + :8997 (PetNT, data/pos_instance2.db)
**Cloud:** https://mcare.mastercareforpet.com & https://petnt.mastercareforpet.com (Cloudflare Workers + Durable Object SQLite) | Vercel cu: mcarepet.vercel.app, petnt.vercel.app
**Remote:** https://github.com/mastercareforpet/pos-pet-oem.git (nhanh hien tai: merge-main-into-cloudflare)
**Version:** v3.6.121+ (version_helper.py + git)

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

## Phien 2026-11-20 — Soft-cancel Purchases & OEM + Lich Su Da Huy + Dong bo Nguon tien/Tai khoan

## 1. Phiên Hiện Tại (2026-11-20)
- **Van de goc (/brainstorming do user neu):** (1) Huy phieu nhap/don OEM = DELETE xoa cung khoi DB -> mat dau, khong xem lai duoc; (2) Khi tra no phieu nhap, dropdown "Nguon tien" doc lap voi "Chi tu tai khoan" -> chon tai khoan Cty nhung van ghi nhan no Ca Nhan do khong dong bo.
- **Fix purchases (routers/purchases.py, database.py, templates/index.html, static/js/modules/purchases.js):** DELETE /api/purchases/{code} doi thanh soft-cancel (UPDATE status='cancelled', cancelled_at/by/reason), giu cashbook (noi note thay vi xoa); them sub-tab "Lich Su Da Huy" trong man Nhap Hang; GET /api/purchases nhan filter ?status=; modal tra no doi dropdown "Nguon tien" thanh badge tu dong theo owner_type cua tai khoan da chon.
- **Fix OEM tuong tu (routers/oem.py, static/js/modules/productions.js, templates/index.html):** DELETE /api/oem/orders/{id} soft-cancel (status='CANCELLED'), giu nguyen hoan kho/NVL/no NCC; them option "Da huy (Lich su)" vao dropdown loc trang thai; an nut Sua/Xoa khi da huy; hoi ly do huy. pay_single_order_debt (oem.py) da dung tu truoc — KHONG co bug #2 nhu purchases.
- **Migration:** database.py them cancelled_at/cancelled_by/cancel_reason vao purchases + oem_orders (idempotent).
- **Verify Cloudflare:** chay full flow qua POS_DB_BACKEND=do_fake (gia lap Durable Object) cho ca purchases va OEM — khong crash, giu dung status + audit trail. Deploy = cd cloudflare && python build.py && npx wrangler deploy (khong doi secret).
- **Test:** Sua 2 test cu (test_oem_order_edit_delete.py, test_oem_order_discount_modes.py) khop hanh vi soft-cancel moi. Toan bo pytest lien quan pass; 3 fail con lai xac nhan pre-existing qua git stash.

## 2. Bằng Chứng Kiểm Thử
- `do_fake` backend (Durable Object giả lập): tạo→nhận hàng/cọc→hủy cho cả purchases và OEM, record giữ status đúng, nợ hoàn tác đúng, không crash.
- `pytest` toàn bộ test liên quan purchases/OEM/checkpoint/git-hygiene/do_db_adapter: pass; 3 fail xác nhận pre-existing (so sánh qua `git stash` với bản gốc).

---

## Phien Merge (2026-11-19) — Gop petcare2/main vao merge-main-into-cloudflare
- Gop 19 file conflict giua nhanh Cloudflare (HEAD faaee4f) va petcare2/main (b010c60), dung skill merge-reconciler. Giu toan bo tinh nang Cloudflare (Web Push, PWA, Durable Object) + gatekeeper AGENTS.md/CLAUDE.md tu sinh tu petcare2/main.
- **Su co & bai hoc:** 4 file bi git tu 3-way-merge "sach" (mat init_db()) — luon diff lai toan file, khong tin "file M khong marker" la dung. git stash giua luc merge do xoa .git/MERGE_HEAD -> phuc hoi thu cong + commit lai dung (13a2d2a, 2 parent).
- **Kiem thu:** test_checkpoint_integrity.py + test_git_hygiene.py 11/11 pass.

---

## Ha tang Cloudflare (chay tu 2026-11-10)
- **Live:** pos-mcare & pos-petnt — Python Workers + Durable Object SQLite, goi Workers Paid. do_db.py (adapter sqlite3 -> ctx.storage.sql), cloudflare/entry.py, cloudflare/build.py. Huong dan: cloudflare/HUONG_DAN_CLOUDFLARE.md.
- **Web Push** (services/web_push.py) thay Telegram bao don moi. **Keep-warm:** cron moi phut 6:00-23:59 VN.
- **Con ton:** viet lai Worker cong vao bang JS cho nhe; git push nhanh cloudflare-workers len remote goc.

---

## Viec Ke Tiep (Next Priority Tasks)

## 4. Việc Kế Tiếp
- [ ] User test truc tiep luong huy phieu nhap/OEM + tra no chon tai khoan Cty tren server local (:8998) truoc khi push len Cloudflare.
- [ ] Deploy cloudflare/build.py + wrangler deploy cho ca pos-mcare va pos-petnt sau khi user xac nhan test OK.
- [ ] Dong bo don thuc te Thang 10/2026 tren Ban Hang San TMDT -> Pancake va doi soat bang luong thang 10.

---

## Phien Ban & Ha Tang
- Chay: Cloudflare Workers + Durable Object (chinh) | Vercel Edge Static CDN (cu, du phong).
- Nhanh Git hien tai: merge-main-into-cloudflare.
