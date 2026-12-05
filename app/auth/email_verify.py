"""Proving an email address is yours with a 6-digit code.

The code is mailed, kept only as a keyed hash, and never logged. It lasts 15 minutes and five
wrong tries spend it. A new code can be sent once a minute, five times an hour.
Only sending email waits for this: the app works the same before it.
"""

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage

import aiosmtplib
import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.mailer import send_email
from app.models import AuditLog, EmailCode, User
from app.models.base import utcnow

log = structlog.get_logger()

VERIFY = "verify"
CODE_TTL = timedelta(minutes=15)
COOLDOWN = timedelta(seconds=60)
PER_HOUR = 5
MAX_TRIES = 5
# Wrong guesses allowed over all codes together. Past this the address can't be confirmed
# by code any more (an unconfirmed new account is then removed by the clean-up).
LIFETIME_TRIES = 15
UNCONFIRMED_GRACE = timedelta(days=7)


@dataclass
class SendResult:
    status: str  # sent | already | wait | failed | locked
    retry_after: int = 0


@dataclass
class VerifyResult:
    status: str  # verified | already | wrong | expired | locked
    tries_left: int = 0


def _hash(user_id: uuid.UUID, code: str) -> str:
    key = get_settings().jwt_signing_key.encode()
    return hmac.new(key, f"email-code:{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


async def _claim(db: AsyncSession, user_id: uuid.UUID, now: datetime) -> tuple[EmailCode, bool]:
    """This user's code row, locked; created (as already spent) if there was none."""
    created = await db.execute(
        pg_insert(EmailCode)
        .values(id=uuid.uuid4(), user_id=user_id, purpose=VERIFY, code_hash="", expires_at=now,
                attempts=MAX_TRIES, sent_at=now, sends_this_hour=0, hour_started_at=now)
        .on_conflict_do_nothing(constraint="uq_email_codes_user_purpose")
        .returning(EmailCode.id)
    )
    is_new = created.scalar_one_or_none() is not None
    row = (await db.scalars(
        select(EmailCode)
        .where(EmailCode.user_id == user_id, EmailCode.purpose == VERIFY)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).one()
    return row, is_new


async def send_code(db: AsyncSession, user: User, now: datetime | None = None) -> SendResult:
    now = now or utcnow()
    if user.email_verified:
        return SendResult("already")
    user_id, email = user.id, user.email
    row, is_new = await _claim(db, user_id, now)
    if row.failed_total >= LIFETIME_TRIES:
        await db.commit()  # releases the lock; a rollback would expire `user`
        return SendResult("locked")
    if not is_new:
        wait = row.sent_at + COOLDOWN - now
        if wait > timedelta(0):
            await db.commit()  # releases the lock; a rollback would expire `user`
            return SendResult("wait", max(1, int(wait.total_seconds()) + 1))
        if now - row.hour_started_at >= timedelta(hours=1):
            row.hour_started_at, row.sends_this_hour = now, 0
        if row.sends_this_hour >= PER_HOUR:
            await db.commit()  # releases the lock; a rollback would expire `user`
            left = row.hour_started_at + timedelta(hours=1) - now
            return SendResult("wait", max(1, int(left.total_seconds()) + 1))
    code = _new_code()
    row.code_hash = _hash(user_id, code)
    row.expires_at = now + CODE_TTL
    row.attempts = 0
    row.sent_at = now
    row.sends_this_hour += 1
    await db.commit()  # the cooldown counts even if the mail server then fails

    msg = EmailMessage()
    msg["To"] = email
    msg["Subject"] = f"{code} is your Personal AI Agent code"
    msg.set_content(
        f"Your code is {code}\n\n"
        "Enter it in the app to confirm this is your email address. It works for 15 minutes.\n"
        "If you didn't sign up, you can ignore this email.\n\n— Personal AI Agent"
    )
    try:
        await send_email(msg)
    except (aiosmtplib.SMTPException, OSError) as exc:
        log.warning("verify_email_send_failed", error=type(exc).__name__)
        return SendResult("failed", int(COOLDOWN.total_seconds()))
    if user.password_hash and user.unconfirmed_delete_after is None:
        # The week to confirm starts once a code has really gone out, so a mail outage
        # never costs anyone their account.
        user.unconfirmed_delete_after = now + UNCONFIRMED_GRACE
        await db.commit()
    return SendResult("sent", int(COOLDOWN.total_seconds()))


async def verify(db: AsyncSession, user: User, code: str,
                 now: datetime | None = None) -> VerifyResult:
    now = now or utcnow()
    if user.email_verified:
        return VerifyResult("already")
    user_id = user.id
    row = (await db.scalars(
        select(EmailCode)
        .where(EmailCode.user_id == user_id, EmailCode.purpose == VERIFY)
        .with_for_update()
    )).one_or_none()
    if row is None or not row.code_hash or row.expires_at <= now:
        await db.commit()  # releases the lock; a rollback would expire `user`
        return VerifyResult("expired")
    if row.attempts >= MAX_TRIES or row.failed_total >= LIFETIME_TRIES:
        await db.commit()  # releases the lock; a rollback would expire `user`
        return VerifyResult("locked")
    if not hmac.compare_digest(row.code_hash, _hash(user_id, code.strip())):
        row.attempts += 1
        row.failed_total += 1
        left = 0 if row.failed_total >= LIFETIME_TRIES else MAX_TRIES - row.attempts
        await db.commit()
        return VerifyResult("wrong" if left else "locked", left)

    await db.delete(row)
    user.email_verified = True
    user.unconfirmed_delete_after = None
    db.add(AuditLog(owner_user_id=user_id, actor="user", action="email.verified",
                    target=None, details={}))
    # No admin from ADMIN_EMAILS here: a 6-digit code is too weak a proof for that. The list
    # applies to Google sign-in only (see roles).
    await db.commit()
    return VerifyResult("verified")
