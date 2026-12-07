"""Announcements: admins write them, everyone signed in reads the ones still running."""

import uuid
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user, require_role
from app.auth import roles
from app.core.database import get_db
from app.models import Announcement, AuditLog
from app.models.base import utcnow

router = APIRouter(tags=["announcements"])
admin_only = require_role(roles.ADMIN)

MAX_RUNNING_DAYS = 90


class AnnouncementOut(BaseModel):
    id: uuid.UUID
    title: str
    message: str
    level: str
    created_at: datetime
    expires_at: datetime | None

    model_config = {"from_attributes": True}


class AnnouncementIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    message: str = Field(min_length=1, max_length=1000)
    level: Literal["info", "warning"] = "info"
    days: int = Field(7, ge=1, le=MAX_RUNNING_DAYS)  # how long it keeps being shown


@router.get("/announcements", response_model=list[AnnouncementOut])
async def active(current: CurrentUser = Depends(get_current_user),
                 db: AsyncSession = Depends(get_db)) -> list[Announcement]:
    """Announcements still running, newest first. The app remembers which were already shown."""
    now = utcnow()
    rows = await db.scalars(
        select(Announcement)
        .where(or_(Announcement.expires_at.is_(None), Announcement.expires_at > now))
        .order_by(Announcement.created_at.desc()).limit(20))
    return list(rows.all())


@router.get("/admin/announcements", response_model=list[AnnouncementOut])
async def all_announcements(_: CurrentUser = Depends(admin_only),
                            db: AsyncSession = Depends(get_db)) -> list[Announcement]:
    rows = await db.scalars(
        select(Announcement).order_by(Announcement.created_at.desc()).limit(100))
    return list(rows.all())


@router.post("/admin/announcements", response_model=AnnouncementOut,
             status_code=status.HTTP_201_CREATED)
async def create(body: AnnouncementIn, current: CurrentUser = Depends(admin_only),
                 db: AsyncSession = Depends(get_db)) -> Announcement:
    now = utcnow()
    item = Announcement(title=body.title.strip(), message=body.message.strip(),
                        level=body.level, created_by=current.user.id, created_at=now,
                        expires_at=now + timedelta(days=body.days))
    db.add(item)
    await db.flush()
    db.add(AuditLog(actor=f"user:{current.user.id}", action="announcement.create",
                    target=str(item.id), details={"title": item.title}))
    await db.commit()
    return item


@router.delete("/admin/announcements/{announcement_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove(announcement_id: uuid.UUID, current: CurrentUser = Depends(admin_only),
                 db: AsyncSession = Depends(get_db)) -> Response:
    gone = await db.execute(delete(Announcement).where(Announcement.id == announcement_id))
    if not gone.rowcount:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Announcement not found")
    db.add(AuditLog(actor=f"user:{current.user.id}", action="announcement.delete",
                    target=str(announcement_id)))
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
