"""Confirming a password sign-in on a new device by email.

The right password on a browser or phone not seen before doesn't sign in at once: we email
a link (and a 6-digit code, for when the mail is read on another device) and the waiting
app asks every few seconds whether it was used. Once confirmed, the device gets a token that
skips this for `trusted_device_days`. "This wasn't me" in the email ends the attempt.

Only hashes are stored: of the link, the code, the waiting app's secret and the device
tokens. Google sign-in skips this (Google already checks new devices).
"""

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib.parse import quote

import aiosmtplib
import structlog
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.mailer import send_email
from app.core.security import hash_token
from app.models import AuditLog, LoginChallenge, TrustedDevice, User
from app.models.base import utcnow

log = structlog.get_logger()

TTL = timedelta(minutes=15)
COOLDOWN = timedelta(seconds=60)
MAX_SENDS = 5  # emails for one attempt
MAX_TRIES = 5  # wrong codes for one attempt
PER_HOUR = 5  # new attempts per account; stops someone with the password flooding the inbox
KEEP_FOR = timedelta(days=1)  # old attempts are removed after this


@dataclass
class Started:
    challenge_id: uuid.UUID
    wait_token: str
    email_hint: str
    expires_in: int
    resend_after: int


@dataclass
class Outcome:
    # waiting | confirmed | denied | expired | wrong | locked | wait | failed | busy
    status: str
    user_id: uuid.UUID | None = None
    device_label: str | None = None
    tries_left: int = 0
    retry_after: int = 0


def _code_hash(challenge_id: uuid.UUID, code: str) -> str:
    key = get_settings().jwt_signing_key.encode()
    return hmac.new(key, f"login-code:{challenge_id}:{code}".encode(), hashlib.sha256).hexdigest()


def email_hint(email: str) -> str:
    """j•••@example.com: enough to know which inbox to open, not the whole address."""
    name, _, domain = email.partition("@")
    return f"{name[:1]}•••@{domain}" if domain else "your email"


def _ago(now: datetime, then: datetime) -> int:
    return max(1, int((then - now).total_seconds()) + 1)


# ---- trusted devices ---------------------------------------------------------------------

async def is_trusted(db: AsyncSession, user_id: uuid.UUID, raw: str | None,
                     now: datetime | None = None) -> bool:
    if not raw:
        return False
    now = now or utcnow()
    device = await db.scalar(select(TrustedDevice).where(
        TrustedDevice.token_hash == hash_token(raw), TrustedDevice.user_id == user_id))
    if device is None or device.expires_at <= now:
        return False
    device.last_used_at = now
    return True


async def trust(db: AsyncSession, user_id: uuid.UUID, label: str | None,
                now: datetime | None = None) -> str:
    """Remember this device; returns the token it keeps (only the hash is stored)."""
    now = now or utcnow()
    raw = secrets.token_urlsafe(32)
    db.add(TrustedDevice(user_id=user_id, token_hash=hash_token(raw), label=label,
                         created_at=now, last_used_at=now,
                         expires_at=now + timedelta(days=get_settings().trusted_device_days)))
    return raw


async def device_id_for(db: AsyncSession, user_id: uuid.UUID, raw: str | None) -> uuid.UUID | None:
    if not raw:
        return None
    return await db.scalar(select(TrustedDevice.id).where(
        TrustedDevice.token_hash == hash_token(raw), TrustedDevice.user_id == user_id))


async def forget_all(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Every device must confirm again (password change, sign out everywhere). No commit."""
    await db.execute(delete(TrustedDevice).where(TrustedDevice.user_id == user_id))


# ---- the attempt -------------------------------------------------------------------------

def _message(email: str, code: str, link_token: str, device: str | None) -> EmailMessage:
    base = get_settings().web_base_url.rstrip("/")
    link = f"{base}/confirm-sign-in?token={quote(link_token)}"
    msg = EmailMessage()
    msg["To"] = email
    msg["Subject"] = f"Confirm your sign-in: {code}"
    where = f" on {device}" if device else ""
    msg.set_content(
        f"Someone signed in to your Personal AI Agent account{where} with your password.\n\n"
        f"If it was you, open this link to finish signing in:\n{link}\n\n"
        f"Or enter this code in the app: {code}\n\n"
        "Both work for 15 minutes. If it wasn't you, open the link and choose "
        "\"This wasn't me\", then change your password.\n\n— Personal AI Agent"
    )
    return msg


async def _send(email: str, code: str, link_token: str, device: str | None) -> bool:
    try:
        await send_email(_message(email, code, link_token, device))
    except (aiosmtplib.SMTPException, OSError) as exc:
        log.warning("login_confirm_send_failed", error=type(exc).__name__)
        return False
    return True


def _fresh_secrets(challenge_id: uuid.UUID) -> tuple[str, str, str, str]:
    """(link token, its hash, code, its hash)"""
    link = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(1_000_000):06d}"
    return link, hash_token(link), code, _code_hash(challenge_id, code)


async def start(db: AsyncSession, user: User, device_label: str | None,
                now: datetime | None = None) -> Started | None:
    """Email the link and code. None when this account already had too many attempts."""
    now = now or utcnow()
    user_id, email = user.id, user.email
    await db.execute(delete(LoginChallenge).where(LoginChallenge.user_id == user_id,
                                                  LoginChallenge.created_at < now - KEEP_FOR))
    recent = await db.scalar(select(func.count()).select_from(LoginChallenge).where(
        LoginChallenge.user_id == user_id, LoginChallenge.created_at > now - timedelta(hours=1)))
    if (recent or 0) >= PER_HOUR:
        await db.commit()
        return None
    challenge_id = uuid.uuid4()
    wait = secrets.token_urlsafe(32)
    link, link_hash, code, code_hash = _fresh_secrets(challenge_id)
    db.add(LoginChallenge(id=challenge_id, user_id=user_id, link_hash=link_hash,
                          wait_hash=hash_token(wait), code_hash=code_hash,
                          device_label=device_label, created_at=now, sent_at=now,
                          expires_at=now + TTL))
    db.add(AuditLog(owner_user_id=user_id, actor="user", action="auth.sign_in_confirm_sent",
                    details={"device": device_label}))
    await db.commit()
    await _send(email, code, link, device_label)  # a failure is fixed by "Send again"
    return Started(challenge_id, wait, email_hint(email), int(TTL.total_seconds()),
                   int(COOLDOWN.total_seconds()))


async def _by_wait(db: AsyncSession, challenge_id: uuid.UUID,
                   wait_token: str) -> LoginChallenge | None:
    row = await db.scalar(select(LoginChallenge).where(LoginChallenge.id == challenge_id)
                          .with_for_update())
    if row is None or not hmac.compare_digest(row.wait_hash, hash_token(wait_token)):
        return None
    return row


async def _by_link(db: AsyncSession, token: str) -> LoginChallenge | None:
    return await db.scalar(select(LoginChallenge).where(
        LoginChallenge.link_hash == hash_token(token)).with_for_update())


def _state(row: LoginChallenge, now: datetime) -> str:
    if row.denied_at:
        return "denied"
    if row.used_at:
        return "expired"  # already used to sign in: never twice
    if row.confirmed_at:
        return "confirmed"
    if row.expires_at <= now:
        return "expired"
    return "waiting"


async def _finish(db: AsyncSession, row: LoginChallenge, now: datetime) -> Outcome:
    """Spend a confirmed attempt; the caller then starts the session and commits."""
    row.used_at = now
    user = await db.get(User, row.user_id)
    if user is not None and not user.email_verified:
        user.email_verified = True  # the email reached them: the address is proven
        user.unconfirmed_delete_after = None
    return Outcome("confirmed", row.user_id, row.device_label)


async def poll(db: AsyncSession, challenge_id: uuid.UUID, wait_token: str,
               now: datetime | None = None) -> Outcome:
    now = now or utcnow()
    row = await _by_wait(db, challenge_id, wait_token)
    if row is None:
        await db.commit()
        return Outcome("expired")
    state = _state(row, now)
    if state != "confirmed":
        await db.commit()
        return Outcome(state)
    return await _finish(db, row, now)


async def confirm_code(db: AsyncSession, challenge_id: uuid.UUID, wait_token: str, code: str,
                       now: datetime | None = None) -> Outcome:
    now = now or utcnow()
    row = await _by_wait(db, challenge_id, wait_token)
    if row is None:
        await db.commit()
        return Outcome("expired")
    state = _state(row, now)
    if state == "confirmed":
        return await _finish(db, row, now)  # the link was used meanwhile: fine
    if state != "waiting":
        await db.commit()
        return Outcome(state)
    if row.attempts >= MAX_TRIES:
        await db.commit()
        return Outcome("locked")
    if not hmac.compare_digest(row.code_hash, _code_hash(row.id, code.strip())):
        row.attempts += 1
        left = MAX_TRIES - row.attempts
        await db.commit()
        return Outcome("wrong" if left else "locked", tries_left=left)
    row.confirmed_at = now
    return await _finish(db, row, now)


async def resend(db: AsyncSession, challenge_id: uuid.UUID, wait_token: str,
                 now: datetime | None = None) -> Outcome:
    """A new link and code (the old ones stop working)."""
    now = now or utcnow()
    row = await _by_wait(db, challenge_id, wait_token)
    if row is None:
        await db.commit()
        return Outcome("expired")
    state = _state(row, now)
    if state != "waiting":
        await db.commit()
        return Outcome(state)
    if row.sent_at + COOLDOWN > now:
        await db.commit()
        return Outcome("wait", retry_after=_ago(now, row.sent_at + COOLDOWN))
    if row.sends >= MAX_SENDS:
        await db.commit()
        return Outcome("busy")
    user = await db.get(User, row.user_id)
    if user is None:
        await db.commit()
        return Outcome("expired")
    email = user.email
    link, row.link_hash, code, row.code_hash = _fresh_secrets(row.id)
    row.sends += 1
    row.sent_at = now
    row.attempts = 0
    row.expires_at = now + TTL
    label = row.device_label
    await db.commit()
    sent = await _send(email, code, link, label)
    return Outcome("waiting" if sent else "failed",
                   retry_after=int(COOLDOWN.total_seconds()))


@dataclass
class LinkView:
    status: str  # waiting | confirmed | denied | expired
    device_label: str | None = None
    requested_at: datetime | None = None


async def preview(db: AsyncSession, token: str, now: datetime | None = None) -> LinkView:
    """What the emailed link is for, without acting on it (mail scanners open links)."""
    now = now or utcnow()
    row = await db.scalar(select(LoginChallenge).where(
        LoginChallenge.link_hash == hash_token(token)))
    if row is None:
        return LinkView("expired")
    state = _state(row, now)
    if row.used_at and not row.denied_at:
        state = "confirmed"  # it was confirmed and the app has signed in
    return LinkView(state, row.device_label, row.created_at)


async def answer_link(db: AsyncSession, token: str, approve: bool,
                      now: datetime | None = None) -> LinkView:
    now = now or utcnow()
    row = await _by_link(db, token)
    if row is None:
        await db.commit()
        return LinkView("expired")
    state = _state(row, now)
    if state == "waiting":
        if approve:
            row.confirmed_at = now
            state = "confirmed"
        else:
            row.denied_at = now
            state = "denied"
            db.add(AuditLog(owner_user_id=row.user_id, actor="user",
                            action="auth.sign_in_denied", details={"device": row.device_label}))
    elif state == "confirmed" and not approve and row.used_at is None:
        row.denied_at = now  # changed their mind before the app signed in
        state = "denied"
    elif row.used_at and not row.denied_at:
        state = "confirmed"
    view = LinkView(state, row.device_label, row.created_at)
    await db.commit()
    return view
