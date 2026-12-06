"""Travel Agent runtime: trip forecasts, itineraries, packing proposals and trip reminders.

Everything the agent does outside its own trip records goes through the approval engine
(the packing list becomes tasks only after the user approves). Booking is a handoff: links
to provider sites, never a booking or a payment.
"""

import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import AutonomyLevel, ProposedAction
from app.core.config import get_settings
from app.core.logging import log
from app.integrations import open_meteo
from app.models import Approval, JobRun, SavedPlace, Task, Trip
from app.notifications.service import notify
from app.services import approvals, llm
from app.services.timeutil import user_zone, zone
from app.travel import budget, planner
from app.weather.rules import describe

JOB = "travel_check"
TRIP_PAGE = 200  # trips locked and checked per commit
SEVERE_CODES = {65, 67, 75, 82, 86, 95, 96, 99}
MAX_ITINERARY_DAYS = 21


# ---------- context ----------

async def home_place(db: AsyncSession, user_id: uuid.UUID) -> SavedPlace | None:
    return await db.scalar(
        select(SavedPlace).where(SavedPlace.owner_user_id == user_id)
        .order_by(SavedPlace.is_primary.desc(), SavedPlace.created_at).limit(1))


def local_today(trip: Trip, now: datetime) -> date:
    return now.astimezone(zone(trip.timezone)).date()


def nights(trip: Trip) -> int:
    return (trip.end_date - trip.start_date).days


def is_international(trip: Trip, home: SavedPlace | None) -> bool:
    if home is None:
        return True  # safer to suggest a passport than to forget one
    return planner.country_name(home.name) != planner.country_name(trip.destination)


def estimate_for(trip: Trip, home: SavedPlace | None) -> budget.Estimate:
    distance = (budget.distance_km(home.latitude, home.longitude, trip.latitude, trip.longitude)
                if home else None)
    return budget.estimate(nights=nights(trip), travellers=trip.travellers,
                           style=trip.budget_style, country_code=trip.country_code,
                           distance=distance, currency=get_settings().travel_currency)


# ---------- forecast ----------

async def trip_forecast(trip: Trip, now: datetime) -> dict[str, Any]:
    today = local_today(trip, now)
    window_end = today + timedelta(days=open_meteo.MAX_FORECAST_DAYS - 1)
    if trip.end_date < today:
        return {"status": "past", "days": []}
    if trip.start_date > window_end:
        available = trip.start_date - timedelta(days=open_meteo.MAX_FORECAST_DAYS - 1)
        return {"status": "too_far", "available_from": available.isoformat(), "days": []}
    start, end = max(trip.start_date, today), min(trip.end_date, window_end)
    try:
        days = await open_meteo.daily_range(trip.latitude, trip.longitude,
                                            start.isoformat(), end.isoformat())
    except open_meteo.WeatherError:
        return {"status": "unavailable", "days": []}
    return {
        "status": "ok",
        "partial": end < trip.end_date,
        "days": [{"date": d.date, "temp_min": d.temp_min, "temp_max": d.temp_max,
                  "rain_probability": d.precipitation_probability,
                  "weather_code": d.weather_code, "summary": describe(d.weather_code),
                  "severe": d.weather_code in SEVERE_CODES} for d in days],
    }


def _weather(forecast: dict[str, Any]) -> list[planner.DayWeather]:
    return [planner.DayWeather(d["date"], d["temp_min"], d["temp_max"], d["rain_probability"])
            for d in forecast.get("days", [])]


# ---------- itinerary ----------

class _DayPlan(BaseModel):
    title: str
    morning: str = ""
    afternoon: str = ""
    evening: str = ""


class _Itinerary(BaseModel):
    days: list[_DayPlan]


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def build_itinerary(trip: Trip, now: datetime, use_model: bool = True) -> None:
    """Fill trip.itinerary, from the model gateway when set up, else from the template."""
    dates = planner.trip_dates(trip.start_date, trip.end_date)[:MAX_ITINERARY_DAYS]
    forecast = await trip_forecast(trip, now)
    rainy = {d["date"] for d in forecast["days"] if d["rain_probability"] >= 60}

    if use_model and llm.is_configured("general"):
        weather_lines = "\n".join(
            f"{d['date']}: {d['summary']}, {round(d['temp_max'])}°/{round(d['temp_min'])}°, "
            f"rain {d['rain_probability']}%" for d in forecast["days"]) or "Not known yet."
        trip_text = (
            f"Destination: {trip.destination}\n"
            f"Dates: {dates[0].isoformat()} to {dates[-1].isoformat()} ({len(dates)} days)\n"
            f"Travellers: {trip.travellers}\nStyle: {budget.STYLES[trip.budget_style]}\n"
            f"Interests: {', '.join(planner.INTERESTS.get(i, i) for i in trip.interests) or 'any'}"
            f"\nNotes from the traveller: {trip.notes or 'none'}")
        try:
            plan = await llm.complete_json(
                "general",
                "You are the Travel Agent of a personal assistant. Write a realistic day-by-day "
                f"itinerary with exactly {len(dates)} days: the first day is arrival and the "
                "last day is travel home. Each day has a short title and short morning, "
                "afternoon and evening plans (under 20 words each). Use real, well-known "
                "places at the destination, and plan indoor options on rainy days. Don't "
                "include prices, bookings, links, phone numbers or addresses. "
                + llm.untrusted_rule("trip"),
                llm.untrusted("trip", trip_text) + f"\n\nForecast:\n{weather_lines}",
                _Itinerary,
            )
            if len(plan.days) != len(dates):
                raise llm.LLMError("Wrong number of days")
            trip.itinerary = [
                {"date": d.isoformat(), "title": _clip(p.title, 80),
                 "morning": _clip(p.morning, 200), "afternoon": _clip(p.afternoon, 200),
                 "evening": _clip(p.evening, 200)}
                for d, p in zip(dates, plan.days, strict=True)]
            trip.itinerary_generated_by = "llm"
            return
        except (llm.LLMError, llm.LLMNotConfigured) as exc:
            log.info("travel_itinerary_fallback", reason=type(exc).__name__)

    trip.itinerary = planner.template_itinerary(trip.destination, dates[0], dates[-1],
                                                trip.interests, rainy)
    trip.itinerary_generated_by = "template"


# ---------- packing list (Task Agent, via approval) ----------

class PackingPayload(BaseModel):
    trip_id: uuid.UUID
    destination: str = Field(min_length=1, max_length=200)
    pack: list[str] = Field(min_length=1, max_length=40)
    prep: list[str] = Field(default_factory=list, max_length=10)
    pack_due_at: AwareDatetime
    prep_due_at: AwareDatetime | None = None


async def _execute_packing(db: AsyncSession, user_id: uuid.UUID, approval_id: uuid.UUID,
                           raw: dict[str, Any]) -> dict:
    payload = PackingPayload.model_validate(raw)
    trip = await db.get(Trip, payload.trip_id)
    if trip is None or trip.owner_user_id != user_id:
        raise approvals.ApprovalError("This trip no longer exists")
    city = planner.short_name(payload.destination)
    items = [i.strip()[:120] for i in payload.pack if i.strip()]
    tasks = [Task(owner_user_id=user_id, title=f"Pack for {city}",
                  notes="\n".join(f"• {i}" for i in items), due_at=payload.pack_due_at,
                  source_agent="travel")]
    tasks += [Task(owner_user_id=user_id, title=p.strip()[:300], due_at=payload.prep_due_at,
                   source_agent="travel") for p in payload.prep if p.strip()]
    db.add_all(tasks)
    await db.flush()
    return {"task_ids": [str(t.id) for t in tasks]}


approvals.register("trip.packing_list", AutonomyLevel.L2_ACT, PackingPayload, _execute_packing)


async def propose_packing(db: AsyncSession, trip: Trip, now: datetime) -> Approval:
    if trip.packing_approval_id:
        existing = await db.get(Approval, trip.packing_approval_id)
        if existing and existing.status == "proposed" and existing.expires_at > now:
            return existing
    home = await home_place(db, trip.owner_user_id)
    forecast = await trip_forecast(trip, now)
    pack, prep = planner.packing_list(nights=nights(trip), interests=trip.interests,
                                      international=is_international(trip, home),
                                      weather=_weather(forecast))
    if not trip.stay_booked and nights(trip) > 0:
        prep.append(f"Book your stay in {planner.short_name(trip.destination)}")
    if not trip.flights_booked:
        prep.append(f"Book transport to {planner.short_name(trip.destination)}")

    tz = await user_zone(db, trip.owner_user_id)
    soon = now + timedelta(hours=1)
    pack_due = datetime.combine(trip.start_date - timedelta(days=1), time(18), tzinfo=tz)
    prep_due = datetime.combine(trip.start_date - timedelta(days=7), time(18), tzinfo=tz)
    pack_due = max(pack_due.astimezone(UTC), soon)
    prep_due = min(max(prep_due.astimezone(UTC), soon), pack_due)

    action = ProposedAction(
        action_type="trip.packing_list", level=AutonomyLevel.L2_ACT,
        summary=f"Add a packing list for {planner.short_name(trip.destination)} "
                f"({len(pack)} items) and {len(prep)} to-do{'s' if len(prep) != 1 else ''} "
                "to your tasks",
        payload={"trip_id": str(trip.id), "destination": trip.destination, "pack": pack,
                 "prep": prep[:10], "pack_due_at": pack_due.isoformat(),
                 "prep_due_at": prep_due.isoformat() if prep else None})
    approval = await approvals.create_proposal(db, trip.owner_user_id, "travel", action)
    trip.packing_approval_id = approval.id
    await db.commit()
    return approval


# ---------- reminders (worker job) ----------

def _booking_line(trip: Trip) -> str:
    missing = []
    if nights(trip) > 0 and not trip.stay_booked:
        missing.append("your stay")
    if not trip.flights_booked:
        missing.append("transport")
    if missing:
        return f"Not marked as booked yet: {' and '.join(missing)}."
    return "Everything is marked as booked."


async def _send_once(db: AsyncSession, trip: Trip, key: str, title: str, body: str,
                     now: datetime) -> bool:
    if key in trip.alerts_sent:
        return False
    await notify(db, trip.owner_user_id, "travel", title, body, now)
    trip.alerts_sent = [*trip.alerts_sent, key]
    return True


async def check_trip(db: AsyncSession, trip: Trip, now: datetime) -> int:
    city = planner.short_name(trip.destination)
    days_until = (trip.start_date - local_today(trip, now)).days
    sent = 0
    if 1 < days_until <= 7:
        body = _booking_line(trip)
        if not trip.packing_approval_id:
            body += " Personal AI Agent can make you a packing list in Travel."
        sent += await _send_once(db, trip, "week_before", f"{city} in {days_until} days", body,
                                 now)
    if days_until > 7 or trip.end_date < local_today(trip, now):
        return sent

    forecast = await trip_forecast(trip, now)
    by_date = {d["date"]: d for d in forecast["days"]}
    if days_until == 1:
        first = by_date.get(trip.start_date.isoformat())
        body = (f"Forecast: {first['summary'].lower()}, {round(first['temp_max'])}°/"
                f"{round(first['temp_min'])}°, {first['rain_probability']}% chance of rain."
                if first else "Have a good trip.")
        sent += await _send_once(db, trip, "day_before", f"{city} tomorrow", body, now)
    for d in forecast["days"]:
        if d["severe"]:
            when = date.fromisoformat(d["date"])
            sent += await _send_once(
                db, trip, f"weather:{d['date']}", f"{d['summary']} forecast in {city}",
                f"{when:%a %d %b}: {d['summary'].lower()}, {round(d['temp_max'])}°/"
                f"{round(d['temp_min'])}°. Check your plans for that day.", now)
    return sent


async def check_trips(db: AsyncSession, now: datetime) -> int:
    """Worker job: week-before and day-before reminders, and severe weather during trips."""
    job = await db.get(JobRun, JOB, with_for_update=True)
    every = timedelta(minutes=get_settings().travel_check_minutes)
    if job is None:
        job = JobRun(name=JOB)
        db.add(job)
    elif job.last_run_at and now - job.last_run_at < every:
        await db.rollback()
        return 0
    job.last_run_at = now
    await db.commit()  # claimed: another worker skips this run
    today = now.date()
    sent = 0
    after: uuid.UUID | None = None
    while True:  # every trip in range, a page at a time, not just the first 200
        page = select(Trip).where(Trip.end_date >= today - timedelta(days=1),
                                  Trip.start_date <= today + timedelta(days=8))
        if after is not None:
            page = page.where(Trip.id > after)
        trips = (await db.scalars(page.order_by(Trip.id).limit(TRIP_PAGE)
                                  .with_for_update(skip_locked=True))).all()
        if not trips:
            break
        after = trips[-1].id
        for trip in trips:
            trip_id = trip.id  # a rolled-back savepoint expires the row
            try:
                async with db.begin_nested():  # one trip's database error spoils no others
                    sent += await check_trip(db, trip, now)
            except Exception:  # noqa: BLE001 - one bad trip must not stop the others
                log.exception("travel_check_failed", trip_id=str(trip_id))
        await db.commit()
    return sent


async def next_trip(db: AsyncSession, user_id: uuid.UUID, today: date) -> Trip | None:
    return await db.scalar(
        select(Trip).where(Trip.owner_user_id == user_id, Trip.end_date >= today)
        .order_by(Trip.start_date).limit(1))
