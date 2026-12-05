"""Roles: every account has "user"; "admin" manages users and roles.

Admin is granted in three ways only:
- the admin CLI:  uv run python -m app.admin grant <email>
- another admin, in the Admin area (audited)
- ADMIN_EMAILS in .env, and only for an account that signs in with Google with that
  (Google-verified) address. A password account never gets admin from the list, even after
  confirming its email with a code: otherwise anyone could register an admin's address first
  and, given time, guess the code.

Nobody can remove the last admin, or their own admin role.
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import AuditLog, OAuthIdentity, Role, User, UserRole
from app.models.base import utcnow

USER = "user"
ADMIN = "admin"


class RoleError(ValueError):
    """The change isn't allowed. The message is safe to show."""


STANDARD = {USER: "Every account. Uses the assistant.", ADMIN: "Manages users and roles."}


async def _role(db: AsyncSession, name: str) -> Role:
    role = await db.scalar(select(Role).where(Role.name == name))
    if role is None and name in STANDARD:
        # Migration 0009 seeds these; a database built another way gets them on first use.
        role = Role(name=name, description=STANDARD[name])
        db.add(role)
        await db.flush()
    if role is None:
        raise RoleError(f"Unknown role: {name}")
    return role


async def names_for(db: AsyncSession, user_id: uuid.UUID) -> list[str]:
    rows = await db.scalars(select(Role.name).join(UserRole, UserRole.role_id == Role.id)
                            .where(UserRole.user_id == user_id).order_by(Role.name))
    return list(rows.all())


async def has_role(db: AsyncSession, user_id: uuid.UUID, name: str) -> bool:
    return name in await names_for(db, user_id)


async def _add(db: AsyncSession, user_id: uuid.UUID, name: str,
               by: uuid.UUID | None) -> bool:
    role = await _role(db, name)
    if await db.get(UserRole, (user_id, role.id)) is not None:
        return False
    db.add(UserRole(user_id=user_id, role_id=role.id, granted_by=by, granted_at=utcnow()))
    return True


async def _admin_email(db: AsyncSession, user: User) -> bool:
    if not (user.email_verified and user.email.lower() in get_settings().admin_emails):
        return False
    google = await db.scalar(select(OAuthIdentity.id).where(
        OAuthIdentity.user_id == user.id, OAuthIdentity.provider == "google").limit(1))
    return google is not None


async def give_default_roles(db: AsyncSession, user: User) -> None:
    """New accounts: "user", plus "admin" for a verified email listed in ADMIN_EMAILS."""
    await _add(db, user.id, USER, None)
    if await _admin_email(db, user):
        await _add(db, user.id, ADMIN, None)


async def sync_on_sign_in(db: AsyncSession, user: User) -> None:
    """Existing accounts: make sure they have "user", and admin if newly listed."""
    await _add(db, user.id, USER, None)
    if await _admin_email(db, user) and await _add(db, user.id, ADMIN, None):
        db.add(AuditLog(owner_user_id=user.id, actor="system", action="role.granted",
                        target=ADMIN, details={"reason": "ADMIN_EMAILS"}))


async def admin_count(db: AsyncSession) -> int:
    return await db.scalar(
        select(func.count()).select_from(UserRole).join(Role, Role.id == UserRole.role_id)
        .join(User, User.id == UserRole.user_id)
        .where(Role.name == ADMIN, User.status == "active")) or 0


async def grant(db: AsyncSession, user: User, name: str, by: uuid.UUID | None) -> bool:
    added = await _add(db, user.id, name, by)
    if added:
        db.add(AuditLog(owner_user_id=user.id, actor=f"user:{by}" if by else "system",
                        action="role.granted", target=name))
    return added


async def revoke(db: AsyncSession, user: User, name: str, by: uuid.UUID | None) -> bool:
    if name == USER:
        raise RoleError("Every account keeps the user role")
    role = await _role(db, name)
    link = await db.get(UserRole, (user.id, role.id))
    if link is None:
        return False
    if name == ADMIN:
        if by == user.id:
            raise RoleError("You can't remove your own admin role")
        if await admin_count(db) <= 1:
            raise RoleError("There must always be at least one admin")
    await db.delete(link)
    db.add(AuditLog(owner_user_id=user.id, actor=f"user:{by}" if by else "system",
                    action="role.revoked", target=name))
    return True
