"""Bot Telegram kieu webhook - dung khi POS chay tren Cloudflare (khong co thread de polling).

- POST /api/telegram/webhook        : Telegram goi vao moi khi co tin nhan. Xac thuc bang header
                                      X-Telegram-Bot-Api-Secret-Token (bi mat tu sinh, luu trong settings).
- POST /api/telegram/setup-webhook  : chu tiem bam 1 lan sau khi nhap token bot -> dang ky webhook voi Telegram.
- POST /api/telegram/remove-webhook : go webhook (vd khi quay ve chay may tiem kieu polling).
"""
import hmac
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request

from dependencies import require_role
from services import telegram_bot as tg

router = APIRouter(prefix="/api/telegram", tags=["Telegram webhook"])


@router.post("/webhook", include_in_schema=False)
async def telegram_webhook(request: Request):
    # Cong khai voi Internet (Telegram goi vao) nhung bat buoc header secret token -> 403 neu sai.
    secret = tg.get_telegram_setting("telegram_webhook_secret")
    given = request.headers.get("x-telegram-bot-api-secret-token") or ""
    if not secret or not hmac.compare_digest(secret, given):
        raise HTTPException(status_code=403, detail="forbidden")
    token = tg.get_telegram_setting("telegram_bot_token")
    if not token or tg.get_telegram_setting("telegram_bot_enabled") != "1":
        return {"ok": True, "skipped": "bot dang tat"}
    update = await request.json()
    try:
        tg.process_update(token, update)
    except Exception as e:  # noqa: BLE001 - luon tra 200 de Telegram khong gui lai lien tuc
        tg.logger.error(f"Telegram webhook loi: {e}", exc_info=True)
    return {"ok": True}


@router.post("/setup-webhook")
def setup_webhook(request: Request, user=Depends(require_role("owner"))):
    token = tg.get_telegram_setting("telegram_bot_token")
    if not token:
        raise HTTPException(status_code=400, detail="Chua nhap token bot Telegram trong Cai dat")
    secret = secrets.token_urlsafe(32)
    tg.set_telegram_setting("telegram_webhook_secret", secret)
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://") and not base.startswith("http://127.0.0.1") and not base.startswith("http://localhost"):
        base = "https://" + base[len("http://"):]
    url = f"{base}/api/telegram/webhook"
    res = tg.send_telegram_api(token, "setWebhook", {
        "url": url, "secret_token": secret, "allowed_updates": ["message", "callback_query"],
        "drop_pending_updates": True,
    })
    return {"webhook_url": url, "telegram": res}


@router.post("/remove-webhook")
def remove_webhook(user=Depends(require_role("owner"))):
    token = tg.get_telegram_setting("telegram_bot_token")
    if not token:
        raise HTTPException(status_code=400, detail="Chua nhap token bot Telegram")
    return {"telegram": tg.send_telegram_api(token, "deleteWebhook", {"drop_pending_updates": False})}
