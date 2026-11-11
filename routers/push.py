"""API thong bao day (Web Push): lay khoa cong khai, dang ky/huy thiet bi, gui thu."""
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from database import get_db
from dependencies import get_current_user
from services import web_push

router = APIRouter(prefix="/api/push", tags=["Push"])


class PushKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscriptionIn(BaseModel):
    endpoint: str
    keys: PushKeys


class PushUnsubscribeIn(BaseModel):
    endpoint: str


@router.get("/public-key")
def push_public_key(user=Depends(get_current_user)):
    conn = get_db()
    try:
        _priv, pub = web_push.get_vapid_keys(conn.cursor())
        conn.commit()
    finally:
        conn.close()
    return {"public_key": pub}


@router.post("/subscribe")
def push_subscribe(sub: PushSubscriptionIn, request: Request, user=Depends(get_current_user)):
    conn = get_db()
    try:
        web_push.save_subscription(conn.cursor(), user["id"], sub.model_dump(),
                                   request.headers.get("user-agent", ""))
        conn.commit()
    except ValueError as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()
    return {"status": "ok"}


@router.post("/unsubscribe")
def push_unsubscribe(req: PushUnsubscribeIn, user=Depends(get_current_user)):
    conn = get_db()
    try:
        n = web_push.delete_subscription(conn.cursor(), req.endpoint)
        conn.commit()
    finally:
        conn.close()
    return {"status": "ok", "removed": n}


@router.post("/test")
async def push_test(user=Depends(get_current_user)):
    stats = await web_push.send_test(user["id"])
    if not stats.get("devices"):
        raise HTTPException(status_code=400, detail="Thiết bị này chưa bật thông báo")
    return {"status": "ok", **stats}
