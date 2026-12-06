"""Health & Wellness Agent API: goals, logging, medicines, doses and appointments.

Everything except the profile needs the agent turned on (the consent screen). Free text is
encrypted on the way in and decrypted on the way out; see app.health.secure.
"""

import json
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user, user_rate_limit
from app.core.database import get_db
from app.health import service as health
from app.health import smart
from app.health.secure import seal, unseal
from app.models import (
    Appointment,
    HealthLog,
    HealthProfile,
    MedicalProfile,
    Medication,
    MedicationDose,
)
from app.models.base import utcnow
from app.services.timeutil import day_bounds, user_zone

router = APIRouter(prefix="/health", tags=["health"])

HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MAX_MEDICATIONS = 30
NOT_MEDICAL_ADVICE = "General wellness tips, not medical advice."


def _check_times(v: list[str]) -> list[str]:
    if any(not HHMM.match(t) for t in v):
        raise ValueError("Times are HH:MM, 24-hour")
    return sorted(set(v))


def _check_days(v: list[int]) -> list[int]:
    if any(d not in range(7) for d in v):
        raise ValueError("Weekdays are 0 (Monday) to 6 (Sunday)")
    return sorted(set(v))


# ---- schemas ----------------------------------------------------------------------------

class DeviceOut(BaseModel):
    """A watch, ring, scale or app whose data reached Personal AI Agent through the phone."""
    name: str
    last_seen: datetime
    kinds: list[str]


class ProfileOut(BaseModel):
    enabled: bool
    consented_at: datetime | None
    water_goal_ml: int
    sleep_goal_min: int
    exercise_goal_min: int
    include_in_brief: bool
    alert_details: bool
    ai_tips: bool
    steps_goal: int
    sync_source: str | None
    last_synced_at: datetime | None
    devices: list[DeviceOut] = []


class HeartRateOut(BaseModel):
    day: date
    avg: float
    min: float | None
    max: float | None
    resting: float | None


class VitalsOut(BaseModel):
    heart_rate: HeartRateOut | None
    oxygen: float | None  # average blood oxygen (SpO2) %, latest day
    oxygen_day: date | None
    heart_week: list[HeartRateOut]


class ProfileUpdate(BaseModel):
    enabled: bool | None = None
    water_goal_ml: int | None = Field(default=None, ge=250, le=8000)
    sleep_goal_min: int | None = Field(default=None, ge=180, le=840)
    exercise_goal_min: int | None = Field(default=None, ge=0, le=600)
    steps_goal: int | None = Field(default=None, ge=500, le=50_000)
    include_in_brief: bool | None = None
    alert_details: bool | None = None
    ai_tips: bool | None = None


LogKind = Literal["water", "meal", "sleep", "exercise", "weight", "mood", "steps",
                  "blood_pressure", "pulse", "blood_sugar", "temperature"]
SugarContext = Literal["fasting", "before_meal", "after_meal", "bedtime", "random"]
MMOL_TO_MGDL = 18.016


class LogIn(BaseModel):
    kind: LogKind
    logged_at: AwareDatetime | None = None  # sleep: the wake-up time
    amount: float | None = Field(default=None, ge=0, le=100_000)
    meal_slot: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    note: str | None = Field(default=None, max_length=500)
    sleep_start: AwareDatetime | None = None
    quality: int | None = Field(default=None, ge=1, le=4)
    # Vitals. Blood pressure: both figures. Blood sugar: mg/dL or mmol/L, and when it was
    # taken. Temperature: C or F. Stored in mg/dL and °C; what was typed is kept for display.
    systolic: int | None = Field(default=None, ge=60, le=260)
    diastolic: int | None = Field(default=None, ge=30, le=160)
    unit: Literal["mg/dL", "mmol/L", "C", "F"] | None = None
    context: SugarContext | None = None
    _vital: dict[str, Any] = PrivateAttr(default_factory=dict)

    def vital_data(self) -> dict[str, Any]:
        """What's kept in `data` for a vital reading (set by the check below)."""
        return dict(self._vital)

    @model_validator(mode="after")
    def _check(self) -> "LogIn":
        if self.kind == "blood_pressure":
            if not (self.systolic and self.diastolic):
                raise ValueError("Blood pressure needs both figures, like 120/80")
            if self.diastolic >= self.systolic:
                raise ValueError("The first figure (systolic) is the higher one")
            self.amount = self.systolic
            self._vital = {"systolic": self.systolic, "diastolic": self.diastolic}
        if self.kind == "pulse" and not (self.amount and 25 <= self.amount <= 250):
            raise ValueError("Pulse is beats per minute, 25 to 250")
        if self.kind == "blood_sugar":
            unit = self.unit or "mg/dL"
            if unit not in ("mg/dL", "mmol/L"):
                raise ValueError("Blood sugar is in mg/dL or mmol/L")
            typed = self.amount or 0
            low, high = (1, 35) if unit == "mmol/L" else (20, 600)
            if not low <= typed <= high:
                raise ValueError(f"Blood sugar in {unit} is {low} to {high}")
            self.amount = round(typed * MMOL_TO_MGDL if unit == "mmol/L" else typed, 1)
            self._vital = {"unit": unit, "value": typed, "context": self.context or "random"}
        if self.kind == "temperature":
            unit = self.unit or "C"
            if unit not in ("C", "F"):
                raise ValueError("Temperature is in C or F")
            typed = self.amount or 0
            low, high = (86, 113) if unit == "F" else (30, 45)
            if not low <= typed <= high:
                raise ValueError(f"Temperature in °{unit} is {low} to {high}")
            self.amount = round((typed - 32) * 5 / 9 if unit == "F" else typed, 2)
            self._vital = {"unit": unit, "value": typed}
        if self.kind == "water" and not self.amount:
            raise ValueError("Water needs an amount in ml")
        if self.kind == "exercise" and not self.amount:
            raise ValueError("Exercise needs minutes")
        if self.kind == "steps" and not (self.amount and self.amount <= 100_000):
            raise ValueError("Steps need a count")
        if self.kind == "mood" and not (self.amount and 1 <= self.amount <= 5):
            raise ValueError("Mood is 1 to 5")
        if self.kind == "weight" and not (self.amount and 20 <= self.amount <= 400):
            raise ValueError("Weight is in kg")
        if self.kind == "meal" and not (self.meal_slot and self.note):
            raise ValueError("A meal needs a slot and what you ate")
        if self.kind == "sleep":
            if not (self.sleep_start and self.logged_at):
                raise ValueError("Sleep needs when you went to bed and woke up")
            minutes = (self.logged_at - self.sleep_start).total_seconds() / 60
            if not 30 <= minutes <= 18 * 60:
                raise ValueError("Sleep must be between 30 minutes and 18 hours")
            self.amount = round(minutes)
        return self


class LogOut(BaseModel):
    id: uuid.UUID
    kind: str
    logged_at: datetime
    amount: float | None
    meal_slot: str | None
    note: str | None
    data: dict[str, Any]


class MedicationIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    dose: str | None = Field(default=None, max_length=120)
    purpose: str | None = Field(default=None, max_length=120)  # what it's for
    prescribed_by: str | None = Field(default=None, max_length=120)
    instructions: str | None = Field(default=None, max_length=200)  # "with food"
    times: list[str] = Field(min_length=1, max_length=8)
    weekdays: list[int] = Field(default_factory=lambda: list(range(7)), min_length=1)
    start_date: date | None = None
    end_date: date | None = None
    pills_left: int | None = Field(default=None, ge=0, le=10_000)
    refill_at: int | None = Field(default=None, ge=0, le=1_000)
    missed_alert: bool = True

    @field_validator("times")
    @classmethod
    def _times(cls, v: list[str]) -> list[str]:
        return _check_times(v)

    @field_validator("weekdays")
    @classmethod
    def _days(cls, v: list[int]) -> list[int]:
        return _check_days(v)

    @model_validator(mode="after")
    def _dates(self) -> "MedicationIn":
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("The end date is before the start date")
        return self


class MedicationUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    dose: str | None = Field(default=None, max_length=120)
    purpose: str | None = Field(default=None, max_length=120)
    prescribed_by: str | None = Field(default=None, max_length=120)
    instructions: str | None = Field(default=None, max_length=200)
    times: list[str] | None = Field(default=None, min_length=1, max_length=8)
    weekdays: list[int] | None = Field(default=None, min_length=1)
    end_date: date | None = None
    pills_left: int | None = Field(default=None, ge=0, le=10_000)
    refill_at: int | None = Field(default=None, ge=0, le=1_000)
    missed_alert: bool | None = None
    active: bool | None = None

    @field_validator("times")
    @classmethod
    def _times(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else _check_times(v)

    @field_validator("weekdays")
    @classmethod
    def _days(cls, v: list[int] | None) -> list[int] | None:
        return None if v is None else _check_days(v)


class DayMark(BaseModel):
    date: date
    status: Literal["taken", "late", "missed", "skipped", "pending", "none"]


class MedicationOut(BaseModel):
    id: uuid.UUID
    name: str
    dose: str | None
    purpose: str | None = None
    prescribed_by: str | None = None
    instructions: str | None = None
    times: list[str]
    weekdays: list[int]
    start_date: date
    end_date: date | None
    pills_left: int | None
    refill_at: int | None
    missed_alert: bool
    active: bool
    needs_refill: bool
    last_7_days: list[DayMark]


class DoseOut(BaseModel):
    id: uuid.UUID
    medication_id: uuid.UUID
    name: str
    dose: str | None
    scheduled_at: datetime
    status: str
    taken_at: datetime | None


class DoseUpdate(BaseModel):
    status: Literal["taken", "skipped", "pending"]


AppointmentKind = Literal["checkup", "test", "dental", "eye", "other"]


class AppointmentIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    starts_at: AwareDatetime
    place: str | None = Field(default=None, max_length=200)
    notes: str | None = Field(default=None, max_length=500)
    doctor: str | None = Field(default=None, max_length=120)  # doctor or clinic
    specialty: str | None = Field(default=None, max_length=80)
    phone: str | None = Field(default=None, max_length=30, pattern=r"^[0-9+()\-. ]*$")
    kind: AppointmentKind = "other"


class AppointmentUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    starts_at: AwareDatetime | None = None
    place: str | None = Field(default=None, max_length=200)
    notes: str | None = Field(default=None, max_length=500)
    doctor: str | None = Field(default=None, max_length=120)
    specialty: str | None = Field(default=None, max_length=80)
    phone: str | None = Field(default=None, max_length=30, pattern=r"^[0-9+()\-. ]*$")
    kind: AppointmentKind | None = None
    status: Literal["upcoming", "done", "cancelled"] | None = None


class AppointmentOut(BaseModel):
    id: uuid.UUID
    title: str
    starts_at: datetime
    place: str | None
    notes: str | None
    status: str
    doctor: str | None = None
    specialty: str | None = None
    phone: str | None = None
    kind: str = "other"


class TodayOut(BaseModel):
    date: date
    goals: ProfileOut
    water_ml: float
    exercise_min: float
    sleep_min: float | None
    steps: float
    meals: list[LogOut]
    doses: list[DoseOut]
    tips: list[dict[str, str]]
    disclaimer: str
    appointments: list[AppointmentOut]
    refills: list[str]
    vitals: VitalsOut


# ---- helpers ----------------------------------------------------------------------------

def _profile_out(p: HealthProfile) -> ProfileOut:
    return ProfileOut(enabled=p.enabled, consented_at=p.consented_at,
                      water_goal_ml=p.water_goal_ml, sleep_goal_min=p.sleep_goal_min,
                      exercise_goal_min=p.exercise_goal_min,
                      include_in_brief=p.include_in_brief, ai_tips=p.ai_tips,
                      alert_details=p.alert_details,
                      steps_goal=p.steps_goal, sync_source=p.sync_source,
                      last_synced_at=p.last_synced_at,
                      devices=sorted((DeviceOut(name=n, last_seen=v["last_seen"], kinds=v["kinds"])
                                      for n, v in (p.sync_origins or {}).items()),
                                     key=lambda d: d.last_seen, reverse=True))


async def _enabled(db: AsyncSession, user_id: uuid.UUID) -> HealthProfile:
    profile = await health.get_profile(db, user_id)
    if not profile.enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "Turn on the Health agent first")
    return profile


def _log_out(row: HealthLog) -> LogOut:
    return LogOut(id=row.id, kind=row.kind, logged_at=row.logged_at, amount=row.amount,
                  meal_slot=row.meal_slot, note=unseal(row.note_enc, row.owner_user_id),
                  data=row.data or {})


def _appt_out(a: Appointment) -> AppointmentOut:
    return AppointmentOut(id=a.id, title=unseal(a.title_enc, a.owner_user_id) or "",
                          starts_at=a.starts_at, place=unseal(a.place_enc, a.owner_user_id),
                          notes=unseal(a.notes_enc, a.owner_user_id), status=a.status,
                          doctor=unseal(a.doctor_enc, a.owner_user_id),
                          specialty=unseal(a.specialty_enc, a.owner_user_id),
                          phone=unseal(a.phone_enc, a.owner_user_id), kind=a.kind or "other")


def _needs_refill(m: Medication) -> bool:
    return m.pills_left is not None and m.refill_at is not None and m.pills_left <= m.refill_at


async def _med_or_404(db: AsyncSession, user_id: uuid.UUID, med_id: uuid.UUID) -> Medication:
    med = await db.get(Medication, med_id)
    if med is None or med.owner_user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Medicine not found")
    return med


async def _doses_between(db: AsyncSession, user_id: uuid.UUID, start: datetime,
                         end: datetime) -> list[DoseOut]:
    rows = (await db.execute(
        select(MedicationDose, Medication)
        .join(Medication, Medication.id == MedicationDose.medication_id)
        .where(MedicationDose.owner_user_id == user_id, MedicationDose.scheduled_at >= start,
               MedicationDose.scheduled_at < end)
        .order_by(MedicationDose.scheduled_at))).all()
    return [DoseOut(id=d.id, medication_id=m.id, name=unseal(m.name_enc, user_id) or "",
                    dose=unseal(m.dose_enc, user_id), scheduled_at=d.scheduled_at,
                    status=d.status, taken_at=d.taken_at) for d, m in rows]


async def _plan_user(db: AsyncSession, user_id: uuid.UUID, now: datetime) -> None:
    tz = await user_zone(db, user_id)
    meds = (await db.scalars(select(Medication).where(
        Medication.owner_user_id == user_id, Medication.active.is_(True)))).all()
    for med in meds:
        await health.ensure_doses(db, med, tz, now)


async def _week_marks(db: AsyncSession, med: Medication, now: datetime,
                      tz: Any) -> list[DayMark]:
    today = now.astimezone(tz).date()
    start, _ = day_bounds(now - timedelta(days=6), tz)
    _, end = day_bounds(now, tz)
    doses = (await db.scalars(select(MedicationDose).where(
        MedicationDose.medication_id == med.id, MedicationDose.scheduled_at >= start,
        MedicationDose.scheduled_at < end))).all()
    by_day: dict[date, list[MedicationDose]] = {}
    for d in doses:
        by_day.setdefault(d.scheduled_at.astimezone(tz).date(), []).append(d)
    marks = []
    for back in range(6, -1, -1):
        day = today - timedelta(days=back)
        items = by_day.get(day, [])
        if not items:
            mark = "none"
        elif any(d.status == "missed" for d in items):
            mark = "missed"
        elif any(d.status == "pending" for d in items):
            mark = "pending"
        elif any(d.status == "skipped" for d in items):
            mark = "skipped"
        elif any(d.taken_at and d.taken_at - d.scheduled_at > timedelta(hours=1)
                 for d in items):
            mark = "late"
        else:
            mark = "taken"
        marks.append(DayMark(date=day, status=mark))
    return marks


async def _med_out(db: AsyncSession, med: Medication, now: datetime, tz: Any) -> MedicationOut:
    return MedicationOut(
        id=med.id, name=unseal(med.name_enc, med.owner_user_id) or "",
        dose=unseal(med.dose_enc, med.owner_user_id),
        purpose=unseal(med.purpose_enc, med.owner_user_id),
        prescribed_by=unseal(med.prescriber_enc, med.owner_user_id),
        instructions=unseal(med.instructions_enc, med.owner_user_id),
        times=med.times, weekdays=med.weekdays,
        start_date=med.start_date, end_date=med.end_date, pills_left=med.pills_left,
        refill_at=med.refill_at, missed_alert=med.missed_alert, active=med.active,
        needs_refill=_needs_refill(med), last_7_days=await _week_marks(db, med, now, tz))


# ---- profile ----------------------------------------------------------------------------

@router.get("/profile", response_model=ProfileOut)
async def get_profile(current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> ProfileOut:
    profile = await health.get_profile(db, current.user.id)
    await db.commit()
    return _profile_out(profile)


@router.put("/profile", response_model=ProfileOut)
async def update_profile(body: ProfileUpdate, current: CurrentUser = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> ProfileOut:
    profile = await health.get_profile(db, current.user.id)
    changes = body.model_dump(exclude_unset=True)
    if changes.get("enabled") and not profile.enabled:
        profile.consented_at = utcnow()
    if "ai_tips" in changes:
        profile.ai_tips_cache = None
    for key, value in changes.items():
        if value is not None:
            setattr(profile, key, value)
    await db.commit()
    return _profile_out(profile)


# ---- today and week ---------------------------------------------------------------------

@router.get("/today", response_model=TodayOut)
async def today(current: CurrentUser = Depends(get_current_user),
                db: AsyncSession = Depends(get_db)) -> TodayOut:
    uid = current.user.id
    profile = await _enabled(db, uid)
    now = utcnow()
    tz = await user_zone(db, uid)
    await _plan_user(db, uid, now)
    start, end = day_bounds(now, tz)
    totals = await health.totals(db, uid, start, end)
    last_week = await health.week(db, uid, now)
    meals = (await db.scalars(select(HealthLog).where(
        HealthLog.owner_user_id == uid, HealthLog.kind == "meal",
        HealthLog.logged_at >= start, HealthLog.logged_at < end)
        .order_by(HealthLog.logged_at))).all()
    appts = (await db.scalars(select(Appointment).where(
        Appointment.owner_user_id == uid, Appointment.status == "upcoming",
        Appointment.starts_at > now - timedelta(hours=2))
        .order_by(Appointment.starts_at).limit(3))).all()
    meds = (await db.scalars(select(Medication).where(
        Medication.owner_user_id == uid, Medication.active.is_(True)))).all()
    out = TodayOut(
        date=now.astimezone(tz).date(), goals=_profile_out(profile),
        water_ml=totals.water_ml, exercise_min=totals.exercise_min, sleep_min=totals.sleep_min,
        steps=totals.steps, meals=[_log_out(m) for m in meals],
        doses=await _doses_between(db, uid, start, end),
        tips=await smart.tips_for_today(db, profile, totals, last_week, now.astimezone(tz),
                                        start, end, now),
        disclaimer=NOT_MEDICAL_ADVICE, appointments=[_appt_out(a) for a in appts],
        refills=[unseal(m.name_enc, uid) or "" for m in meds if _needs_refill(m)],
        vitals=await _vitals(db, uid, now, tz))
    await db.commit()
    return out


async def _vitals(db: AsyncSession, uid: uuid.UUID, now: datetime, tz) -> VitalsOut:  # type: ignore[no-untyped-def]
    """Heart rate and blood oxygen from a watch, as daily figures. Shown as numbers only."""
    rows = (await db.scalars(select(HealthLog).where(
        HealthLog.owner_user_id == uid, HealthLog.kind.in_(("heart_rate", "oxygen")),
        HealthLog.logged_at >= now - timedelta(days=8)).order_by(HealthLog.logged_at))).all()
    hearts = [HeartRateOut(day=r.logged_at.astimezone(tz).date(), avg=r.amount or 0,
                           min=(r.data or {}).get("min"), max=(r.data or {}).get("max"),
                           resting=(r.data or {}).get("resting"))
              for r in rows if r.kind == "heart_rate"]
    oxygen = [r for r in rows if r.kind == "oxygen"]
    return VitalsOut(heart_rate=hearts[-1] if hearts else None,
                     oxygen=oxygen[-1].amount if oxygen else None,
                     oxygen_day=oxygen[-1].logged_at.astimezone(tz).date() if oxygen else None,
                     heart_week=hearts[-7:])


@router.get("/week")
async def week(current: CurrentUser = Depends(get_current_user),
               db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    await _enabled(db, current.user.id)
    return await health.week(db, current.user.id, utcnow())


# ---- logs -------------------------------------------------------------------------------

@router.post("/logs", response_model=LogOut, status_code=status.HTTP_201_CREATED)
async def add_log(body: LogIn, current: CurrentUser = Depends(get_current_user),
                  db: AsyncSession = Depends(get_db)) -> LogOut:
    uid = current.user.id
    await _enabled(db, uid)
    now = utcnow()
    logged_at = body.logged_at or now
    if logged_at > now + timedelta(minutes=5):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That time is in the future")
    data: dict[str, Any] = body.vital_data()
    if body.kind == "sleep":
        data = {"start": body.sleep_start.isoformat() if body.sleep_start else None,
                "quality": body.quality}
    row = HealthLog(owner_user_id=uid, kind=body.kind, logged_at=logged_at, amount=body.amount,
                    meal_slot=body.meal_slot if body.kind == "meal" else None,
                    note_enc=seal(body.note, uid), data=data, source="manual")
    db.add(row)
    await db.commit()
    return _log_out(row)


@router.get("/logs", response_model=list[LogOut])
async def list_logs(kind: list[LogKind] | None = Query(default=None),
                    days: int = Query(default=7, ge=1, le=365),
                    current: CurrentUser = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)) -> list[LogOut]:
    uid = current.user.id
    await _enabled(db, uid)
    query = select(HealthLog).where(HealthLog.owner_user_id == uid,
                                    HealthLog.logged_at >= utcnow() - timedelta(days=days))
    if kind:  # one or more: ?kind=pulse&kind=blood_pressure
        query = query.where(HealthLog.kind.in_(kind))
    rows = (await db.scalars(query.order_by(HealthLog.logged_at.desc()).limit(500))).all()
    return [_log_out(r) for r in rows]


@router.delete("/logs/{log_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_log(log_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> Response:
    row = await db.get(HealthLog, log_id)
    if row is None or row.owner_user_id != current.user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Entry not found")
    await db.delete(row)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---- medicines and doses ----------------------------------------------------------------

@router.get("/medications", response_model=list[MedicationOut])
async def list_medications(current: CurrentUser = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)) -> list[MedicationOut]:
    uid = current.user.id
    await _enabled(db, uid)
    now = utcnow()
    tz = await user_zone(db, uid)
    meds = (await db.scalars(select(Medication).where(Medication.owner_user_id == uid)
                             .order_by(Medication.active.desc(), Medication.created_at))).all()
    return [await _med_out(db, m, now, tz) for m in meds]


@router.post("/medications", response_model=MedicationOut, status_code=status.HTTP_201_CREATED)
async def add_medication(body: MedicationIn, current: CurrentUser = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> MedicationOut:
    uid = current.user.id
    await _enabled(db, uid)
    count = len((await db.scalars(select(Medication.id).where(
        Medication.owner_user_id == uid, Medication.active.is_(True)))).all())
    if count >= MAX_MEDICATIONS:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Up to {MAX_MEDICATIONS} medicines")
    now = utcnow()
    tz = await user_zone(db, uid)
    med = Medication(owner_user_id=uid, name_enc=seal(body.name, uid),
                     dose_enc=seal(body.dose, uid), purpose_enc=seal(body.purpose, uid),
                     prescriber_enc=seal(body.prescribed_by, uid),
                     instructions_enc=seal(body.instructions, uid),
                     times=body.times, weekdays=body.weekdays,
                     start_date=body.start_date or now.astimezone(tz).date(),
                     end_date=body.end_date, pills_left=body.pills_left,
                     refill_at=body.refill_at, missed_alert=body.missed_alert, active=True,
                     refill_warned=False, created_at=now)
    db.add(med)
    await db.flush()
    await health.ensure_doses(db, med, tz, now)
    await db.commit()
    return await _med_out(db, med, now, tz)


@router.patch("/medications/{med_id}", response_model=MedicationOut)
async def update_medication(med_id: uuid.UUID, body: MedicationUpdate,
                            current: CurrentUser = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)) -> MedicationOut:
    uid = current.user.id
    await _enabled(db, uid)
    med = await _med_or_404(db, uid, med_id)
    now = utcnow()
    tz = await user_zone(db, uid)
    changes = body.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"]:
        med.name_enc = seal(changes.pop("name"), uid)
    changes.pop("name", None)
    for field, column in (("dose", "dose_enc"), ("purpose", "purpose_enc"),
                          ("prescribed_by", "prescriber_enc"),
                          ("instructions", "instructions_enc")):
        if field in changes:
            setattr(med, column, seal(changes.pop(field), uid))
    reschedule = any(k in changes for k in ("times", "weekdays", "end_date", "active"))
    for key, value in changes.items():
        if value is not None or key == "end_date":
            setattr(med, key, value)
    if med.end_date and med.end_date < med.start_date:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "The end date is before the start date")
    if not _needs_refill(med):
        med.refill_warned = False
    if reschedule:
        await health.clear_future_doses(db, med, now)
        await health.ensure_doses(db, med, tz, now)
    await db.commit()
    return await _med_out(db, med, now, tz)


@router.delete("/medications/{med_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_medication(med_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)) -> Response:
    med = await _med_or_404(db, current.user.id, med_id)
    await db.delete(med)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/doses/{dose_id}", response_model=DoseOut)
async def mark_dose(dose_id: uuid.UUID, body: DoseUpdate,
                    current: CurrentUser = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)) -> DoseOut:
    uid = current.user.id
    await _enabled(db, uid)
    dose = await db.get(MedicationDose, dose_id)
    if dose is None or dose.owner_user_id != uid:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dose not found")
    now = utcnow()
    if dose.scheduled_at > now + timedelta(hours=12):
        raise HTTPException(status.HTTP_409_CONFLICT, "That dose isn't due yet")
    await health.record_dose(db, dose, body.status, now)
    med = await db.get(Medication, dose.medication_id)
    await db.commit()
    return DoseOut(id=dose.id, medication_id=dose.medication_id,
                   name=unseal(med.name_enc, uid) if med else "",
                   dose=unseal(med.dose_enc, uid) if med else None,
                   scheduled_at=dose.scheduled_at, status=dose.status, taken_at=dose.taken_at)


# ---- appointments -----------------------------------------------------------------------

@router.get("/appointments", response_model=list[AppointmentOut])
async def list_appointments(current: CurrentUser = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)) -> list[AppointmentOut]:
    uid = current.user.id
    await _enabled(db, uid)
    rows = (await db.scalars(select(Appointment).where(Appointment.owner_user_id == uid)
                             .order_by(Appointment.starts_at.desc()).limit(200))).all()
    upcoming = sorted((a for a in rows if a.status == "upcoming"), key=lambda a: a.starts_at)
    past = [a for a in rows if a.status != "upcoming"]
    return [_appt_out(a) for a in upcoming + past]


@router.post("/appointments", response_model=AppointmentOut,
             status_code=status.HTTP_201_CREATED)
async def add_appointment(body: AppointmentIn, current: CurrentUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> AppointmentOut:
    uid = current.user.id
    await _enabled(db, uid)
    appt = Appointment(owner_user_id=uid, title_enc=seal(body.title, uid),
                       place_enc=seal(body.place, uid), notes_enc=seal(body.notes, uid),
                       doctor_enc=seal(body.doctor, uid), specialty_enc=seal(body.specialty, uid),
                       phone_enc=seal(body.phone, uid), kind=body.kind,
                       starts_at=body.starts_at, status="upcoming", day_before_sent=False,
                       hour_before_sent=False)
    db.add(appt)
    await db.commit()
    return _appt_out(appt)


@router.patch("/appointments/{appt_id}", response_model=AppointmentOut)
async def update_appointment(appt_id: uuid.UUID, body: AppointmentUpdate,
                             current: CurrentUser = Depends(get_current_user),
                             db: AsyncSession = Depends(get_db)) -> AppointmentOut:
    uid = current.user.id
    appt = await db.get(Appointment, appt_id)
    if appt is None or appt.owner_user_id != uid:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appointment not found")
    changes = body.model_dump(exclude_unset=True)
    if changes.get("title"):
        appt.title_enc = seal(changes["title"], uid)
    for field in ("place", "notes", "doctor", "specialty", "phone"):
        if field in changes:
            setattr(appt, f"{field}_enc", seal(changes[field], uid))
    if changes.get("kind"):
        appt.kind = changes["kind"]
    if changes.get("starts_at") and changes["starts_at"] != appt.starts_at:
        appt.starts_at = changes["starts_at"]
        appt.day_before_sent = appt.hour_before_sent = False  # remind again for the new time
    if changes.get("status"):
        appt.status = changes["status"]
    await db.commit()
    return _appt_out(appt)


@router.delete("/appointments/{appt_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_appointment(appt_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                             db: AsyncSession = Depends(get_db)) -> Response:
    appt = await db.get(Appointment, appt_id)
    if appt is None or appt.owner_user_id != current.user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appointment not found")
    await db.delete(appt)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)



# ---- medical profile --------------------------------------------------------------------

BloodGroup = Literal["A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"]


class EmergencyContact(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=3, max_length=30, pattern=r"^[0-9+()\-. ]+$")
    relation: str | None = Field(default=None, max_length=50)


class MedicalInfo(BaseModel):
    """Facts the person wants to hand: shown back as typed, never interpreted."""
    height_cm: float | None = Field(default=None, ge=40, le=250)
    birth_date: date | None = None
    blood_group: BloodGroup | None = None
    allergies: list[str] = Field(default_factory=list, max_length=20)
    conditions: list[str] = Field(default_factory=list, max_length=20)
    emergency_contact: EmergencyContact | None = None

    @field_validator("allergies", "conditions")
    @classmethod
    def _items(cls, v: list[str]) -> list[str]:
        items = [i.strip() for i in v if i and i.strip()]
        if any(len(i) > 80 for i in items):
            raise ValueError("Keep each item under 80 characters")
        return list(dict.fromkeys(items))  # no repeats, order kept

    @field_validator("birth_date")
    @classmethod
    def _born(cls, v: date | None) -> date | None:
        if v is not None and not date(1900, 1, 1) <= v <= date.today():
            raise ValueError("That date of birth isn't possible")
        return v


class MedicalOut(MedicalInfo):
    updated_at: datetime | None = None


async def _medical(db: AsyncSession, uid: uuid.UUID) -> MedicalOut:
    row = await db.get(MedicalProfile, uid)
    raw = unseal(row.data_enc, uid) if row else None
    info = MedicalInfo.model_validate(json.loads(raw)) if raw else MedicalInfo()
    return MedicalOut(**info.model_dump(), updated_at=row.updated_at if row else None)


@router.get("/medical", response_model=MedicalOut)
async def get_medical(current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> MedicalOut:
    uid = current.user.id
    await _enabled(db, uid)
    return await _medical(db, uid)


@router.put("/medical", response_model=MedicalOut,
            dependencies=[Depends(user_rate_limit("health_medical", 30, 600))])
async def put_medical(body: MedicalInfo, current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> MedicalOut:
    """Replace the whole record (the app sends every field). Encrypted as one document."""
    uid = current.user.id
    await _enabled(db, uid)
    row = await db.get(MedicalProfile, uid)
    if row is None:
        row = MedicalProfile(user_id=uid)
        db.add(row)
    row.data_enc = seal(body.model_dump_json(), uid)
    row.updated_at = utcnow()
    await db.commit()
    return await _medical(db, uid)


# ---- plain words ------------------------------------------------------------------------

class ParseIn(BaseModel):
    text: str = Field(min_length=2, max_length=500)


class ParseOut(BaseModel):
    entries: list[dict[str, Any]]
    used_ai: bool


@router.post("/parse", response_model=ParseOut,
             dependencies=[Depends(user_rate_limit("health_parse", 30, 3600))])
async def parse_text(body: ParseIn, current: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> ParseOut:
    """Plain words -> draft entries. Nothing is saved; the app posts the ones the user keeps."""
    uid = current.user.id
    profile = await _enabled(db, uid)
    local_now = utcnow().astimezone(await user_zone(db, uid))
    drafts, used_ai = await smart.parse_text(body.text, profile, local_now)
    entries = []
    for d in drafts:
        try:
            LogIn.model_validate({k: v for k, v in d.items() if k != "label"})
        except ValueError:
            continue
        entries.append(d)
    if not entries:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "I couldn't find anything to log. Try “drank 500 ml water”, "
                            "“walked 30 min” or “slept 11 to 6:30”.")
    return ParseOut(entries=entries, used_ai=used_ai)


# ---- workout plan (approval) ------------------------------------------------------------

class WorkoutIn(BaseModel):
    goal: Literal["general", "strength", "endurance", "flexibility"] = "general"
    days: list[int] = Field(min_length=1, max_length=7)
    time: str = "18:00"
    minutes: int = Field(default=30, ge=10, le=120)
    weeks: int = Field(default=4, ge=1, le=8)

    @field_validator("days")
    @classmethod
    def _days(cls, v: list[int]) -> list[int]:
        return _check_days(v)

    @field_validator("time")
    @classmethod
    def _time(cls, v: str) -> str:
        return _check_times([v])[0]


class WorkoutOut(BaseModel):
    approval_id: uuid.UUID
    summary: str
    sessions: list[dict[str, Any]]


@router.post("/workout-plan", response_model=WorkoutOut, status_code=status.HTTP_201_CREATED)
async def workout_plan(body: WorkoutIn, current: CurrentUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> WorkoutOut:
    """Propose a plan. Sessions become tasks only after the user approves it."""
    uid = current.user.id
    await _enabled(db, uid)
    approval, sessions = await smart.propose_workout(
        db, uid, body.goal, body.days, health.parse_hhmm(body.time), body.minutes, body.weeks,
        utcnow())
    return WorkoutOut(approval_id=approval.id, summary=approval.summary, sessions=sessions)


# ---- weekly report ----------------------------------------------------------------------

@router.get("/report")
async def report(weeks_back: int = Query(default=0, ge=0, le=12),
                 current: CurrentUser = Depends(get_current_user),
                 db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    profile = await _enabled(db, current.user.id)
    data = await smart.report(db, profile, utcnow() - timedelta(days=7 * weeks_back))
    await db.commit()
    return {**data, "disclaimer": NOT_MEDICAL_ADVICE}


# ---- phone sync (Health Connect / HealthKit) --------------------------------------------

class SyncItem(BaseModel):
    kind: Literal["water", "sleep", "exercise", "weight", "steps", "heart_rate", "oxygen"]
    external_id: str = Field(min_length=1, max_length=160)
    start: AwareDatetime | None = None
    end: AwareDatetime
    # heart_rate: the day's average bpm; oxygen: the day's average SpO2 %.
    amount: float = Field(ge=0, le=200_000)
    title: str | None = Field(default=None, max_length=80)
    # heart_rate only: the day's lowest, highest and resting bpm.
    min: float | None = Field(default=None, ge=0, le=300)
    max: float | None = Field(default=None, ge=0, le=300)
    resting: float | None = Field(default=None, ge=0, le=300)
    # The watch or app that recorded it, e.g. "Galaxy Watch" or "Fitbit".
    origin: str | None = Field(default=None, max_length=80)


class SyncIn(BaseModel):
    source: Literal["health_connect", "healthkit"]
    items: list[SyncItem] = Field(max_length=2000)


class SyncOut(BaseModel):
    received: int
    saved: int
    last_synced_at: datetime


@router.post("/sync", response_model=SyncOut)
async def sync(body: SyncIn, current: CurrentUser = Depends(get_current_user),
               db: AsyncSession = Depends(get_db)) -> SyncOut:
    """Upsert records read on the phone. The same record sent twice is stored once; a day's
    steps total sent again replaces the earlier total."""
    uid = current.user.id
    profile = await _enabled(db, uid)
    now = utcnow()
    rows = []
    origins: dict[str, set[str]] = {}
    for item in body.items:
        if item.end > now + timedelta(minutes=5) or item.end < now - timedelta(days=31):
            continue
        if item.kind == "sleep":
            if item.start is None or not 30 <= item.amount <= 18 * 60:
                continue
        if item.kind == "weight" and not 20 <= item.amount <= 400:
            continue
        if item.kind == "heart_rate" and not 25 <= item.amount <= 250:
            continue
        if item.kind == "oxygen" and not 50 <= item.amount <= 100:
            continue
        if item.origin:
            seen = origins.setdefault(item.origin.strip()[:80], set())
            seen.add(item.kind)
        if item.kind == "heart_rate":
            data: dict[str, Any] = {k: v for k, v in (("min", item.min), ("max", item.max),
                                                      ("resting", item.resting)) if v}
        else:
            data = {"start": item.start.isoformat()} if item.start else {}
        rows.append({
            "owner_user_id": uid, "kind": item.kind, "logged_at": item.end,
            "amount": round(item.amount, 1), "meal_slot": None,
            "note_enc": seal(item.title, uid) if item.title else None,
            "data": data,
            "source": body.source, "external_id": item.external_id, "created_at": now,
        })
    # One row per record: the phone can send the same one twice (a re-read daily total), and
    # Postgres refuses to update one row twice in a single upsert, failing the whole sync.
    rows = list({r["external_id"]: r for r in rows}.values())
    for i in range(0, len(rows), 500):
        stmt = insert(HealthLog).values(rows[i:i + 500])
        await db.execute(stmt.on_conflict_do_update(
            constraint="uq_health_logs_external",
            set_={"amount": stmt.excluded.amount, "logged_at": stmt.excluded.logged_at,
                  "data": stmt.excluded.data, "note_enc": stmt.excluded.note_enc}))
    profile.sync_source = body.source
    profile.last_synced_at = now
    if origins:
        known = dict(profile.sync_origins or {})
        for name, kinds in origins.items():
            before = set(known.get(name, {}).get("kinds", []))
            known[name] = {"last_seen": now.isoformat(), "kinds": sorted(before | kinds)}
        profile.sync_origins = known  # a new dict, so the JSON column is saved
    await db.commit()
    return SyncOut(received=len(body.items), saved=len(rows), last_synced_at=now)


@router.delete("/sync", response_model=ProfileOut)
async def stop_sync(remove_data: bool = False, current: CurrentUser = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)) -> ProfileOut:
    """Stop syncing. With remove_data, also delete everything that came from the phone."""
    uid = current.user.id
    profile = await health.get_profile(db, uid)
    if remove_data:
        await db.execute(delete(HealthLog).where(HealthLog.owner_user_id == uid,
                                                 HealthLog.source != "manual"))
    profile.sync_source = None
    profile.last_synced_at = None
    profile.sync_origins = None
    await db.commit()
    return _profile_out(profile)
