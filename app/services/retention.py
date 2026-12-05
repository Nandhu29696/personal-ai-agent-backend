"""Worker job: delete personal data nobody needs any more.

Notifications hold email senders and subjects, medicine names and brief text; expired OAuth
states hold a PKCE verifier; expired sign-in sessions and old audit entries hold device
labels. Conversations, usage and request logs are pruned by their own jobs.
"""

from datetime import datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import AuditLog, AuthSession, Notification, OAuthState

EVERY = timedelta(hours=6)  # cleanup, not urgent: no need to scan the tables every tick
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
    ):
        res = await db.execute(stmt.execution_options(synchronize_session=False))
        removed += res.rowcount or 0  # type: ignore[attr-defined]
    await db.commit()
    return removed
