"""Personal AI Agent sessions: short-lived access JWTs plus rotating, hashed refresh tokens."""

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import roles
from app.auth.errors import AuthError
from app.core.config import get_settings
from app.core.security import create_access_token, hash_token, new_refresh_token
from app.models import AuditLog, AuthSession, OAuthIdentity, Profile, User
from app.models.base import utcnow


@dataclass
class IssuedTokens:
    access_token: str
    refresh_token: str
    expires_in: int
    user: User


async def upsert_user_for_identity(
    db: AsyncSession,
    *,
    provider: str,
    subject: str,
    email: str,
    email_verified: bool,
    display_name: str | None,
    avatar_url: str | None,
) -> User:
    """Find the user linked to (provider, subject) or create one. Never matches on email alone."""
    identity = await db.scalar(
        select(OAuthIdentity).where(
            OAuthIdentity.provider == provider, OAuthIdentity.provider_subject == subject
        )
    )
    now = utcnow()
    if identity:
        user = await db.get_one(User, identity.user_id)
        identity.last_used_at = now
        identity.email_at_provider = email
    else:
        user = User(
            email=email,
            email_verified=email_verified,
            display_name=display_name,
            avatar_url=avatar_url,
        )
        db.add(user)
        await db.flush()
        db.add(Profile(user_id=user.id))
        db.add(
            OAuthIdentity(
                user_id=user.id,
                provider=provider,
                provider_subject=subject,
                email_at_provider=email,
                last_used_at=now,
            )
        )
        db.add(AuditLog(owner_user_id=user.id, actor="system", action="user.created",
                        details={"provider": provider}))
        await roles.give_default_roles(db, user)
    user.last_login_at = now
    await db.flush()
    await db.refresh(user, ["profile"])
    return user


async def _new_session(
    db: AsyncSession, user: User, family_id: uuid.UUID, device_label: str | None
) -> IssuedTokens:
    raw = new_refresh_token()
    session = AuthSession(
        user_id=user.id,
        family_id=family_id,
        refresh_token_hash=hash_token(raw),
        device_label=device_label,
        expires_at=utcnow() + timedelta(days=get_settings().refresh_token_ttl_days),
    )
    db.add(session)
    await db.flush()
    access, expires_in = create_access_token(user.id, session.id)
    return IssuedTokens(access, raw, expires_in, user)


async def start_session(db: AsyncSession, user: User, device_label: str | None) -> IssuedTokens:
    if user.status != "active":
        raise AuthError("This account is disabled. Contact an administrator.")
    await roles.sync_on_sign_in(db, user)
    tokens = await _new_session(db, user, uuid.uuid4(), device_label)
    db.add(AuditLog(owner_user_id=user.id, actor="user", action="auth.sign_in",
                    details={"device": device_label}))
    await db.commit()
    return tokens


# Two tabs refreshing with the same token at once is normal; reuse after this is theft.
CONCURRENT_REFRESH = timedelta(seconds=10)
# Inside that window, sign-ins one old token may turn into: the first refresh and one
# overlapping tab. More is not two tabs: a copied token is being replayed.
MAX_FROM_ONE_TOKEN = 2


async def rotate_session(db: AsyncSession, raw_refresh: str) -> IssuedTokens:
    # Locked, so two refreshes with one token are decided one after the other: the second
    # always sees that the first rotated it.
    current = await db.scalar(
        select(AuthSession).where(AuthSession.refresh_token_hash == hash_token(raw_refresh))
        .with_for_update()
    )
    if current is None:
        raise AuthError("Session not found")

    now = utcnow()
    just_rotated = (current.rotated_at is not None and current.revoked_at is None
                    and now - current.rotated_at < CONCURRENT_REFRESH)
    if just_rotated:
        issued = await db.scalar(select(func.count()).select_from(AuthSession).where(
            AuthSession.family_id == current.family_id,
            AuthSession.created_at >= current.rotated_at))
        just_rotated = (issued or 0) < MAX_FROM_ONE_TOKEN
    if not just_rotated and (current.rotated_at is not None or current.revoked_at is not None):
        # A refresh token was used twice: assume theft and end the whole family.
        await revoke_family(db, current.family_id)
        db.add(AuditLog(owner_user_id=current.user_id, actor="system",
                        action="auth.refresh_reuse_detected"))
        await db.commit()
        raise AuthError("Session is no longer valid. Please sign in again.")
    if current.expires_at <= now:
        raise AuthError("Session expired. Please sign in again.")

    user = await db.get_one(User, current.user_id)
    if user.status != "active":
        raise AuthError("This account is disabled. Contact an administrator.")
    current.rotated_at = current.rotated_at or now
    await db.refresh(user, ["profile"])
    tokens = await _new_session(db, user, current.family_id, current.device_label)
    await db.commit()
    return tokens


async def revoke_family(db: AsyncSession, family_id: uuid.UUID) -> None:
    await db.execute(
        update(AuthSession)
        .where(AuthSession.family_id == family_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )


async def revoke_session(db: AsyncSession, session: AuthSession) -> None:
    await revoke_family(db, session.family_id)
    db.add(AuditLog(owner_user_id=session.user_id, actor="user", action="auth.sign_out"))
    await db.commit()


async def revoke_by_refresh(db: AsyncSession, raw_refresh: str) -> bool:
    """Sign out with only the refresh token (the access token may have expired while the app
    sat idle). Ends that sign-in's whole family. False if the token matches nothing."""
    session = await db.scalar(
        select(AuthSession).where(AuthSession.refresh_token_hash == hash_token(raw_refresh)))
    if session is None:
        return False
    await revoke_session(db, session)
    return True


async def revoke_all_sessions(db: AsyncSession, user_id: uuid.UUID) -> None:
    await db.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    db.add(AuditLog(owner_user_id=user_id, actor="user", action="auth.sign_out_all"))
    await db.commit()
