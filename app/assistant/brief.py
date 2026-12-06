"""The morning brief: one message that combines all seven agents.

Built from data the agents already have, with no model needed. Each section is
independent: if one source fails (Google is down, no place saved), that section is left
out and the rest of the brief still goes.
"""

import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import log
from app.email_agent import service as email_service
from app.health import service as health_service
from app.health.secure import unseal
from app.integrations import connections as integrations
from app.integrations import open_meteo
from app.models import (
    Appointment,
    Approval,
    AssistantSettings,
    DailyBrief,
    HealthProfile,
    Medication,
    MedicationDose,
    Profile,
    User,
)
from app.models.phase7 import BRIEF_SECTIONS
from app.news import service as news_service
from app.notifications.service import notify
from app.services import tasks as task_service
from app.services.timeutil import day_bounds, zone
from app.travel import planner
from app.travel import service as travel_service
from app.weather import service as weather_service

SEND_WINDOW = timedelta(hours=3)  # after a late start, skip the day rather than send at noon


@dataclass
class Section:
    key: str
    agent: str
    title: str
    lines: list[str]
    highlight: str = ""  # a few words for the headline


@dataclass
class Brief:
    date: str
    headline: str
    sections: list[Section] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"date": self.date, "headline": self.headline,
                "sections": [asdict(s) for s in self.sections]}

    def as_text(self) -> str:
        parts = [self.headline, ""]
        for s in self.sections:
            parts.append(f"{s.title}")
            parts += [f"• {line}" for line in s.lines]
            parts.append("")
        return "\n".join(parts).strip()


async def get_settings_row(db: AsyncSession, user_id: uuid.UUID) -> AssistantSettings:
    row = await db.get(AssistantSettings, user_id)
    if row is None:
        row = AssistantSettings(user_id=user_id, brief_enabled=True, brief_time=time(7, 0),
                                brief_sections=list(BRIEF_SECTIONS))
        db.add(row)
        await db.flush()
    return row


def _hhmm(dt: datetime, tz: ZoneInfo) -> str:
    return dt.astimezone(tz).strftime("%H:%M")


async def _tasks(db: AsyncSession, user_id: uuid.UUID, now: datetime, tz: ZoneInfo) -> Section:
    counts = await task_service.summary(db, user_id)
    # Calendar copies are listed as events below, not again as tasks.
    today = [t for t in await task_service.list_tasks(db, user_id, "today")
             if t.status == "open" and t.external_source is None]
    start, end = day_bounds(now, tz)
    try:
        status, events = await integrations.todays_events(db, user_id, start, end)
    except Exception:  # noqa: BLE001 - the calendar is optional in a brief
        status, events = "error", []
    lines = []
    if today:
        timed = sorted((t for t in today if t.due_at), key=lambda t: t.due_at)
        first = ", ".join(f"{t.title} ({_hhmm(t.due_at, tz)})" for t in timed[:3])
        lines.append(f"{len(today)} due today" + (f": {first}" if first else ""))
    else:
        lines.append("Nothing due today")
    if counts["overdue"]:
        lines.append(f"{counts['overdue']} overdue")
    if status == "connected" and events:
        timed = [e for e in events if not e.all_day]
        shown = ", ".join(f"{e.title} ({datetime.fromisoformat(e.start).astimezone(tz):%H:%M})"
                          for e in timed[:3])
        lines.append(f"{len(events)} calendar event{'s' if len(events) != 1 else ''}"
                     + (f": {shown}" if shown else ""))
    highlight = f"{len(today)} task{'s' if len(today) != 1 else ''} today" if today else ""
    if counts["overdue"]:
        highlight = (highlight + ", " if highlight else "") + f"{counts['overdue']} overdue"
    return Section("tasks", "task", "Tasks", lines, highlight)


async def _weather(db: AsyncSession, user_id: uuid.UUID) -> Section | None:
    place = await weather_service.get_place(db, user_id, None)
    if place is None:
        return None
    view = weather_service.forecast_view(place, await open_meteo.forecast(place.latitude,
                                                                          place.longitude))
    today = view["daily"][0] if view["daily"] else None
    cur = view["current"]
    line = f"{place.label}: {cur['summary'].lower()}, {round(cur['temperature'])}° now"
    if today:
        line += (f", high {round(today['temp_max'])}° / low {round(today['temp_min'])}°, "
                 f"{today['precipitation_probability']}% chance of rain")
    lines = [line]
    lines += [w["title"] for w in view["warnings"][:2]]
    highlight = view["warnings"][0]["title"].lower() if view["warnings"] else ""
    return Section("weather", "weather", "Weather", lines, highlight)


async def _email(db: AsyncSession, user_id: uuid.UUID) -> Section | None:
    data = await email_service.overview(db, user_id)
    if data["status"] != "active":
        return None
    c = data["counts"]
    lines = [f"{c['needs_reply']} need a reply · {c['bills']} bills · {c['updates']} updates "
             "this week"]
    highlight = f"{c['needs_reply']} email{'s' if c['needs_reply'] != 1 else ''} to answer" \
        if c["needs_reply"] else ""
    return Section("email", "email", "Email", lines, highlight)


async def _news(db: AsyncSession, user_id: uuid.UUID, now: datetime) -> Section | None:
    rows = await news_service.ranked(db, user_id, now, limit=3, summaries=False)
    if not rows:
        return None
    return Section("news", "news", "News", [s.title for s, _ in rows])


async def _travel(db: AsyncSession, user_id: uuid.UUID, now: datetime,
                  tz: ZoneInfo) -> Section | None:
    today = now.astimezone(tz).date()
    trip = await travel_service.next_trip(db, user_id, today)
    if trip is None or (trip.start_date - today).days > 14:
        return None
    city = planner.short_name(trip.destination)
    days = (trip.start_date - today).days
    when = ("today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"
            if days > 0 else "now")
    line = f"{city} {when}" if days >= 0 else f"In {city} now"
    missing = [x for x, booked in (("transport", trip.flights_booked),
                                   ("stay", trip.stay_booked or travel_service.nights(trip) == 0))
               if not booked]
    lines = [line + (f" · {' and '.join(missing)} not booked" if missing else "")]
    return Section("travel", "travel", "Travel", lines, f"{city} {when}")


async def _health(db: AsyncSession, user_id: uuid.UUID, now: datetime,
                  tz: ZoneInfo, names: bool = True) -> Section | None:
    """Only when the user turned the agent on and chose to see it in the brief.
    `names=False` (for the AI model): times and counts only, no medicine or appointment
    names, as the Health page promises."""
    profile = await db.get(HealthProfile, user_id)
    if profile is None or not profile.enabled or not profile.include_in_brief:
        return None
    start, end = day_bounds(now, tz)
    lines: list[str] = []
    doses = (await db.execute(
        select(MedicationDose.scheduled_at, Medication.name_enc)
        .join(Medication, Medication.id == MedicationDose.medication_id)
        .where(MedicationDose.owner_user_id == user_id, MedicationDose.scheduled_at >= start,
               MedicationDose.scheduled_at < end)
        .order_by(MedicationDose.scheduled_at))).all()
    if doses:
        shown = ", ".join(
            (f"{unseal(name, user_id) or 'medicine'} {_hhmm(at, tz)}" if names else _hhmm(at, tz))
            for at, name in doses[:4])
        lines.append(f"{len(doses)} dose{'s' if len(doses) != 1 else ''} today: {shown}")
    t = await health_service.totals(db, user_id, start, end)
    if t.sleep_min is not None:
        lines.append(f"Slept {int(t.sleep_min // 60)} h {int(t.sleep_min % 60)} m")
    appt = await db.scalar(
        select(Appointment).where(Appointment.owner_user_id == user_id,
                                  Appointment.status == "upcoming",
                                  Appointment.starts_at > now,
                                  Appointment.starts_at <= now + timedelta(days=2))
        .order_by(Appointment.starts_at).limit(1))
    if appt:
        title = (unseal(appt.title_enc, user_id) if names else None) or "Appointment"
        lines.append(f"{title} {appt.starts_at.astimezone(tz):%a %H:%M}")
    if not lines:
        return None
    highlight = f"{len(doses)} medicine dose{'s' if len(doses) != 1 else ''}" if doses else ""
    return Section("health", "health", "Health", lines, highlight)


async def _approvals(db: AsyncSession, user_id: uuid.UUID, now: datetime) -> Section | None:
    waiting = await db.scalar(select(func.count()).select_from(Approval).where(
        Approval.owner_user_id == user_id, Approval.status == "proposed",
        Approval.expires_at > now))
    if not waiting:
        return None
    return Section("approvals", "notification", "Waiting for you",
                   [f"{waiting} action{'s' if waiting != 1 else ''} need your OK in Approvals"],
                   f"{waiting} to approve")


async def build(db: AsyncSession, user_id: uuid.UUID, now: datetime,
                include_health: bool = True, for_model: bool = False) -> Brief:
    """Today's brief. For the AI model (`for_model`), health shows only if the user turned
    on AI tips for Health (`include_health`), and then only times and counts: medicine and
    appointment names never reach the model."""
    profile = await db.get(Profile, user_id)
    tz = zone(profile.timezone if profile else None)
    settings = await get_settings_row(db, user_id)
    wanted = set(settings.brief_sections)
    makers = {
        "tasks": lambda: _tasks(db, user_id, now, tz),
        "weather": lambda: _weather(db, user_id),
        "email": lambda: _email(db, user_id),
        "news": lambda: _news(db, user_id, now),
        "travel": lambda: _travel(db, user_id, now, tz),
    }
    sections: list[Section] = []
    for key in BRIEF_SECTIONS:
        if key not in wanted:
            continue
        try:
            section = await makers[key]()
        except Exception:  # noqa: BLE001 - one failing source mustn't stop the brief
            log.warning("brief_section_failed", section=key)
            continue
        if section:
            sections.append(section)
    try:
        health = (await _health(db, user_id, now, tz, names=not for_model)
                  if include_health else None)
    except Exception:  # noqa: BLE001 - same rule as the other sections
        log.warning("brief_section_failed", section="health")
        health = None
    if health:
        sections.append(health)
    approvals = await _approvals(db, user_id, now)
    if approvals:
        sections.insert(0, approvals)

    local = now.astimezone(tz)
    bits = [s.highlight for s in sections if s.highlight][:3]
    headline = (f"{local:%A}: " + " · ".join(bits)) if bits else f"{local:%A}: a quiet day ahead"
    return Brief(local.date().isoformat(), headline[:300], sections)


async def send(db: AsyncSession, user_id: uuid.UUID, now: datetime,
               brief: Brief | None = None, requested: bool = False) -> Brief:
    """Store today's brief (replacing an earlier one today) and notify. Doesn't commit.

    `requested`: the user tapped "Send me one now", so it isn't held for quiet hours.
    """
    brief = brief or await build(db, user_id, now)
    day = datetime.fromisoformat(brief.date).date()
    row = await db.scalar(select(DailyBrief).where(DailyBrief.user_id == user_id,
                                                   DailyBrief.brief_date == day))
    if row is None:
        row = DailyBrief(user_id=user_id, brief_date=day)
        db.add(row)
    row.headline = brief.headline
    row.sections = [asdict(s) for s in brief.sections]
    await notify(db, user_id, "brief", "Your morning brief", brief.as_text(), now,
                 urgent=requested)
    return brief


async def briefs_due(db: AsyncSession, now: datetime) -> int:
    """Worker job: each user's brief once a day, at their local brief time."""
    rows = (await db.execute(
        select(User.id, Profile.timezone, AssistantSettings.brief_enabled,
               AssistantSettings.brief_time)
        .outerjoin(Profile, Profile.user_id == User.id)
        .outerjoin(AssistantSettings, AssistantSettings.user_id == User.id)
        # Off is decided here, not row by row in Python: no settings row means on.
        .where(User.status == "active", AssistantSettings.brief_enabled.is_not(False)))).all()
    sent = 0
    # Plain values only, and a commit per user: one failed brief is rolled back on its own
    # (so it's tried again next tick) without touching the others.
    for user_id, tz_name, enabled, brief_time in rows:
        if enabled is False:
            continue
        at = brief_time or time(7, 0)
        local = now.astimezone(zone(tz_name))
        due = datetime.combine(local.date(), at, tzinfo=local.tzinfo)
        if not (due <= local < due + SEND_WINDOW):
            continue
        if not await _claim_day(db, user_id, local.date(), now):
            continue  # already sent today (or being sent)
        try:
            await send(db, user_id, now)
            await db.commit()
            sent += 1
        except Exception:  # noqa: BLE001
            log.exception("brief_failed", user_id=str(user_id))
            await db.rollback()
            # Building the brief can commit part-way (a Google token refresh does), which
            # keeps the empty placeholder; remove it so the next tick tries again.
            await db.execute(delete(DailyBrief).where(
                DailyBrief.user_id == user_id, DailyBrief.brief_date == local.date(),
                DailyBrief.headline == ""))
            await db.commit()
    await db.commit()
    return sent


# An empty placeholder this old was left by a crash mid-send, not a send in progress.
STALE_PLACEHOLDER = timedelta(minutes=10)


async def _claim_day(db: AsyncSession, user_id: uuid.UUID, day: date, now: datetime) -> bool:
    """Reserve today's brief for this user: an empty placeholder row, unique per day."""
    try:
        async with db.begin_nested():
            db.add(DailyBrief(user_id=user_id, brief_date=day, headline="", sections=[],
                              created_at=now))
        return True
    except IntegrityError:
        pass
    row = await db.scalar(select(DailyBrief).where(
        DailyBrief.user_id == user_id, DailyBrief.brief_date == day).with_for_update())
    if row is not None and row.headline == "" and row.created_at < now - STALE_PLACEHOLDER:
        row.created_at = now  # take it over
        return True
    return False
