"""Health & Wellness Agent: goals, logs, medicines and appointments.

Free text that could identify a condition (medicine names and doses, notes, appointment
titles and places) is stored encrypted in the `*_enc` columns, bound to its owner
(app.health.secure). Numbers (millilitres, minutes) and times are stored plainly so the
server can total them.
"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow

LOG_KINDS = ("water", "meal", "sleep", "exercise", "weight", "mood", "steps",
             "blood_pressure", "pulse", "blood_sugar", "temperature")
# Readings the person types in. Shown as numbers only: the app never says high or low.
VITAL_KINDS = ("blood_pressure", "pulse", "blood_sugar", "temperature")
APPOINTMENT_KINDS = ("checkup", "test", "dental", "eye", "other")
SYNC_SOURCES = ("health_connect", "healthkit")
MEAL_SLOTS = ("breakfast", "lunch", "dinner", "snack")
DOSE_STATUSES = ("pending", "taken", "skipped", "missed")


def _uuid_pk() -> Any:
    return mapped_column(primary_key=True, default=uuid.uuid4,
                         server_default=text("gen_random_uuid()"))


def _owner() -> Any:
    return mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)


class HealthProfile(Base):
    """Whether the agent is on, the user's daily goals and privacy choices. One per user."""

    __tablename__ = "health_profiles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    consented_at: Mapped[datetime | None]
    water_goal_ml: Mapped[int] = mapped_column(Integer, default=2000)
    sleep_goal_min: Mapped[int] = mapped_column(Integer, default=480)
    exercise_goal_min: Mapped[int] = mapped_column(Integer, default=30)
    include_in_brief: Mapped[bool] = mapped_column(Boolean, default=True)
    # Name medicines and appointments in alerts (they can show on a lock screen). Off: alerts
    # only say a medicine or an appointment is due.
    alert_details: Mapped[bool] = mapped_column(Boolean, default=False,
                                                server_default=text("false"))
    # Off: tips come from fixed rules and no health data is ever sent to a model.
    ai_tips: Mapped[bool] = mapped_column(Boolean, default=False)
    # {"date": "YYYY-MM-DD", "at": iso, "tips": [...]}: model tips, refreshed a few times a day.
    ai_tips_cache: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    steps_goal: Mapped[int] = mapped_column(Integer, default=8000)
    last_report_week: Mapped[str | None] = mapped_column(String(10))  # "2026-W14"
    sync_source: Mapped[str | None] = mapped_column(String(24))  # health_connect | healthkit
    last_synced_at: Mapped[datetime | None]
    # Watches and apps the synced data came from: {name: {"last_seen": iso, "kinds": [...]}}.
    sync_origins: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class HealthLog(Base):
    """One thing the user logged: water, a meal, a night's sleep, exercise, weight or mood.

    `amount` is ml for water, minutes for sleep and exercise, kcal for meals (optional),
    kg for weight, 1-5 for mood and a day's count for steps. For sleep, `logged_at` is the
    wake-up time and `data` holds `{"start": iso, "quality": 1-4}`.
    Vitals: blood_pressure has the systolic figure in `amount` and `data`
    `{"systolic", "diastolic"}`; pulse is bpm; blood_sugar is mg/dL with `data`
    `{"unit": the unit typed, "context": fasting | before_meal | after_meal | bedtime |
    random}`; temperature is °C with `data` `{"unit": "C" | "F"}`. Records synced from the
    phone carry `source` (health_connect | healthkit) and the phone's `external_id`.
    """

    __tablename__ = "health_logs"
    __table_args__ = (
        Index("ix_health_logs_owner_logged_at", "owner_user_id", "logged_at"),
        # Phone sync sends the same record again and again; this keeps one copy.
        UniqueConstraint("owner_user_id", "source", "external_id", name="uq_health_logs_external"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    logged_at: Mapped[datetime]
    amount: Mapped[float | None] = mapped_column(Float)
    meal_slot: Mapped[str | None] = mapped_column(String(16))
    note_enc: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    source: Mapped[str] = mapped_column(String(24), default="manual")
    external_id: Mapped[str | None] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Medication(Base):
    """A medicine on a schedule: times of day on chosen weekdays, between two dates."""

    __tablename__ = "medications"

    id: Mapped[uuid.UUID] = _uuid_pk()
    owner_user_id: Mapped[uuid.UUID] = _owner()
    name_enc: Mapped[str] = mapped_column(Text)
    dose_enc: Mapped[str | None] = mapped_column(Text)
    purpose_enc: Mapped[str | None] = mapped_column(Text)  # what it's for
    prescriber_enc: Mapped[str | None] = mapped_column(Text)
    instructions_enc: Mapped[str | None] = mapped_column(Text)  # "with food"
    times: Mapped[list[str]] = mapped_column(JSONB, default=list)  # local "HH:MM"
    weekdays: Mapped[list[int]] = mapped_column(JSONB, default=lambda: list(range(7)))  # Mon=0
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    pills_left: Mapped[int | None] = mapped_column(Integer)
    refill_at: Mapped[int | None] = mapped_column(Integer)
    refill_warned: Mapped[bool] = mapped_column(Boolean, default=False)
    missed_alert: Mapped[bool] = mapped_column(Boolean, default=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class MedicationDose(Base):
    """One scheduled dose. The worker creates them a day ahead and sends the reminders."""

    __tablename__ = "medication_doses"
    __table_args__ = (
        UniqueConstraint("medication_id", "scheduled_at", name="uq_medication_doses_slot"),
        Index("ix_medication_doses_status_scheduled", "status", "scheduled_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    owner_user_id: Mapped[uuid.UUID] = _owner()
    medication_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("medications.id", ondelete="CASCADE"), index=True)
    scheduled_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(16), default="pending")
    taken_at: Mapped[datetime | None]
    reminded_at: Mapped[datetime | None]
    followed_up_at: Mapped[datetime | None]


class Appointment(Base):
    """A doctor's, dentist's or lab appointment, with reminders the evening before and an
    hour before."""

    __tablename__ = "appointments"
    __table_args__ = (Index("ix_appointments_status_starts_at", "status", "starts_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    owner_user_id: Mapped[uuid.UUID] = _owner()
    title_enc: Mapped[str] = mapped_column(Text)
    place_enc: Mapped[str | None] = mapped_column(Text)
    notes_enc: Mapped[str | None] = mapped_column(Text)
    doctor_enc: Mapped[str | None] = mapped_column(Text)
    specialty_enc: Mapped[str | None] = mapped_column(Text)
    phone_enc: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(16), default="other",
                                      server_default=text("'other'"))  # APPOINTMENT_KINDS
    starts_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(16), default="upcoming")  # upcoming/done/cancelled
    day_before_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    hour_before_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class MedicalProfile(Base):
    """Height, date of birth, blood group, allergies, conditions and an emergency contact.

    Kept as one encrypted JSON document (`data_enc`), bound to its owner like the other
    health text. Shown to the person and included in their export; never sent to the AI.
    """

    __tablename__ = "medical_profiles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    data_enc: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
