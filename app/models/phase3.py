import uuid
from datetime import date, datetime, time

from sqlalchemy import (
    Boolean,
    Date,
    ForeignKey,
    Index,
    String,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow


class NewsPreference(Base):
    __tablename__ = "news_preferences"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    topics: Mapped[list[str]] = mapped_column(JSONB, default=list)
    keywords: Mapped[list[str]] = mapped_column(JSONB, default=list)
    muted: Mapped[list[str]] = mapped_column(JSONB, default=list)
    digest_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    digest_time: Mapped[time] = mapped_column(Time, default=time(7, 0))
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class NewsDigest(Base):
    """That a day's digest was sent (once a day). The stories went out in the alert; news
    itself isn't stored."""

    __tablename__ = "news_digests"
    __table_args__ = (UniqueConstraint("user_id", "digest_date"),)

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True)
    digest_date: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class JobRun(Base):
    """Latest status for each background job."""

    __tablename__ = "job_runs"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_run_at: Mapped[datetime | None]
    last_started_at: Mapped[datetime | None]
    last_completed_at: Mapped[datetime | None]
    last_duration_ms: Mapped[int | None]
    last_status: Mapped[str | None] = mapped_column(String(16))
    last_result_count: Mapped[int | None]
    last_error_type: Mapped[str | None] = mapped_column(String(100))


class JobExecution(Base):
    """History for background runs that did work or failed."""

    __tablename__ = "job_executions"
    __table_args__ = (
        Index("ix_job_executions_job_started", "job_name", "started_at"),
        Index("ix_job_executions_started_at", "started_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    job_name: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime]
    completed_at: Mapped[datetime]
    duration_ms: Mapped[int]
    status: Mapped[str] = mapped_column(String(16))
    result_count: Mapped[int]
    error_type: Mapped[str | None] = mapped_column(String(100))


class WorkerHeartbeat(Base):
    """Latest heartbeat for each worker process."""

    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    started_at: Mapped[datetime]
    last_seen_at: Mapped[datetime]
    poll_seconds: Mapped[int]
    status: Mapped[str] = mapped_column(String(16))


class RequestLog(Base):
    """Sanitized API errors and slow requests; excludes query strings and request bodies."""

    __tablename__ = "request_logs"
    __table_args__ = (
        Index("ix_request_logs_occurred_at", "occurred_at"),
        Index("ix_request_logs_status_occurred", "status_code", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    method: Mapped[str] = mapped_column(String(10))
    path: Mapped[str] = mapped_column(String(255))
    status_code: Mapped[int]
    duration_ms: Mapped[int]
    occurred_at: Mapped[datetime]
