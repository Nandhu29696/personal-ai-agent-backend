"""Admin: server settings that can change without editing .env or restarting."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, require_role
from app.auth import roles
from app.core.database import get_db
from app.models import AuditLog
from app.services import runtime_settings as runtime

router = APIRouter(prefix="/admin/settings", tags=["admin"])
admin_only = require_role(roles.ADMIN)


class SettingOut(BaseModel):
    key: str
    env_name: str
    label: str
    help: str
    unit: str
    min: int
    max: int
    value: int
    default: int  # the .env value
    overridden: bool
    updated_at: datetime | None


class GroupOut(BaseModel):
    key: str
    title: str
    settings: list[SettingOut]


class SettingsIn(BaseModel):
    values: dict[str, Any]


async def _fresh(db: AsyncSession) -> list[GroupOut]:
    await runtime.load(db)  # what's saved now, applied in this process at once
    return [GroupOut.model_validate(g) for g in runtime.listing()]


def _audit(db: AsyncSession, current: CurrentUser, key: str, old: Any, new: Any) -> None:
    db.add(AuditLog(owner_user_id=current.user.id, actor=f"user:{current.user.id}",
                    action="admin.setting_changed", target=key,
                    details={"from": old, "to": new}))


@router.get("", response_model=list[GroupOut])
async def read_settings(_: CurrentUser = Depends(admin_only),
                        db: AsyncSession = Depends(get_db)) -> list[GroupOut]:
    return await _fresh(db)


@router.put("", response_model=list[GroupOut])
async def change_settings(body: SettingsIn, current: CurrentUser = Depends(admin_only),
                          db: AsyncSession = Depends(get_db)) -> list[GroupOut]:
    """Save several values at once. If any is invalid, nothing is saved."""
    try:
        changed = await runtime.save(db, body.values, current.user.id)
    except runtime.InvalidSetting as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    for key, (old, new) in changed.items():
        _audit(db, current, key, old, new)
    await db.commit()
    return await _fresh(db)


@router.delete("/{key}", response_model=list[GroupOut])
async def reset_setting(key: str, current: CurrentUser = Depends(admin_only),
                        db: AsyncSession = Depends(get_db)) -> list[GroupOut]:
    """Back to the .env value."""
    try:
        change = await runtime.forget(db, key)
    except runtime.InvalidSetting as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if change is not None:
        _audit(db, current, key, *change)
    await db.commit()
    return await _fresh(db)
