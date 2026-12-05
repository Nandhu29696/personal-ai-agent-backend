"""Worker job: delete personal data nobody needs any more.

Notifications hold email senders and subjects, medicine names and brief text; expired OAuth
states hold a PKCE verifier; expired sign-in sessions and old audit entries hold device
labels. Conversations, usage and request logs are pruned by their own jobs.

New password accounts whose email was never confirmed go a week after their first code was
emailed, if they haven't been used in that week: they may have been made with someone else's
address. Accounts from before email verification existed have no deadline and are never
removed; nor are admins.
"""

from datetime import datetime, timedelta

import structlog
from sqlalchemy import delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import roles
from app.core.config import get_settings
from app.models import (
    AuditLog,
    AuthSession,
    EmailCode,
    Notification,
    OAuthState,
    Role,
    User,
    UserRole,
)

log = structlog.get_logger()

EVERY = timedelta(hours=6)  # cleanup, not urgent: no need to scan the tables every tick
UNCONFIRMED_DAYS = 7
_last_run: list[datetime] = []


async def prune(db: AsyncSession, now: datetime) -> int:
    if _last_run and now - _last_run[0] < EVERY:
        return 0
    _last_run[:] = [now]
    s = get_settings()
    removed = 0
    for stmt in (
        # Delivered or given up on; pending ones are still on their way.
        delete(Notification).where(
            Notification.status != "pending",
            Notification.created_at < now - timedelta(days=s.notification_retention_days)),
        delete(OAuthState).where(OAuthState.expires_at < now - timedelta(hours=1)),
        # An expired refresh token can't be used; a day's grace keeps reuse detection for
        # one that has only just run out.
        delete(AuthSession).where(AuthSession.expires_at < now - timedelta(days=1)),
        delete(AuditLog).where(
            AuditLog.created_at < now - timedelta(days=s.audit_retention_days)),
        delete(EmailCode).where(EmailCode.expires_at < now - timedelta(days=1)),
    ):
        res = await db.execute(stmt.execution_options(synchronize_session=False))
        removed += res.rowcount or 0  # type: ignore[attr-defined]
    await db.commit()
    return removed + await _unconfirmed_accounts(db, now)


async def _unconfirmed_accounts(db: AsyncSession, now: datetime) -> int:
    from app.services import account  # account imports a lot; keep this module light

    is_admin = exists().where(UserRole.user_id == User.id, UserRole.role_id == Role.id,
                              Role.name == roles.ADMIN)
    ids = list((await db.scalars(
        select(User.id).where(
            User.email_verified.is_(False),
            User.password_hash.is_not(None),
            User.unconfirmed_delete_after.is_not(None),
            User.unconfirmed_delete_after < now,
            or_(User.last_login_at.is_(None),
                User.last_login_at < now - timedelta(days=UNCONFIRMED_DAYS)),
            ~is_admin,
        ).limit(200)
    )).all())
    removed = 0
    for user_id in ids:
        try:
            user = await db.get(User, user_id)
            if user is not None:
                await account.delete_account(db, user)
                removed += 1
        except Exception as exc:  # noqa: BLE001 - one account mustn't stop the rest
            await db.rollback()
            log.warning("unconfirmed_delete_failed", user_id=str(user_id),
                        error=type(exc).__name__)
    if removed:
        log.info("unconfirmed_accounts_deleted", count=removed)
    return removed
