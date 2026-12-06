import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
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

class EmailMessage(Base):
    """Minimal metadata for one Gmail or Outlook message. Bodies are never stored."""

    __tablename__ = "email_messages"
    __table_args__ = (
        UniqueConstraint("connection_id", "gmail_id"),
        Index("ix_email_messages_owner_received", "owner_user_id", "received_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    owner_user_id: Mapped[uuid.UUID] = _owner()
    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connections.id", ondelete="CASCADE"), index=True
    )
    gmail_id: Mapped[str] = mapped_column(String(512))  # the provider's message id
    thread_id: Mapped[str] = mapped_column(String(512), index=True)
    from_name: Mapped[str | None] = mapped_column(String(200))
    from_addr: Mapped[str | None] = mapped_column(String(320))
    subject: Mapped[str] = mapped_column(String(500), default="")
    snippet: Mapped[str] = mapped_column(String(500), default="")
    received_at: Mapped[datetime]
    label_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    # needs_reply | bills | updates | low_priority | other
    category: Mapped[str] = mapped_column(String(20), default="other")
    is_unread: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class EmailSyncState(Base):
    __tablename__ = "email_sync_state"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connections.id", ondelete="CASCADE"), primary_key=True
    )
    history_id: Mapped[str | None] = mapped_column(String(32))
    last_full_sync_at: Mapped[datetime | None]
    last_sync_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(300))


class EmailThreadInsight(Base):
    """Cached agent output for a thread (summary, action items). Derived data only."""

    __tablename__ = "email_thread_insights"
    __table_args__ = (UniqueConstraint("connection_id", "thread_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    owner_user_id: Mapped[uuid.UUID] = _owner()
    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connections.id", ondelete="CASCADE")
    )
    thread_id: Mapped[str] = mapped_column(String(512))
    message_count: Mapped[int] = mapped_column(Integer)
    summary: Mapped[list[str]] = mapped_column(JSONB, default=list)
    action_items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    needs_reply: Mapped[bool] = mapped_column(Boolean, default=False)
    generated_by: Mapped[str] = mapped_column(String(16))  # llm | fallback
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
