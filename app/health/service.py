"""Health & Wellness Agent logic: summaries, tips, dose schedules and reminders.

Tips here come from fixed rules over the user's own numbers. Model tips, plain-words
logging, workout plans and the weekly report live in app.health.smart. Every tip is general
wellness advice, never a diagnosis or a dose.
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import log
from app.health.secure import unseal
from app.models import (
    Appointment,
    HealthLog,
    HealthProfile,
    JobRun,
    Medication,
    MedicationDose,
)
from app.notifications.service import notify
from app.services.timeutil import day_bounds, user_zone

AGENT = "health"
REMIND_WINDOW = timedelta(hours=2)  # a dose older than this when first seen gets no ping
FOLLOW_UP_AFTER = timedelta(hours=1)
MISSED_AFTER = timedelta(hours=12)
PLAN_EVERY = timedelta(minutes=15)
PLAN_JOB = "health_plan"
PLAN_PAGE = 500
BATCH = 200


# ---- profile ----------------------------------------------------------------------------

async def show_details(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """Alerts can show up on a lock screen, so they name a medicine or an appointment only
    when the person turned on "Show details in alerts". Otherwise they say what kind of
    thing is due, and the details are in the app."""
    return bool(await db.scalar(
        select(HealthProfile.alert_details).where(HealthProfile.user_id == user_id)))


async def get_profile(db: AsyncSession, user_id: uuid.UUID) -> HealthProfile:
    row = await db.get(HealthProfile, user_id)
    if row is None:
        row = HealthProfile(user_id=user_id, enabled=False, water_goal_ml=2000,
                            sleep_goal_min=480, exercise_goal_min=30, steps_goal=8000,
                            include_in_brief=True, ai_tips=False)
        db.add(row)
        await db.flush()
    return row


# ---- doses ------------------------------------------------------------------------------

def parse_hhmm(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def slots_for_day(med: Medication, day: date, tz: ZoneInfo) -> list[datetime]:
    """The UTC times this medicine is due on one local day."""
    if day < med.start_date or (med.end_date and day > med.end_date):
        return []
    if day.weekday() not in (med.weekdays or []):
        return []
    return sorted(datetime.combine(day, parse_hhmm(t), tz).astimezone(ZoneInfo("UTC"))
                  for t in med.times or [])


async def ensure_doses(db: AsyncSession, med: Medication, tz: ZoneInfo, now: datetime) -> None:
    """Create today's and tomorrow's dose rows (idempotent). Slots before the medicine was
    added are skipped, so adding one in the afternoon doesn't report the morning dose missed."""
    if not med.active:
        return
    today = now.astimezone(tz).date()
    rows = [{"owner_user_id": med.owner_user_id, "medication_id": med.id, "scheduled_at": at,
             "status": "pending"}
            for day in (today, today + timedelta(days=1))
            for at in slots_for_day(med, day, tz)
            if at >= med.created_at - timedelta(minutes=1)]
    if rows:
        await db.execute(insert(MedicationDose).values(rows)
                         .on_conflict_do_nothing(constraint="uq_medication_doses_slot"))


async def clear_future_doses(db: AsyncSession, med: Medication, now: datetime) -> None:
    """After a schedule change: drop pending doses still to come; they're made again."""
    await db.execute(MedicationDose.__table__.delete().where(
        MedicationDose.medication_id == med.id, MedicationDose.status == "pending",
        MedicationDose.scheduled_at > now))


async def replan_for_zone(db: AsyncSession, user_id: uuid.UUID, tz: ZoneInfo,
                          now: datetime) -> None:
    """The user's time zone changed: doses still to come were placed for the old one, so
    plan them again (else both the old and the new times would remind)."""
    meds = (await db.scalars(select(Medication).where(
        Medication.owner_user_id == user_id, Medication.active.is_(True)))).all()
    for med in meds:
        await clear_future_doses(db, med, now)
        await ensure_doses(db, med, tz, now)


async def record_dose(db: AsyncSession, dose: MedicationDose, status: str,
                      now: datetime) -> None:
    """Mark a dose taken or skipped; taking one counts down the pills and may warn."""
    was_taken = dose.status == "taken"
    dose.status = status
    dose.taken_at = now if status == "taken" else None
    med = await db.get(Medication, dose.medication_id)
    if med is None or med.pills_left is None:
        return
    if status == "taken" and not was_taken:
        med.pills_left = max(0, med.pills_left - 1)
    elif was_taken and status != "taken":
        med.pills_left += 1
    if (med.refill_at is not None and med.pills_left <= med.refill_at
            and not med.refill_warned and med.active):
        med.refill_warned = True
        if await show_details(db, med.owner_user_id):
            name = unseal(med.name_enc, med.owner_user_id) or "your medicine"
            await notify(db, med.owner_user_id, AGENT, f"Time to refill {name}",
                         f"{med.pills_left} left.", now)
        else:
            await notify(db, med.owner_user_id, AGENT, "Time to refill a medicine",
                         f"{med.pills_left} left. Open Health to see which one.", now)


# ---- worker job -------------------------------------------------------------------------

async def _plan(db: AsyncSession, now: datetime) -> None:
    job = await db.get(JobRun, PLAN_JOB, with_for_update=True)
    if job is None:
        job = JobRun(name=PLAN_JOB)
        db.add(job)
    elif job.last_run_at and now - job.last_run_at < PLAN_EVERY:
        return
    job.last_run_at = now
    zones: dict[uuid.UUID, ZoneInfo] = {}
    after: uuid.UUID | None = None
    while True:  # every active medicine, a page at a time: none is left unplanned
        page = select(Medication).where(Medication.active.is_(True))
        if after is not None:
            page = page.where(Medication.id > after)
        meds = (await db.scalars(page.order_by(Medication.id).limit(PLAN_PAGE))).all()
        if not meds:
            break
        after = meds[-1].id
        for med in meds:
            med_id = med.id  # a rolled-back savepoint expires the row
            if med.owner_user_id not in zones:
                zones[med.owner_user_id] = await user_zone(db, med.owner_user_id)
            try:
                # A savepoint each: a database error in one schedule would otherwise leave
                # the session unusable, and every later medicine (and the commit) would fail.
                async with db.begin_nested():
                    await ensure_doses(db, med, zones[med.owner_user_id], now)
            except Exception:  # noqa: BLE001 - one bad schedule mustn't stop the others
                log.exception("health_plan_failed", medication_id=str(med_id))


async def _dose_reminders(db: AsyncSession, now: datetime) -> int:
    sent = 0
    due = (await db.execute(
        select(MedicationDose, Medication)
        .join(Medication, Medication.id == MedicationDose.medication_id)
        .where(MedicationDose.status == "pending", MedicationDose.reminded_at.is_(None),
               MedicationDose.scheduled_at <= now, Medication.active.is_(True))
        .order_by(MedicationDose.scheduled_at).limit(BATCH)
        .with_for_update(of=MedicationDose, skip_locked=True))).all()
    for dose, med in due:
        dose.reminded_at = now
        if now - dose.scheduled_at > REMIND_WINDOW:
            continue  # the worker was down; a late ping is worse than none
        # The user chose this time, so it goes even in quiet hours.
        if await show_details(db, med.owner_user_id):
            name = unseal(med.name_enc, med.owner_user_id) or "your medicine"
            dose_text = unseal(med.dose_enc, med.owner_user_id)
            await notify(db, med.owner_user_id, AGENT, f"Time for {name}",
                         f"{dose_text}. Mark it taken in Health." if dose_text
                         else "Mark it taken in Health.", now, urgent=True)
        else:
            await notify(db, med.owner_user_id, AGENT, "Time for your medicine",
                         "Open Health to see which one and mark it taken.", now, urgent=True)
        sent += 1

    late = (await db.execute(
        select(MedicationDose, Medication)
        .join(Medication, Medication.id == MedicationDose.medication_id)
        .where(MedicationDose.status == "pending", MedicationDose.followed_up_at.is_(None),
               MedicationDose.scheduled_at <= now - FOLLOW_UP_AFTER,
               MedicationDose.scheduled_at > now - MISSED_AFTER,
               Medication.missed_alert.is_(True), Medication.active.is_(True))
        .limit(BATCH).with_for_update(of=MedicationDose, skip_locked=True))).all()
    for dose, med in late:
        dose.followed_up_at = now
        tz = await user_zone(db, med.owner_user_id)
        due = f"{dose.scheduled_at.astimezone(tz):%H:%M}"
        if await show_details(db, med.owner_user_id):
            name = unseal(med.name_enc, med.owner_user_id) or "your medicine"
            await notify(db, med.owner_user_id, AGENT, f"Did you take {name}?",
                         f"It was due at {due}.", now)
        else:
            await notify(db, med.owner_user_id, AGENT, "Did you take your medicine?",
                         f"A dose was due at {due}. Open Health to mark it.", now)
        sent += 1

    await db.execute(update(MedicationDose)
                     .where(MedicationDose.status == "pending",
                            MedicationDose.scheduled_at <= now - MISSED_AFTER)
                     .values(status="missed"))
    return sent


def day_before_due(starts_at: datetime, tz: ZoneInfo, now: datetime) -> bool:
    """The evening-before reminder goes at 18:00 local the day before (or straight away if
    the appointment was added later than that)."""
    local_day = starts_at.astimezone(tz).date()
    evening = datetime.combine(local_day - timedelta(days=1), time(18, 0), tz)
    return now >= evening


async def _appointment_reminders(db: AsyncSession, now: datetime) -> int:
    sent = 0
    rows = (await db.scalars(
        select(Appointment)
        .where(Appointment.status == "upcoming", Appointment.starts_at > now,
               Appointment.starts_at <= now + timedelta(hours=30),
               Appointment.hour_before_sent.is_(False),
               # Leave out ones with nothing to send yet (evening note sent, hour not near):
               # they'd fill the batch every tick and crowd out the ones that are due.
               or_(Appointment.day_before_sent.is_(False),
                   Appointment.starts_at <= now + timedelta(hours=1)))
        .order_by(Appointment.starts_at)
        .limit(BATCH).with_for_update(skip_locked=True))).all()
    for appt in rows:
        tz = await user_zone(db, appt.owner_user_id)
        details = await show_details(db, appt.owner_user_id)
        title = (unseal(appt.title_enc, appt.owner_user_id) or "Appointment") if details \
            else "health appointment"
        place = unseal(appt.place_enc, appt.owner_user_id) if details else None
        at = appt.starts_at.astimezone(tz)
        where = f" · {place}" if place else ""
        more = "" if details else " Open Health for the details."
        if appt.starts_at - now <= timedelta(hours=1):
            appt.hour_before_sent = appt.day_before_sent = True
            await notify(db, appt.owner_user_id, AGENT,
                         f"In 1 hour: {title}" if details else "Health appointment in 1 hour",
                         f"At {at:%H:%M}{where}.{more}", now, urgent=True)
            sent += 1
        elif not appt.day_before_sent and day_before_due(appt.starts_at, tz, now):
            appt.day_before_sent = True
            when = "Tomorrow" if at.date() > now.astimezone(tz).date() else "Today"
            notes = unseal(appt.notes_enc, appt.owner_user_id) if details else None
            await notify(db, appt.owner_user_id, AGENT, f"{when}: {title}",
                         f"{at:%a %d %b, %H:%M}{where}." + (f" {notes}" if notes else "") + more,
                         now)
            sent += 1
    return sent


async def health_due(db: AsyncSession, now: datetime) -> int:
    """Worker job: plan doses a day ahead, send dose and appointment reminders."""
    await _plan(db, now)
    sent = await _dose_reminders(db, now)
    sent += await _appointment_reminders(db, now)
    await db.commit()
    return sent


# ---- summaries --------------------------------------------------------------------------

@dataclass
class DayTotals:
    water_ml: float
    exercise_min: float
    sleep_min: float | None
    steps: float = 0.0


async def totals(db: AsyncSession, user_id: uuid.UUID, start: datetime,
                  end: datetime) -> DayTotals:
    rows = (await db.execute(
        select(HealthLog.kind, func.sum(HealthLog.amount))
        .where(HealthLog.owner_user_id == user_id, HealthLog.logged_at >= start,
               HealthLog.logged_at < end, HealthLog.kind.in_(("water", "exercise", "steps")))
        .group_by(HealthLog.kind))).all()
    sums = {k: float(v or 0) for k, v in rows}
    # Sleep counts for the day you woke up; with two entries (a nap), the longest one.
    sleep = await db.scalar(
        select(func.max(HealthLog.amount))
        .where(HealthLog.owner_user_id == user_id, HealthLog.kind == "sleep",
               HealthLog.logged_at >= start, HealthLog.logged_at < end))
    return DayTotals(sums.get("water", 0.0), sums.get("exercise", 0.0),
                     float(sleep) if sleep is not None else None, sums.get("steps", 0.0))


async def week(db: AsyncSession, user_id: uuid.UUID, now: datetime) -> list[dict[str, Any]]:
    tz = await user_zone(db, user_id)
    out = []
    for back in range(6, -1, -1):
        start, end = day_bounds(now - timedelta(days=back), tz)
        t = await totals(db, user_id, start, end)
        out.append({"date": (now - timedelta(days=back)).astimezone(tz).date().isoformat(),
                    "water_ml": t.water_ml, "exercise_min": t.exercise_min,
                    "sleep_min": t.sleep_min, "steps": t.steps})
    return out


def tips(profile: HealthProfile, today: DayTotals, last_week: list[dict[str, Any]],
         local_now: datetime) -> list[dict[str, str]]:
    """Up to three general wellness nudges from fixed rules. Never medical advice."""
    out: list[dict[str, str]] = []
    # Water: compare with an even pace between 08:00 and 22:00.
    hour = local_now.hour + local_now.minute / 60
    pace = min(max((hour - 8) / 14, 0), 1) * profile.water_goal_ml
    behind = pace - today.water_ml
    if behind >= 400:
        out.append({"key": "water", "title": "Have a glass of water",
                    "why": f"You’re about {int(round(behind, -1))} ml behind your goal for "
                           "this time of day."})
    nights = [d["sleep_min"] for d in last_week if d["sleep_min"] is not None]
    short = [m for m in nights if m < min(profile.sleep_goal_min, 420)]
    if len(nights) >= 3 and len(short) >= 3:
        out.append({"key": "sleep", "title": "Try an earlier night",
                    "why": f"{len(short)} of the last {len(nights)} nights you logged were "
                           "under 7 hours."})
    if all(d["exercise_min"] == 0 for d in last_week[-3:]) and len(last_week) >= 3:
        out.append({"key": "exercise", "title": "Fit in a short walk",
                    "why": "No exercise logged in the last 3 days. Even 10 minutes counts."})
    return out[:3]
