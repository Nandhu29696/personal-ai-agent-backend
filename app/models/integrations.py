import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, ForeignKey, String, Text, UniqueConstraint, text, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow


class Connection(Base):
    """A user's grant to an outside service. Tokens are stored only encrypted."""

    __tablename__ = "connections"
    __table_args__ = (UniqueConstraint("owner_user_id", "provider", "service"),)

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(String(32))  # google
    service: Mapped[str] = mapped_column(String(32))  # calendar (gmail in Phase 2)
    granted_scopes: Mapped[list[str]] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | needs_reauth
    connected_email: Mapped[str | None] = mapped_column(String(320))
    token_ciphertext: Mapped[str] = mapped_column(Text)
    token_key_version: Mapped[int] = mapped_column(default=1)
    connected_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_used_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(300))
    # Calendar only: copy events into tasks, and when that last ran.
    sync_to_tasks: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    synced_at: Mapped[datetime | None]
    # After a failed sync: not tried again before this (synced_at keeps the last good one).
    sync_retry_at: Mapped[datetime | None]


class OAuthState(Base):
    """One pending browser authorisation. Single use, expires after a few minutes."""

    __tablename__ = "oauth_states"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    state_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(String(32))
    service: Mapped[str] = mapped_column(String(32))
    code_verifier: Mapped[str] = mapped_column(String(128))
    return_to: Mapped[str] = mapped_column(String(500))
    extra: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]
