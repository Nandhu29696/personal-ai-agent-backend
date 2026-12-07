import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import ratelimit
from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import TokenError, decode_access_token
from app.models import AuthSession, User

_bearer = HTTPBearer(auto_error=False)

_UNAUTHORIZED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Sign in to continue",
    headers={"WWW-Authenticate": "Bearer"},
)


@dataclass
class CurrentUser:
    user: User
    session: AuthSession


MFA_SETUP_OPEN = ("/api/v1/auth/",)  # what a person who must set up two-step can still reach
MFA_SETUP_EXACT = {"/api/v1/me"}


async def get_current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: AsyncSession = Depends(get_db),
) -> CurrentUser:
    if creds is None:
        raise _UNAUTHORIZED
    try:
        claims = decode_access_token(creds.credentials)
        user_id = uuid.UUID(claims["sub"])
        session_id = uuid.UUID(claims["sid"])
    except (TokenError, ValueError, KeyError):
        raise _UNAUTHORIZED from None

    session = await db.get(AuthSession, session_id)
    # A revoked session ends access immediately, not only at access-token expiry.
    if session is None or session.revoked_at is not None or session.user_id != user_id:
        raise _UNAUTHORIZED
    user = await db.get(User, user_id)
    if user is None or user.status != "active":
        raise _UNAUTHORIZED
    if user.mfa_required and not user.mfa_enabled:
        path = request.url.path
        if path not in MFA_SETUP_EXACT and not path.startswith(MFA_SETUP_OPEN):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "Set up two-step sign-in to continue",
                                headers={"X-Auth-Step": "mfa_setup"})
    return CurrentUser(user=user, session=session)


async def get_current_user_optional(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: AsyncSession = Depends(get_db),
) -> CurrentUser | None:
    """The signed-in user, or None when the access token is missing or no longer valid."""
    try:
        return await get_current_user(request, creds, db)
    except HTTPException:
        return None


def require_role(name: str):  # type: ignore[no-untyped-def]
    """Dependency: the signed-in user must have this role. Checked on the server, always."""
    from app.auth import roles

    async def dependency(current: CurrentUser = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> CurrentUser:
        if not await roles.has_role(db, current.user.id, name):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You don't have access to this")
        return current

    return dependency


def reject_nulls_for_required(model: type, changes: dict[str, Any]) -> None:
    """A PATCH/PUT sending null for a column that can't be empty gets a 422, not a 500."""
    columns = model.__table__.c  # type: ignore[attr-defined]
    bad = [f for f, v in changes.items() if v is None and f in columns and not columns[f].nullable]
    if bad:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"{', '.join(bad)} can't be empty")


def user_rate_limit(bucket: str, limit: int, window_seconds: int,
                    overall: int | None = None):  # type: ignore[no-untyped-def]
    """Dependency: at most `limit` calls per user per window (and `overall` for everyone
    together, for work that costs the same whoever asks, like refreshing every feed)."""

    async def dependency(current: CurrentUser = Depends(get_current_user)) -> None:
        if not get_settings().rate_limit_enabled:
            return
        retry = ratelimit.check(bucket, str(current.user.id), limit, window_seconds)
        if retry is None and overall is not None:
            retry = ratelimit.check(bucket, "*everyone*", overall, window_seconds)
        if retry is not None:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                                "You're doing that a lot. Try again shortly.",
                                headers={"Retry-After": str(retry)})

    return dependency
