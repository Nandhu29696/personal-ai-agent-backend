"""Email + password accounts (Argon2id), alongside Google sign-in.

- Login errors are identical for "no such email" and "wrong password", and an unknown
  email still pays for one hash, so responses don't reveal who has an account.
- 5 failed attempts lock the account for 15 minutes.
- Passwords live on the users table (password_hash, empty for Google-only accounts).
- Registering an email that already belongs to an account is refused, not merged, so
  nobody can pre-register someone else's email and later take over their Google account.
"""

import re
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import roles
from app.auth.errors import AuthError
from app.models import AuditLog, OAuthIdentity, Profile, User
from app.models.base import utcnow

_hasher = PasswordHasher()  # Argon2id with the library's current recommended parameters
_DUMMY_HASH = _hasher.hash("not-a-real-password-used-for-timing")

MAX_FAILED = 5
LOCK_FOR = timedelta(minutes=15)
LOGIN_FAILED = "Email or password is incorrect"

_COMMON = {
    "password", "password1", "password123", "123456789", "1234567890", "qwertyuiop",
    "iloveyou", "letmein123", "welcome123", "abc123456", "qwerty123", "11111111",
}


class PasswordPolicyError(ValueError):
    pass


def check_policy(password: str, email: str) -> None:
    if len(password) < 10:
        raise PasswordPolicyError("Use at least 10 characters")
    if len(password) > 128:
        raise PasswordPolicyError("Use at most 128 characters")
    lowered = password.lower()
    if lowered in _COMMON or len(set(lowered)) < 4:
        raise PasswordPolicyError("That password is too easy to guess")
    if lowered == email.lower() or lowered == email.split("@")[0].lower():
        raise PasswordPolicyError("Don't use your email as your password")
    if not re.search(r"[A-Za-z]", password) or not re.search(r"[^A-Za-z]", password):
        raise PasswordPolicyError("Mix letters with numbers or symbols")


async def _hash(password: str) -> str:
    return await run_in_threadpool(_hasher.hash, password)


async def _verify(stored: str, password: str) -> bool:
    try:
        return await run_in_threadpool(_hasher.verify, stored, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


async def register(db: AsyncSession, email: str, password: str, display_name: str) -> User:
    email = email.strip()
    check_policy(password, email)
    taken = await db.scalar(select(User.id).where(func.lower(User.email) == email.lower()))
    if taken:
        raise AuthError("An account with this email already exists. Sign in instead.")
    now = utcnow()
    user = User(email=email, email_verified=False, display_name=display_name.strip() or None,
                last_login_at=now, password_hash=await _hash(password), password_changed_at=now)
    db.add(user)
    await db.flush()
    db.add(Profile(user_id=user.id))
    db.add(OAuthIdentity(user_id=user.id, provider="password",
                         provider_subject=email.lower(), email_at_provider=email,
                         last_used_at=now))
    await roles.give_default_roles(db, user)
    db.add(AuditLog(owner_user_id=user.id, actor="user", action="user.registered",
                    details={"provider": "password"}))
    await db.flush()
    await db.refresh(user, ["profile"])
    return user


LOCKED = "Too many attempts. Try again in a few minutes."


async def authenticate(db: AsyncSession, email: str, password: str) -> User:
    now = utcnow()
    identity = await db.scalar(select(OAuthIdentity).where(
        OAuthIdentity.provider == "password",
        OAuthIdentity.provider_subject == email.strip().lower()))
    user = await db.get(User, identity.user_id) if identity else None
    if user is None or user.password_hash is None:
        await _verify(_DUMMY_HASH, password)  # same cost as a real check
        raise AuthError(LOGIN_FAILED)
    locked = bool(user.locked_until and user.locked_until > now)
    correct = await _verify(user.password_hash, password)  # always, so timing says nothing
    if locked:
        # Only someone with the right password learns the account is locked; to anyone
        # else it looks like any other failed sign-in (no hint that the account exists).
        raise AuthError(LOCKED if correct else LOGIN_FAILED)

    if not correct:
        user.failed_login_attempts += 1
        if user.failed_login_attempts >= MAX_FAILED:
            user.locked_until = now + LOCK_FOR
            user.failed_login_attempts = 0
            db.add(AuditLog(owner_user_id=user.id, actor="system",
                            action="auth.password_locked"))
        await db.commit()
        raise AuthError(LOGIN_FAILED)

    user.failed_login_attempts = 0
    user.locked_until = None
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = await _hash(password)
    if user.status != "active":
        raise AuthError(LOGIN_FAILED)
    identity.last_used_at = now
    user.last_login_at = now
    await db.flush()
    await db.refresh(user, ["profile"])
    return user


async def set_password(db: AsyncSession, user: User, new: str) -> None:
    """Set a password (policy-checked) without the current one: admin CLI and new accounts."""
    check_policy(new, user.email)
    user.password_hash = await _hash(new)
    user.password_changed_at = utcnow()
    user.failed_login_attempts = 0
    user.locked_until = None


async def change_password(db: AsyncSession, user: User, current: str, new: str) -> None:
    if user.password_hash is None or not await _verify(user.password_hash, current):
        raise AuthError("Current password is incorrect")
    await set_password(db, user, new)
    db.add(AuditLog(owner_user_id=user.id, actor="user", action="auth.password_changed"))


async def has_password(db: AsyncSession, user_id) -> bool:  # type: ignore[no-untyped-def]
    user = await db.get(User, user_id)
    return bool(user and user.password_hash)


async def verify_current(db: AsyncSession, user: User, password: str) -> bool:
    if user.password_hash is None:
        await _verify(_DUMMY_HASH, password)
        return False
    return await _verify(user.password_hash, password)
