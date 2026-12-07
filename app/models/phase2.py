import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import Boolean, Float, ForeignKey, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow


def _uuid_pk() -> Any:
    return mapped_column(primary_key=True, default=uuid.uuid4,
                         server_default=text("gen_random_uuid()"))


def _owner() -> Any:
    return mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)


# ---------- Weather Agent ----------

class SavedPlace(Base):
    __tablename__ = "saved_places"

    id: Mapped[uuid.UUID] = _uuid_pk()
    owner_user_id: Mapped[uuid.UUID] = _owner()
    label: Mapped[str] = mapped_column(String(60))  # "Home", "Work", "Trip"
    name: Mapped[str] = mapped_column(String(200))  # "Leeds, England, United Kingdom"
    latitude: Mapped[float] = mapped_column(Float)
    longitude: Mapped[float] = mapped_column(Float)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    alerts_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_checked_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class WeatherAlertLog(Base):
    """One row per alert sent, so the same warning isn't repeated."""

    __tablename__ = "weather_alert_log"
    __table_args__ = (UniqueConstraint("place_id", "alert_key"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    place_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("saved_places.id", ondelete="CASCADE"), index=True
    )
    alert_key: Mapped[str] = mapped_column(String(100))  # "2026-11-29:heavy_rain"
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class ClimateWatch(Base):
    """Daily heads-up about major climate news (heatwaves, floods, wildfires, records)."""

    __tablename__ = "climate_watch"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_sent_on: Mapped[date | None]
    last_story_id: Mapped[uuid.UUID | None]


# ---------- Email Agent ----------

class EmailSyncState(Base):
    """When a mailbox was last checked for new mail needing a reply. Nothing else: mail itself
    is read live from Gmail or Outlook and never stored."""

    __tablename__ = "email_sync_state"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connections.id", ondelete="CASCADE"), primary_key=True
    )
    last_sync_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(300))
