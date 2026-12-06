import hmac
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    CurrentUser,
    get_current_user,
    reject_nulls_for_required,
    user_rate_limit,
)
from app.core.config import get_settings
from app.core.database import get_db
from app.core.ratelimit import rate_limit
from app.models import (
    AuditLog,
    Device,
    Notification,
    NotificationPreference,
    WebPushSubscription,
)
from app.models.base import utcnow
from app.notifications import channels as channel_registry
from app.notifications import whatsapp
from app.notifications.service import deliver, get_preferences, notify
from app.schemas.phase1 import (
    DeviceRegister,
    NotificationOut,
    PreferencesOut,
    PreferencesUpdate,
    WhatsAppStart,
    WhatsAppVerify,
)


def _prefs_out(prefs: NotificationPreference) -> PreferencesOut:
    out = PreferencesOut.model_validate(prefs)
    out.whatsapp_available = whatsapp.is_configured()
    out.whatsapp_verified = prefs.whatsapp_verified_at is not None
    out.whatsapp_number = whatsapp.mask(prefs.whatsapp_phone) if out.whatsapp_verified else None
    return out


router = APIRouter(tags=["notifications"])


@router.get("/notifications", response_model=list[NotificationOut])
async def history(
    current: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> list[NotificationOut]:
    rows = (await db.scalars(
        select(Notification).where(Notification.owner_user_id == current.user.id)
        .order_by(Notification.created_at.desc()).limit(200)  # the app pages through these
    )).all()
    return [NotificationOut.model_validate(n) for n in rows]


@router.get("/notifications/preferences", response_model=PreferencesOut)
async def read_preferences(
    current: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> PreferencesOut:
    prefs = await get_preferences(db, current.user.id)
    await db.commit()
    return _prefs_out(prefs)


@router.put("/notifications/preferences", response_model=PreferencesOut)
async def update_preferences(
    body: PreferencesUpdate,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PreferencesOut:
    prefs = await get_preferences(db, current.user.id)
    changes = body.model_dump(exclude_unset=True)
    reject_nulls_for_required(NotificationPreference, changes)
    if changes.get("whatsapp_enabled") and prefs.whatsapp_verified_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Verify your WhatsApp number first")
    for field, value in changes.items():
        setattr(prefs, field, value)
    await db.commit()
    return _prefs_out(prefs)


@router.post("/notifications/whatsapp/start", status_code=status.HTTP_202_ACCEPTED,
             dependencies=[Depends(rate_limit("whatsapp_start", 5, 600)),
                           # Each code is a paid message to a number the user typed.
                           Depends(user_rate_limit("whatsapp_start_day", 8, 86400))])
async def whatsapp_start(
    body: WhatsAppStart,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Send a 6-digit code to the number on WhatsApp. Nothing else is sent until verified."""
    if not whatsapp.is_configured():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "WhatsApp isn't set up on this server yet")
    try:
        phone = whatsapp.normalise(body.phone)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    prefs = await get_preferences(db, current.user.id)
    now = utcnow()
    last_sent = (prefs.whatsapp_code_expires_at - whatsapp.CODE_TTL
                 if prefs.whatsapp_code_expires_at else None)
    if last_sent and last_sent > now - timedelta(seconds=30):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "Wait 30 seconds before asking again")
    code, code_hash = whatsapp.new_code(current.user.id)
    try:
        await whatsapp.send_template(phone, get_settings().whatsapp_template_code, code)
    except whatsapp.WhatsAppError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    prefs.whatsapp_phone = phone
    prefs.whatsapp_verified_at = None
    prefs.whatsapp_enabled = False
    prefs.whatsapp_code_hash = code_hash
    prefs.whatsapp_code_expires_at = whatsapp.code_expiry(now)
    prefs.whatsapp_code_attempts = 0
    await db.commit()
    return {"sent_to": whatsapp.mask(phone) or ""}


@router.post("/notifications/whatsapp/verify", response_model=PreferencesOut,
             dependencies=[Depends(rate_limit("whatsapp_verify", 10, 600))])
async def whatsapp_verify(
    body: WhatsAppVerify,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PreferencesOut:
    prefs = await get_preferences(db, current.user.id)
    now = utcnow()
    if (not prefs.whatsapp_code_hash or not prefs.whatsapp_code_expires_at
            or prefs.whatsapp_code_expires_at <= now
            or prefs.whatsapp_code_attempts >= whatsapp.MAX_CODE_ATTEMPTS):
        raise HTTPException(status.HTTP_410_GONE, "That code expired. Ask for a new one.")
    if not hmac.compare_digest(whatsapp.code_hash(current.user.id, body.code),
                               prefs.whatsapp_code_hash):
        prefs.whatsapp_code_attempts += 1
        await db.commit()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That code isn't right")
    prefs.whatsapp_verified_at = now
    prefs.whatsapp_enabled = True
    prefs.whatsapp_code_hash = None
    prefs.whatsapp_code_expires_at = None
    db.add(AuditLog(owner_user_id=current.user.id, actor="user", action="whatsapp.opted_in"))
    await db.commit()
    return _prefs_out(prefs)


@router.delete("/notifications/whatsapp", response_model=PreferencesOut)
async def whatsapp_stop(
    current: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> PreferencesOut:
    """Opt out: forget the number and stop all WhatsApp messages."""
    prefs = await get_preferences(db, current.user.id)
    prefs.whatsapp_phone = None
    prefs.whatsapp_verified_at = None
    prefs.whatsapp_enabled = False
    prefs.whatsapp_code_hash = None
    prefs.whatsapp_code_expires_at = None
    db.add(AuditLog(owner_user_id=current.user.id, actor="user", action="whatsapp.opted_out"))
    await db.commit()
    return _prefs_out(prefs)


@router.post("/notifications/test", response_model=NotificationOut,
             dependencies=[Depends(rate_limit("test_alert", 10, 600)),
                           Depends(user_rate_limit("test_alert_user", 5, 600)),
                           Depends(user_rate_limit("test_alert_day", 20, 86400))])
async def send_test(
    current: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> NotificationOut:
    """Send a test alert now on the user's task channels, ignoring quiet hours."""
    now = utcnow()
    n = await notify(db, current.user.id, "task", "Test alert from Personal AI Agent",
                     "If you can read this, this channel works.", now, urgent=True)
    if n.status == "pending":
        await deliver(db, n, now)
    await db.commit()
    return NotificationOut.model_validate(n)


@router.post("/devices", status_code=status.HTTP_204_NO_CONTENT)
async def register_device(
    body: DeviceRegister,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    device = await db.scalar(select(Device).where(Device.expo_push_token == body.expo_push_token))
    if device is None:
        db.add(Device(owner_user_id=current.user.id, expo_push_token=body.expo_push_token,
                      platform=body.platform))
    else:
        # The same phone signed in as someone else: the token now belongs to this user.
        device.owner_user_id = current.user.id
        device.platform = body.platform
        device.last_seen_at = utcnow()
    await db.commit()


@router.delete("/devices", status_code=status.HTTP_204_NO_CONTENT)
async def unregister_device(
    body: DeviceRegister,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    await db.execute(delete(Device).where(Device.owner_user_id == current.user.id,
                                          Device.expo_push_token == body.expo_push_token))
    await db.commit()


# ---------- Web push (browser notifications) ----------

class WebPushKeys(BaseModel):
    p256dh: str = Field(min_length=20, max_length=200)
    auth: str = Field(min_length=8, max_length=100)


class WebPushSubscribe(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000, pattern=r"^https://")
    keys: WebPushKeys

    @field_validator("endpoint")
    @classmethod
    def _a_real_push_service(cls, v: str) -> str:
        if not channel_registry.is_push_service(v):
            raise ValueError("Not a browser push service address")
        return v


class WebPushUnsubscribe(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000)


class WebPushConfig(BaseModel):
    enabled: bool
    public_key: str | None


@router.get("/notifications/webpush/key", response_model=WebPushConfig)
async def web_push_key(_: CurrentUser = Depends(get_current_user)) -> WebPushConfig:
    """The server's public key, which the browser needs to subscribe."""
    s = get_settings()
    on = bool(s.vapid_public_key and s.vapid_private_key)
    return WebPushConfig(enabled=on, public_key=s.vapid_public_key if on else None)


@router.post("/notifications/webpush/subscribe", status_code=status.HTTP_204_NO_CONTENT)
async def web_push_subscribe(
    body: WebPushSubscribe,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    s = get_settings()
    if not (s.vapid_public_key and s.vapid_private_key):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "Browser notifications aren't set up on this server")
    agent = (request.headers.get("user-agent") or "")[:300] or None
    sub = await db.scalar(select(WebPushSubscription)
                          .where(WebPushSubscription.endpoint == body.endpoint))
    if sub is None:
        db.add(WebPushSubscription(owner_user_id=current.user.id, endpoint=body.endpoint,
                                   p256dh=body.keys.p256dh, auth=body.keys.auth,
                                   user_agent=agent))
    else:
        # Same browser, possibly a different account now: it belongs to whoever signed in.
        sub.owner_user_id = current.user.id
        sub.p256dh, sub.auth, sub.user_agent = body.keys.p256dh, body.keys.auth, agent
        sub.last_seen_at = utcnow()
    await db.commit()


@router.post("/notifications/webpush/unsubscribe", status_code=status.HTTP_204_NO_CONTENT)
async def web_push_unsubscribe(
    body: WebPushUnsubscribe,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    await db.execute(delete(WebPushSubscription).where(
        WebPushSubscription.owner_user_id == current.user.id,
        WebPushSubscription.endpoint == body.endpoint))
    await db.commit()
