"""Thong bao day (Web Push): ma hoa RFC 8291/8292, API dang ky, gui khi tao don (HTTP gia lap)."""
import asyncio
import hashlib
import hmac
import json

import pytest
from starlette.testclient import TestClient

from database import get_db, init_db
from routers.auth import _make_token
from server import app
from services import web_push
from services import webpush_crypto as wc

client = TestClient(app)
STAFF_SELL, STAFF_OTHER = 9871, 9872
PRODUCT_ID, CUSTOMER_ID = 9871, 9871


# ---------------------------------------------------------------- ma hoa
def test_aes128_fips197_vector():
    rk = wc._expand_key(bytes(range(16)))
    assert wc._aes_block(rk, bytes.fromhex("00112233445566778899aabbccddeeff")).hex() == "69c4e0d86a7b0430d8cdb78070b4c55a"


def test_aes_gcm_nist_vector():
    # NIST GCM test case 3 (AES-128, IV 96 bit, khong AAD)
    key = bytes.fromhex("feffe9928665731c6d6a8f9467308308")
    iv = bytes.fromhex("cafebabefacedbaddecaf888")
    pt = bytes.fromhex("d9313225f88406e5a55909c5aff5269a86a7a9531534f7da2e4c303d8a318a72"
                       "1c3c0c95956809532fcf0e2449a6b525b16aedf5aa0de657ba637b391aafd255")
    out = wc.aes128gcm_encrypt(key, iv, pt)
    assert out[:-16].hex() == ("42831ec2217774244b7221b784d0d49ce3aa212f2c02a4e035c17e2329aca12e"
                               "21d514b25466931c7d8f6a5aac84aa051ba30b396a0aac973d58e091473f5985")
    assert out[-16:].hex() == "4d5c2af327cd64a62cf35abd2ba6fab4"


def test_rfc8291_appendix_a_vector():
    body = wc.encrypt_payload_py(
        b"When I grow up, I want to be a watermelon",
        wc.b64u_decode("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"),
        wc.b64u_decode("BTBZMqHH6r4Tts7J_aSIgg"),
        as_private=wc.b64u_decode("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"),
        salt=wc.b64u_decode("DGv6ra1nlYgDCS1FRnbzlw"),
    )
    assert wc.b64u_encode(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl"
        "7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")


def test_ecdsa_sign_verify_and_vapid_header():
    priv, pub = wc.generate_vapid_keys()
    sig = wc.ecdsa_sign(wc.b64u_decode(priv), b"abc")
    assert wc.ecdsa_verify(wc.b64u_decode(pub), b"abc", sig)
    assert not wc.ecdsa_verify(wc.b64u_decode(pub), b"abd", sig)

    wc._JWT_CACHE.clear()
    header = asyncio.run(wc.vapid_authorization("https://fcm.googleapis.com", priv, pub, "https://example.test"))
    assert header.startswith("vapid t=") and header.endswith(f", k={pub}")
    jwt = header[len("vapid t="):header.index(", k=")]
    h, c, s = jwt.split(".")
    claims = json.loads(wc.b64u_decode(c))
    assert claims["aud"] == "https://fcm.googleapis.com" and claims["sub"] == "https://example.test"
    assert json.loads(wc.b64u_decode(h)) == {"typ": "JWT", "alg": "ES256"}
    assert wc.ecdsa_verify(wc.b64u_decode(pub), f"{h}.{c}".encode(), wc.b64u_decode(s))


def _hkdf(salt, ikm, info, n):
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:n]


def decrypt(body: bytes, ua_priv: bytes, auth: bytes) -> dict:
    """Giai ma phia trinh duyet (de kiem tra noi dung gui di)."""
    salt, idlen = body[:16], body[20]
    as_pub = body[21:21 + idlen]
    ct = body[21 + idlen:]
    ua_pub = wc.public_from_private(ua_priv)
    shared = wc.ecdh(ua_priv, as_pub)
    ikm = _hkdf(auth, shared, b"WebPush: info\x00" + ua_pub + as_pub, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    data = ct[:-16]
    keystream = wc.aes128gcm_encrypt(cek, nonce, bytes(len(data)))[:len(data)]
    plain = bytes(a ^ b for a, b in zip(data, keystream))
    # tag dung -> ma hoa lai ra dung ban goc
    assert wc.aes128gcm_encrypt(cek, nonce, plain) == ct
    assert plain.endswith(b"\x02")
    return json.loads(plain[:-1].decode("utf-8"))


# ---------------------------------------------------------------- API + gui
def _device():
    priv = wc.generate_private_key()
    auth = b"0123456789abcdef"
    return priv, auth, {"endpoint": f"https://push.example.test/send/{wc.b64u_encode(priv[:6])}",
                        "keys": {"p256dh": wc.b64u_encode(wc.public_from_private(priv)), "auth": wc.b64u_encode(auth)}}


def _headers(staff_id):
    return {"Authorization": f"Bearer {_make_token(staff_id, token_version=0)}"}


@pytest.fixture()
def push_env(monkeypatch):
    saved = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    init_db()
    conn = get_db()
    cur = conn.cursor()
    web_push.ensure_schema(cur)
    cur.execute("DELETE FROM push_subscriptions WHERE endpoint LIKE 'https://push.example.test/%'")
    for sid, name in ((STAFF_SELL, "NV Bán Push"), (STAFF_OTHER, "Chủ Push")):
        cur.execute("INSERT OR IGNORE INTO staff (id, name, role, is_active, token_version) VALUES (?, ?, 'owner', 1, 0)", (sid, name))
        cur.execute("UPDATE staff SET is_active = 1, token_version = 0 WHERE id = ?", (sid,))
    cur.execute("INSERT OR IGNORE INTO contacts (id, type, name, phone, debt) VALUES (?, 'customer', 'Khách Push', '0900009871', 0)", (CUSTOMER_ID,))
    cur.execute("INSERT OR IGNORE INTO products (id, code, name, type, sell_price, cost_price, stock, is_active) "
                "VALUES (?, 'SP-PUSH', 'SP Push', 'product', 150000, 50000, 100, 1)", (PRODUCT_ID,))
    cur.execute("UPDATE products SET stock = 100, is_active = 1 WHERE id = ?", (PRODUCT_ID,))
    conn.commit()
    conn.close()

    sent = []

    async def fake_post(url, headers, body):
        sent.append({"url": url, "headers": headers, "body": body})
        return 410 if url.endswith("/gone") else 201

    monkeypatch.setitem(web_push._TRANSPORT, "post", fake_post)
    monkeypatch.setenv("POS_PUSH_SYNC", "1")
    yield sent
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)
    conn = get_db()
    cur = conn.cursor()
    # Don/NV test giu lai (so quy, ton kho... tham chieu khoa ngoai), giong cac test POS khac
    cur.execute("DELETE FROM push_subscriptions WHERE endpoint LIKE 'https://push.example.test/%'")
    conn.commit()
    conn.close()


def _count_subs(endpoint):
    conn = get_db()
    n = conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).fetchone()[0]
    conn.close()
    return n


def test_subscribe_api(push_env):
    assert client.get("/api/push/public-key").status_code == 401
    r = client.get("/api/push/public-key", headers=_headers(STAFF_OTHER))
    assert r.status_code == 200
    assert len(wc.b64u_decode(r.json()["public_key"])) == 65

    _priv, _auth, sub = _device()
    assert client.post("/api/push/subscribe", json=sub).status_code == 401
    for _ in range(2):  # dang ky lai cung thiet bi -> khong nhan doi
        assert client.post("/api/push/subscribe", json=sub, headers=_headers(STAFF_OTHER)).status_code == 200
    assert _count_subs(sub["endpoint"]) == 1

    bad = dict(sub, keys={"p256dh": "abc", "auth": "x"})
    assert client.post("/api/push/subscribe", json=bad, headers=_headers(STAFF_OTHER)).status_code == 400
    insecure = dict(sub, endpoint="http://push.example.test/x")
    assert client.post("/api/push/subscribe", json=insecure, headers=_headers(STAFF_OTHER)).status_code == 400

    r = client.post("/api/push/unsubscribe", json={"endpoint": sub["endpoint"]}, headers=_headers(STAFF_OTHER))
    assert r.status_code == 200 and r.json()["removed"] == 1
    assert _count_subs(sub["endpoint"]) == 0


def test_new_order_sends_push_and_removes_expired(push_env):
    sent = push_env
    owner_priv, owner_auth, owner_sub = _device()
    seller_priv, _seller_auth, seller_sub = _device()
    _gone_priv, _gone_auth, gone_sub = _device()
    gone_sub["endpoint"] = "https://push.example.test/gone"
    assert client.post("/api/push/subscribe", json=owner_sub, headers=_headers(STAFF_OTHER)).status_code == 200
    assert client.post("/api/push/subscribe", json=gone_sub, headers=_headers(STAFF_OTHER)).status_code == 200
    assert client.post("/api/push/subscribe", json=seller_sub, headers=_headers(STAFF_SELL)).status_code == 200
    sent.clear()

    res = client.post("/api/orders", headers=_headers(STAFF_SELL), json={
        "customer_id": CUSTOMER_ID, "staff_id": STAFF_SELL, "paid_amount": 300000, "discount": 0,
        "shipping_fee": 0, "items": [{"product_id": PRODUCT_ID, "quantity": 2, "price": 150000}],
    })
    assert res.status_code == 200, res.text
    code = res.json()["order_code"]

    urls = sorted(s["url"] for s in sent)
    # Nguoi tao don khong tu nhan thong bao cua chinh minh
    assert urls == sorted([owner_sub["endpoint"], gone_sub["endpoint"]])
    msg = next(s for s in sent if s["url"] == owner_sub["endpoint"])
    assert msg["headers"]["Content-Encoding"] == "aes128gcm"
    assert msg["headers"]["Authorization"].startswith("vapid t=")
    assert int(msg["headers"]["TTL"]) > 0
    payload = decrypt(msg["body"], owner_priv, owner_auth)
    assert payload["title"] == f"🧾 Đơn mới {code}"
    assert "300.000đ" in payload["body"] and "Khách Push" in payload["body"]
    assert payload["url"] == f"/?open_order={code}"

    # 410 Gone -> xoa dang ky het han, giu dang ky con song
    assert _count_subs(gone_sub["endpoint"]) == 0
    assert _count_subs(owner_sub["endpoint"]) == 1


def test_failed_order_sends_nothing_and_push_errors_do_not_break_orders(push_env, monkeypatch):
    sent = push_env
    _p, _a, sub = _device()
    assert client.post("/api/push/subscribe", json=sub, headers=_headers(STAFF_OTHER)).status_code == 200
    sent.clear()

    # Don loi (san pham khong ton tai) -> khong thong bao
    res = client.post("/api/orders", headers=_headers(STAFF_SELL), json={
        "customer_id": CUSTOMER_ID, "staff_id": STAFF_SELL, "paid_amount": 0, "items": [{"product_id": 987654321, "quantity": 1, "price": 1}],
    })
    assert res.status_code in (400, 404), res.text
    assert sent == []

    # Dich vu push loi -> don van tao thanh cong
    async def boom(url, headers, body):
        raise RuntimeError("push service down")

    monkeypatch.setitem(web_push._TRANSPORT, "post", boom)
    res = client.post("/api/orders", headers=_headers(STAFF_SELL), json={
        "customer_id": CUSTOMER_ID, "staff_id": STAFF_SELL, "paid_amount": 150000, "items": [{"product_id": PRODUCT_ID, "quantity": 1, "price": 150000}],
    })
    assert res.status_code == 200, res.text


def test_rolled_back_order_is_not_announced(push_env):
    """Don bi hoan tac sau khi da xep hang (vd transaction Durable Object) -> khong gui."""
    sent = push_env
    _p, _a, sub = _device()
    assert client.post("/api/push/subscribe", json=sub, headers=_headers(STAFF_OTHER)).status_code == 200
    sent.clear()
    stats = asyncio.run(web_push.flush([{"kind": "pos_order", "ref": "HD-KHONG-TON-TAI-9871", "title": "x", "url": "/"}]))
    assert stats["sent"] == 0 and sent == []


def test_marketplace_new_orders_queue_and_test_button(push_env):
    sent = push_env
    priv, auth, sub = _device()
    assert client.post("/api/push/subscribe", json=sub, headers=_headers(STAFF_OTHER)).status_code == 200
    sent.clear()

    token = web_push.begin_request()
    web_push.queue_marketplace_orders("pancake", ["A1", "A2", "A3", "A4"])
    web_push.queue_marketplace_orders("pancake", [])
    # Lan dong bo dau tien (toan bo 300 don deu "moi") -> khong bao
    web_push.queue_marketplace_orders("shopee", [f"S{i}" for i in range(300)], total_seen=300)
    items = web_push.end_request(token)
    assert len(items) == 1 and items[0]["title"] == "🛍️ 4 đơn sàn mới (Pancake)"
    asyncio.run(web_push.flush(items))
    assert decrypt(sent[0]["body"], priv, auth)["url"] == "/?tab=marketplace"

    sent.clear()
    r = client.post("/api/push/test", headers=_headers(STAFF_OTHER))
    assert r.status_code == 200 and r.json()["sent"] == 1
    assert decrypt(sent[0]["body"], priv, auth)["title"] == "🔔 Thông báo thử"
    # Thiet bi chua bat -> bao loi ro rang
    assert client.post("/api/push/test", headers=_headers(STAFF_SELL)).status_code == 400
