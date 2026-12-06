from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiosmtplib
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user
from app.auth import passwords, roles, web_cookie
from app.core.database import get_db
from app.core.ratelimit import rate_limit
from app.health import service as health_service
from app.models import AuthSession, OAuthIdentity, Profile
from app.models.base import utcnow
from app.schemas.auth import UserOut
from app.schemas.phase1 import MeUpdate
from app.services import account
from app.services.timeutil import is_valid_zone

router = APIRouter(tags=["me"])


class AccountOut(BaseModel):
    email: str
    created_at: datetime
    sign_in_methods: list[str]  # "google", "password", "dev"
    has_password: bool


class DeleteRequest(BaseModel):
    confirm_email: str = Field(min_length=3, max_length=320)
    password: str | None = Field(default=None, max_length=128)


async def user_out(db: AsyncSession, user) -> UserOut:  # type: ignore[no-untyped-def]
    await db.refresh(user, ["profile"])
    out = UserOut.model_validate(user)
    out.roles = await roles.names_for(db, user.id)
    return out


@router.get("/me", response_model=UserOut)
async def read_me(
    current: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> UserOut:
    return await user_out(db, current.user)


@router.patch("/me", response_model=UserOut)
async def update_me(
    body: MeUpdate,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserOut:
    """The app sends the phone's time zone so 'today' and quiet hours use local time."""
    if body.display_name is not None:
        current.user.display_name = body.display_name
    if body.timezone is not None or body.phone is not None:
        profile = await db.get(Profile, current.user.id)
        if profile is None:
            profile = Profile(user_id=current.user.id)
            db.add(profile)
        if body.timezone is not None:
            if not is_valid_zone(body.timezone):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown time zone")
            if profile.timezone != body.timezone:
                profile.timezone = body.timezone
                # Medicine times are kept in local time: move the doses still to come.
                await health_service.replan_for_zone(db, current.user.id,
                                                     ZoneInfo(body.timezone), utcnow())
        if body.phone is not None:
            profile.phone = body.phone.strip() or None
    await db.commit()
    return await user_out(db, current.user)


@router.get("/me/account", response_model=AccountOut)
async def read_account(current: CurrentUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> AccountOut:
    methods = (await db.scalars(select(OAuthIdentity.provider)
                                .where(OAuthIdentity.user_id == current.user.id))).all()
    return AccountOut(email=current.user.email, created_at=current.user.created_at,
                      sign_in_methods=sorted(set(methods)),
                      has_password=await passwords.has_password(db, current.user.id))


@router.get("/me/export", dependencies=[Depends(rate_limit("export", 5, 3600))])
async def export(current: CurrentUser = Depends(get_current_user),
                 db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Everything Personal AI Agent stores about you, as JSON. Secrets are left out."""
    return await account.export_data(db, current.user)


@router.post("/me/export/email", status_code=status.HTTP_202_ACCEPTED,
             dependencies=[Depends(rate_limit("export_email", 3, 3600))])
async def email_export(current: CurrentUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    if not current.user.email_verified:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "Confirm your email address first, then we can send it there.")
    try:
        await account.email_export(db, current.user)
    except (aiosmtplib.SMTPException, OSError) as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            "Couldn't send the email right now. Try again later.") from exc
    return {"sent_to": current.user.email}


RECENT_SIGN_IN = timedelta(minutes=15)
REAUTH_MESSAGE = "For your safety, sign in again, then delete your account within 15 minutes."


@router.post("/me/delete", status_code=status.HTTP_204_NO_CONTENT,
             dependencies=[Depends(rate_limit("delete_account", 5, 600))])
async def delete_me(body: DeleteRequest, response: Response,
                    current: CurrentUser = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)) -> None:
    """Permanently delete the account and all its data. Revokes Google access first."""
    if body.confirm_email.strip().lower() != current.user.email.lower():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "Type your account email to confirm")
    if await passwords.has_password(db, current.user.id):
        if not body.password or not await passwords.verify_current(db, current.user,
                                                                   body.password):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Password is incorrect")
    else:
        # No password to ask for (Google sign-in): the sign-in itself must be recent, so an
        # access token left on a shared or stolen device can't delete the account.
        signed_in = await db.scalar(select(func.min(AuthSession.created_at)).where(
            AuthSession.family_id == current.session.family_id))
        if signed_in is None or utcnow() - signed_in > RECENT_SIGN_IN:
            raise HTTPException(status.HTTP_403_FORBIDDEN, REAUTH_MESSAGE)
    await account.delete_account(db, current.user)
    web_cookie.clear_refresh(response)
