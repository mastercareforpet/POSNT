"""Kiểm thử hồi quy bảo mật: ẩn secret trong /api/settings, RBAC tài chính/kho/AI, chống spoof X-Forwarded-For, CORS."""
import json
import pytest
from fastapi.testclient import TestClient

import database
from dependencies import get_current_user
from server import app


@pytest.fixture
def sec_db(tmp_path, monkeypatch):
    db_path = tmp_path / "test_sec.db"
    monkeypatch.setenv("POS_DB_PATH", str(db_path))
    database.init_db()
    conn = database.get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO staff (name, username, role, is_active, is_payroll_staff) VALUES ('Low Staff', 'lowstaff', 'staff', 1, 1)"
    )
    low_id = cur.lastrowid
    # Xóa mọi quyền mặc định của role staff để đảm bảo principal quyền thấp nhất
    cur.execute("DELETE FROM role_permissions WHERE role = 'staff'")
    cur.execute("DELETE FROM staff_permissions WHERE staff_id = ?", (low_id,))
    cur.executemany(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        [
            ("gemini_api_key", "AIzaSyDUMMYSECRETKEY123456"),
            ("web_push_vapid_keys", json.dumps({"private": "DUMMY_PRIV_KEY", "public": "DUMMY_PUB_KEY"})),
            ("google_drive_webhook_url", "https://script.google.com/macros/s/DUMMY/exec"),
            ("hrm_staff_sheet_url", "https://docs.google.com/spreadsheets/d/DUMMY"),
            ("live_tunnel_url", "https://dummy.trycloudflare.com"),
            ("shop_name", "MasterCare Test"),
        ],
    )
    conn.commit()
    conn.close()
    yield {"low_id": low_id}
    app.dependency_overrides.clear()


def test_settings_hides_vapid_and_secrets_from_staff_and_owner(sec_db):
    client = TestClient(app)

    # 1. Nhân viên thường: không thấy bất kỳ secret / webhook / sheet URL nào
    app.dependency_overrides[get_current_user] = lambda: {"id": sec_db["low_id"], "name": "Low Staff", "role": "staff"}
    r_staff = client.get("/api/settings")
    assert r_staff.status_code == 200
    d_staff = r_staff.json()
    assert d_staff.get("shop_name") == "MasterCare Test"
    for forbidden in ("gemini_api_key", "web_push_vapid_keys", "google_drive_webhook_url", "hrm_staff_sheet_url", "live_tunnel_url"):
        assert forbidden not in d_staff, f"Leaked {forbidden} to low-privilege staff!"

    # 2. Chủ shop (owner): vẫn KHÔNG bao giờ lộ private key VAPID hay gemini_api_key thô, nhưng vẫn đọc được webhook cấu hình
    app.dependency_overrides[get_current_user] = lambda: {"id": 1, "name": "Admin", "role": "owner"}
    r_owner = client.get("/api/settings")
    assert r_owner.status_code == 200
    d_owner = r_owner.json()
    assert "gemini_api_key" not in d_owner
    assert "web_push_vapid_keys" not in d_owner
    assert "google_drive_webhook_url" in d_owner


def test_low_privilege_staff_blocked_from_sensitive_endpoints(sec_db):
    client = TestClient(app)
    app.dependency_overrides[get_current_user] = lambda: {"id": sec_db["low_id"], "name": "Low Staff", "role": "staff"}

    assert client.post("/api/ai/config", json={"gemini_api_key": "x", "gemini_model": "gemini-2.5-flash"}).status_code == 403
    assert client.post("/api/ai/test-key", json={"gemini_api_key": "x"}).status_code == 403
    assert client.get("/api/cashbook").status_code == 403
    assert client.get("/api/reports/summary").status_code == 403
    assert client.get("/api/reports/analytics").status_code == 403
    assert client.get("/api/purchases").status_code == 403
    assert client.post("/api/products/bulk-status", json={"ids": [1], "is_active": 0}).status_code == 403
    assert client.get("/api/bom/export").status_code == 403
    assert client.get("/project-map").status_code == 403

    # Owner vẫn truy cập bình thường
    app.dependency_overrides[get_current_user] = lambda: {"id": 1, "name": "Admin", "role": "owner"}
    assert client.get("/api/cashbook").status_code == 200
    assert client.get("/api/reports/summary").status_code == 200
    assert client.get("/api/purchases").status_code == 200


def test_server_status_blocks_spoofed_xff_and_cors_rejects_evil_origin(sec_db):
    client = TestClient(app, follow_redirects=False)

    # Giả mạo X-Forwarded-For: 127.0.0.1 phải bị chặn (302 về /)
    r_xff = client.get("/server-status", headers={"X-Forwarded-For": "127.0.0.1"})
    assert r_xff.status_code == 302

    # CORS không trả allow-origin cho domain lạ
    r_cors = client.options(
        "/api/ping",
        headers={"Origin": "https://evil.example.com", "Access-Control-Request-Method": "GET"},
    )
    assert r_cors.headers.get("access-control-allow-origin") != "https://evil.example.com"
    assert r_cors.headers.get("access-control-allow-origin") != "*"

    # CORS cho phép đúng domain thật của tiệm
    r_ok = client.options(
        "/api/ping",
        headers={"Origin": "https://mcare.mastercareforpet.com", "Access-Control-Request-Method": "GET"},
    )
    assert r_ok.headers.get("access-control-allow-origin") == "https://mcare.mastercareforpet.com"
