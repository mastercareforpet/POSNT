"""Thong bao day (Web Push) bao don hang moi len dien thoai/may tinh nhan vien.

Luong chay:
1. Endpoint tao don goi `queue_new_order(...)` -> chi ghi vao hang doi trong bo nho cua request
   (KHONG goi mang, KHONG ghi DB -> khong lam cham/hong viec tao don).
2. Middleware `push_flush_middleware` (server.py) sau khi tra response: neu request thanh cong thi
   gui o nen - Cloudflare: `wait_until` (Durable Object tiep tuc chay sau khi tra response);
   may tiem: luong nen (thread).
3. Gui: kiem tra don con ton tai (phong khi transaction bi hoan tac), ma hoa aes128gcm + VAPID,
   POST toi dich vu push; subscription het han (404/410) bi xoa.

Gioi han goi Workers Free: toi da MAX_SENDS subrequest moi lan, 0 lan ghi DB khi gui binh thuong.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import threading
from urllib.parse import urlparse

from services import webpush_crypto as wc

logger = logging.getLogger("web_push")

MAX_SENDS = 40  # Workers Free: 50 subrequest/luot, chua lai cho viec khac
TTL_SECONDS = 24 * 3600
DEFAULT_SUBJECT = "https://mastercareforpet.com"

_SCHEMA_READY = {"ok": False}
_PENDING: contextvars.ContextVar = contextvars.ContextVar("pos_push_pending", default=None)
# Cho test: thay ham gui HTTP that bang ham gia (async (url, headers, body) -> status)
_TRANSPORT = {"post": None}


# ---------------------------------------------------------------- DB
def _db():
    from database import get_db
    return get_db()


def ensure_schema(cur, force: bool = False) -> None:
    """Tao bang (init_db goi luc khoi dong; cac cho khac chi chay neu tien trinh chua tao)."""
    if _SCHEMA_READY["ok"] and not force:
        return
    cur.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            staff_id INTEGER,
            endpoint TEXT NOT NULL UNIQUE,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            user_agent TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_push_subscriptions_staff ON push_subscriptions(staff_id)")
    _SCHEMA_READY["ok"] = True


def get_vapid_keys(cur=None) -> tuple[str, str]:
    """(private, public) b64url. Uu tien bien moi truong/secret; neu thieu thi tao 1 lan luu vao settings."""
    priv = (os.environ.get("POS_VAPID_PRIVATE_KEY") or "").strip()
    pub = (os.environ.get("POS_VAPID_PUBLIC_KEY") or "").strip()
    if priv and pub:
        return priv, pub
    own = cur is None
    conn = _db() if own else None
    cur = cur or conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key='web_push_vapid_keys'")
    row = cur.fetchone()
    if row and row[0]:
        try:
            data = json.loads(row[0])
            return data["private"], data["public"]
        except Exception:  # noqa: BLE001
            pass
    priv, pub = wc.generate_vapid_keys()
    cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('web_push_vapid_keys', ?)",
                (json.dumps({"private": priv, "public": pub}),))
    if own:
        conn.commit()
    return priv, pub


def save_subscription(cur, staff_id, sub: dict, user_agent: str = "") -> None:
    ensure_schema(cur)
    endpoint = str(sub.get("endpoint") or "").strip()
    keys = sub.get("keys") or {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not endpoint.startswith("https://") or not p256dh or not auth:
        raise ValueError("Dang ky thong bao khong hop le")
    wc.point_from_bytes(wc.b64u_decode(p256dh))  # kiem tra khoa
    if len(wc.b64u_decode(auth)) < 16:
        raise ValueError("Khoa auth khong hop le")
    # 1 lenh ghi: dang ky moi hoac cap nhat khoa/nguoi dung cua thiet bi cu
    cur.execute("""
        INSERT INTO push_subscriptions (staff_id, endpoint, p256dh, auth, user_agent)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(endpoint) DO UPDATE SET staff_id=excluded.staff_id, p256dh=excluded.p256dh,
            auth=excluded.auth, user_agent=excluded.user_agent
    """, (staff_id, endpoint, p256dh, auth, (user_agent or "")[:200]))


def delete_subscription(cur, endpoint: str, staff_id=None) -> int:
    ensure_schema(cur)
    if staff_id is None:
        cur.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))
    else:
        cur.execute("DELETE FROM push_subscriptions WHERE endpoint=? AND staff_id=?", (endpoint, staff_id))
    return cur.rowcount or 0


# ---------------------------------------------------------------- hang doi theo request
def begin_request():
    """Middleware goi dau request: tao hang doi rieng."""
    return _PENDING.set([])


def end_request(token) -> list:
    items = _PENDING.get() or []
    try:
        _PENDING.reset(token)
    except ValueError:
        _PENDING.set(None)
    return list(items)


def _queue(item: dict) -> None:
    pending = _PENDING.get()
    if pending is None:
        return  # ngoai request HTTP (script, test truc tiep) -> bo qua
    key = (item.get("kind"), item.get("ref"))
    if any((p.get("kind"), p.get("ref")) == key for p in pending):
        return  # transaction chay lai (NeedsNetwork) -> khong bao trung
    pending.append(item)


def _fmt_vnd(amount) -> str:
    try:
        return f"{int(round(float(amount or 0))):,}".replace(",", ".") + "đ"
    except Exception:  # noqa: BLE001
        return ""


def queue_new_order(code: str, final_amount=0, staff_name: str = "", staff_id=None) -> None:
    """Ten khach doc luc gui (o nen) de endpoint tao don khong ton them truy van."""
    _queue({
        "kind": "pos_order", "ref": code, "exclude_staff_id": staff_id,
        "title": f"🧾 Đơn mới {code}",
        "amount": final_amount, "staff_name": staff_name,
        "url": f"/?open_order={code}",
        "tag": f"order-{code}",
    })


BACKFILL_MIN = 50


def queue_marketplace_orders(platform: str, new_codes: list, total_seen: int | None = None) -> None:
    """total_seen: so don lay ve trong lan dong bo. Neu TOAN BO deu moi va nhieu (lan dong bo dau tien /
    nap lai lich su) thi khong bao, tranh 1 thong bao "3.000 don moi" vo nghia."""
    if not new_codes:
        return
    if total_seen is not None and len(new_codes) >= total_seen and len(new_codes) > BACKFILL_MIN:
        return
    n = len(new_codes)
    sample = ", ".join(new_codes[:3]) + ("…" if n > 3 else "")
    _queue({
        "kind": "marketplace", "ref": f"{platform}:{new_codes[0]}:{n}",
        "title": f"🛍️ {n} đơn sàn mới ({platform.capitalize()})",
        "body": sample,
        "url": "/?tab=marketplace",
        "tag": f"mkt-{platform}",
    })


# ---------------------------------------------------------------- gui
def _load_targets(items: list):
    """Doc subscription + loai don da bi hoan tac. Chi doc DB."""
    conn = _db()
    try:
        return _load_targets_with(conn, items)
    finally:
        conn.close()


def _load_targets_with(conn, items: list):
    cur = conn.cursor()
    if not items:
        return [], [], (None, None)
    cur.execute("SELECT COUNT(*) FROM push_subscriptions")
    if not cur.fetchone()[0]:
        return [], [], (None, None)  # chua thiet bi nao bat -> khong doc gi them
    alive = []
    for it in items:
        if it.get("kind") == "pos_order":
            cur.execute("SELECT c.name AS customer_name FROM orders o LEFT JOIN contacts c ON c.id = o.customer_id "
                        "WHERE o.code=? LIMIT 1", (it["ref"],))
            row = cur.fetchone()
            if not row:
                continue  # transaction tao don da bi hoan tac
            parts = [_fmt_vnd(it.get("amount")), row["customer_name"] or "Khách lẻ",
                     it.get("staff_name") and f"NV {it['staff_name']}"]
            it = dict(it, body=" · ".join(p for p in parts if p))
        alive.append(it)
    cur.execute("SELECT id, staff_id, endpoint, p256dh, auth FROM push_subscriptions ORDER BY id DESC LIMIT ?",
                (MAX_SENDS,))
    subs = [{"id": s["id"], "staff_id": s["staff_id"], "endpoint": s["endpoint"],
             "p256dh": s["p256dh"], "auth": s["auth"]} for s in cur.fetchall()]
    keys = get_vapid_keys(cur) if subs and alive else (None, None)
    conn.commit()
    return alive, subs, keys


def _delete_dead(ids: list) -> None:
    if not ids:
        return
    conn = _db()
    cur = conn.cursor()
    ph = ",".join("?" for _ in ids)
    try:
        cur.execute(f"DELETE FROM push_subscriptions WHERE id IN ({ph})", tuple(ids))
        conn.commit()
    finally:
        conn.close()


async def _http_post(url: str, headers: dict, body: bytes) -> int:
    if _TRANSPORT["post"] is not None:
        return await _TRANSPORT["post"](url, headers, body)
    import httpx
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(url, headers=headers, content=body)
        if r.status_code >= 400:
            logger.warning("Push %s -> %s %s", urlparse(url).netloc, r.status_code, r.text[:200])
        return r.status_code


async def send_one(sub: dict, payload: dict, vapid_private: str, vapid_public: str, subject: str | None = None) -> int:
    endpoint = sub["endpoint"]
    u = urlparse(endpoint)
    audience = f"{u.scheme}://{u.netloc}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    body = await wc.encrypt_payload(data, wc.b64u_decode(sub["p256dh"]), wc.b64u_decode(sub["auth"]))
    auth = await wc.vapid_authorization(audience, vapid_private, vapid_public,
                                        subject or os.environ.get("POS_VAPID_SUBJECT") or DEFAULT_SUBJECT)
    headers = {
        "Authorization": auth,
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(TTL_SECONDS),
        "Urgency": "high",
    }
    if payload.get("tag"):
        headers["Topic"] = "".join(ch for ch in payload["tag"] if ch.isalnum() or ch in "-_")[:32]
    return await _http_post(endpoint, headers, body)


async def send_to_subscriptions(items: list, subs: list, keys) -> dict:
    stats = {"sent": 0, "failed": 0, "removed": 0}
    dead = []
    budget = MAX_SENDS
    for it in items:
        payload = {k: it[k] for k in ("title", "body", "url", "tag") if it.get(k)}
        for sub in subs:
            if it.get("exclude_staff_id") is not None and sub.get("staff_id") == it["exclude_staff_id"]:
                continue
            if sub["id"] in dead:
                continue
            if budget <= 0:
                return stats | {"dead": dead}
            budget -= 1
            try:
                status = await send_one(sub, payload, keys[0], keys[1])
            except Exception as e:  # noqa: BLE001
                logger.warning("Gui push loi: %s", e)
                stats["failed"] += 1
                continue
            if status in (404, 410):
                dead.append(sub["id"])
            elif 200 <= status < 300:
                stats["sent"] += 1
            else:
                stats["failed"] += 1
    stats["dead"] = dead
    return stats


async def flush(items: list) -> dict:
    """Gui moi thong bao trong hang doi. Khong bao gio nem loi."""
    try:
        alive, subs, keys = _load_targets(items)
        if not alive or not subs:
            return {"sent": 0, "failed": 0, "removed": 0}
        stats = await send_to_subscriptions(alive, subs, keys)
        dead = stats.pop("dead", [])
        if dead:
            _delete_dead(dead)
            stats["removed"] = len(dead)
        return stats
    except Exception as e:  # noqa: BLE001
        logger.error("Gui thong bao day that bai: %s", e, exc_info=True)
        return {"sent": 0, "failed": 0, "removed": 0, "error": str(e)}


def dispatch(items: list) -> None:
    """Chay flush o nen, khong cho request phai doi."""
    if not items:
        return
    if os.environ.get("POS_RUNTIME") == "cloudflare":
        try:
            from pyodide.ffi import create_proxy  # type: ignore
            from workers import wait_until  # type: ignore

            task = asyncio.ensure_future(flush(items))
            proxy = create_proxy(task)
            task.add_done_callback(lambda _f: proxy.destroy())
            wait_until(proxy)
        except Exception as e:  # noqa: BLE001
            logger.error("Khong dat lich gui push: %s", e)
        return
    t = threading.Thread(target=lambda: asyncio.run(flush(items)), daemon=True, name="web-push")
    t.start()
    if os.environ.get("POS_PUSH_SYNC") == "1":  # test: cho gui xong de kiem tra ket qua
        t.join(30)


async def send_test(staff_id) -> dict:
    """Gui thu toi moi thiet bi cua 1 nhan vien (nut "Gui thu" trong Cai dat)."""
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, staff_id, endpoint, p256dh, auth FROM push_subscriptions WHERE staff_id=? "
                    "ORDER BY id DESC LIMIT ?", (staff_id, MAX_SENDS))
        subs = [{"id": s["id"], "staff_id": s["staff_id"], "endpoint": s["endpoint"],
                 "p256dh": s["p256dh"], "auth": s["auth"]} for s in cur.fetchall()]
        if not subs:
            return {"sent": 0, "failed": 0, "removed": 0, "devices": 0}
        keys = get_vapid_keys(cur)
        conn.commit()
    finally:
        conn.close()
    item = {"kind": "test", "ref": "test", "title": "🔔 Thông báo thử",
            "body": "POS đã bật thông báo trên thiết bị này.", "url": "/", "tag": "pos-test"}
    stats = await send_to_subscriptions([item], subs, keys)
    dead = stats.pop("dead", [])
    if dead:
        _delete_dead(dead)
        stats["removed"] = len(dead)
    stats["devices"] = len(subs)
    return stats
