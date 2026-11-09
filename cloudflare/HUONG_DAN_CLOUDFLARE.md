# Đưa POS lên Cloudflare (Workers + Durable Object)

Mỗi tiệm = 1 Worker riêng, dữ liệu nằm trong Durable Object (SQLite) của Worker đó.
Không cần máy tiệm bật, không cần Vercel/Tailscale.

```
Nhân viên (trình duyệt / app PWA)
      │  https://pos-mcare.<tài-khoản>.workers.dev  (hoặc tên miền riêng)
      ▼
Cloudflare Worker  ── /static/* trả thẳng từ Workers Assets
      ▼
Durable Object "PosStore"  ── chạy nguyên FastAPI (server.py) + SQLite đồng bộ (do_db.py)
```

## Chuẩn bị (1 lần)
1. Tạo tài khoản Cloudflare (anh tự làm), nên nâng **Workers Paid (~5 USD/tháng)**: gói Free giới hạn
   dung lượng code 3 MB, bản POS (kèm thư viện Python) lớn hơn mức đó.
2. Trên máy: `cd cloudflare` rồi `npx wrangler login` (mở trình duyệt, anh tự đăng nhập Cloudflare).

## Đóng gói
```
.venv\Scripts\python.exe cloudflare\build.py --deps
```

## Đặt khóa bí mật (mỗi Worker 1 lần)
```
cd cloudflare
npx wrangler secret put POS_JWT_SECRET
npx wrangler secret put POS_ADMIN_INITIAL_PASSWORD
npx wrangler secret put POS_IMPORT_KEY
```

## Triển khai
```
cd cloudflare
npx wrangler deploy
```
Tiệm thứ 2 (PetNT): đổi `name = "pos-petnt"` trong `wrangler.toml` (hoặc `--name pos-petnt`), đặt lại 3 khóa, deploy.

## Chuyển dữ liệu thật (làm lúc tiệm đóng cửa)
1. Tắt POS ở máy tiệm để không phát sinh đơn mới.
2. `.venv\Scripts\python.exe cloudflare\import_db.py --db data\pos.db --url https://pos-mcare.<tài-khoản>.workers.dev`
3. Công cụ in bảng đối chiếu số dòng từng bảng; phải báo **"XONG, khớp 100%"** mới dùng thật.
   Sau khi nạp, đăng nhập bằng tài khoản/mật khẩu **thật** của tiệm (bảng nhân viên đã được thay).

## Bot Telegram
Trên Cloudflare bot nhận tin qua webhook: vào POS (tài khoản chủ tiệm) gọi `POST /api/telegram/setup-webhook`
một lần sau khi đã nhập token bot trong Cài đặt.

## Kiểm tra nhanh sau khi deploy
- `GET /api/ping` → có `"app":"pos-offline-petcare"`
- `GET /api/cf-admin/selftest` (header `X-Import-Key`) → `httpx_async: OK`

## Giới hạn đã biết
- Mất internet ở tiệm = không bán được (khác bản chạy máy tiệm).
- Sao lưu: Durable Object có khôi phục theo thời điểm (30 ngày) của Cloudflare; không còn sao lưu file mỗi giờ.
- Các trang quản trị máy chủ tại tiệm (cập nhật từ xa, Tailscale, trạng thái 2 máy chủ) không dùng trên Cloudflare.
