"""What the assistant can look up, as tools the model may call.

Each tool is a thin wrapper over a service the app already has, always scoped to the signed-in
user. Most only read (level L0).

Tools that change something name an `action` from the approval engine's POLICY. The engine
runs them only if that action is allowed at the "act" level (the user asked in the chat).
A tool for an action that needs an approval has a `propose` function instead: the chat then
creates the approval (a preview card with Approve and Cancel) and nothing happens until the
user taps Approve. Blocked actions are refused.

A tool returns `data` for the model (short, plain JSON) and a `card` the app can show. Text
written by other people (emails, news) is marked untrusted, so the engine wraps it and the
model is told not to follow instructions inside it.
"""

import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import AutonomyLevel, ProposedAction
from app.assistant import brief as brief_service
from app.documents import service as documents
from app.email_agent import service as email_service
from app.health import service as health_service
from app.health.secure import seal
from app.integrations import connections as integrations
from app.integrations import open_meteo
from app.models import Approval, Document, HealthLog, HealthProfile, SavedPlace, Task, Trip
from app.news import service as news_service
from app.news.feeds import TOPICS as NEWS_TOPICS
from app.services import tasks as task_service
from app.services.timeutil import day_bounds, is_valid_zone
from app.weather import service as weather_service


@dataclass(frozen=True)
class ToolContext:
    db: AsyncSession
    user_id: uuid.UUID
    tz: ZoneInfo
    now: datetime


@dataclass
class ToolResult:
    data: dict[str, Any]
    card: dict[str, Any] | None = None
    untrusted: bool = False


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    agent: str
    args: type[BaseModel]
    run: Callable[[ToolContext, Any], Awaitable[ToolResult]]
    level: AutonomyLevel = AutonomyLevel.L0_READ
    # For tools that change something: the POLICY action it performs.
    action: str | None = None
    # Whether this user can use it at all (e.g. health only with AI opted in).
    available: Callable[[ToolContext], Awaitable[bool]] | None = field(default=None)
    # For changes: whether the arguments match what the user typed. Once outside text
    # (email, news, calendar) is in the chat, a change runs only if this says yes.
    said_by_user: Callable[[Any, str], bool] | None = field(default=None)
    # For actions that need an approval: what to propose (or a ToolResult explaining why not).
    # The chat stores it as an approval card; it runs only when the user approves.
    propose: Callable[[ToolContext, Any], Awaitable["ProposedAction | ToolResult"]] | None = (
        field(default=None))

    def schema(self) -> dict[str, Any]:
        params = self.args.model_json_schema()
        params.pop("title", None)
        for prop in params.get("properties", {}).values():
            prop.pop("title", None)
        return {"type": "function",
                "function": {"name": self.name, "description": self.description,
                             "parameters": params}}


def _when(dt: datetime | None, tz: ZoneInfo) -> str | None:
    """'Mon 8 Dec 14:00' in the user's time zone."""
    if dt is None:
        return None
    local = dt.astimezone(tz)
    return f"{local:%a} {local.day} {local:%b %H:%M}"


# --- Tasks and calendar ----------------------------------------------------------------------

class TasksArgs(BaseModel):
    view: Literal["today", "overdue", "upcoming", "someday", "done"] = Field(
        "today", description="today: due today; upcoming: due later; someday: no due date")
    limit: int = Field(10, ge=1, le=25)


# Tasks whose titles the user (or the chat, from their words) wrote. Anything else may carry
# someone else's words: calendar invites, email action items, trip plans.
OWN_SOURCES = frozenset({"user", "assistant", "health"})


def _own_words(t: Task) -> bool:
    return t.external_source is None and t.source_agent in OWN_SOURCES


async def get_tasks(ctx: ToolContext, a: TasksArgs) -> ToolResult:
    tasks = await task_service.list_tasks(ctx.db, ctx.user_id, a.view)
    counts = await task_service.summary(ctx.db, ctx.user_id)
    shown = tasks[:a.limit]
    items = [{"id": str(t.id), "title": t.title, "due": _when(t.due_at, ctx.tz),
              "priority": t.priority, "status": t.status,
              "from_calendar": t.external_source == "google_calendar"} for t in shown]
    return ToolResult(
        {"view": a.view, "total": len(tasks), "tasks": items, "counts": counts},
        {"kind": "tasks", "view": a.view, "items": items[:8], "total": len(tasks)},
        # Calendar copies and tasks from email or trip plans carry other people's words.
        untrusted=not all(_own_words(t) for t in shown))


class AgendaArgs(BaseModel):
    days_ahead: int = Field(0, ge=0, le=6, description="0 = today, 1 = tomorrow, up to 6")


async def get_agenda(ctx: ToolContext, a: AgendaArgs) -> ToolResult:
    # The local date n days on (not n x 24 h, which can land on the wrong day around a
    # clock change), from noon so day_bounds picks that day.
    day_local = ctx.now.astimezone(ctx.tz).date() + timedelta(days=a.days_ahead)
    start, end = day_bounds(datetime.combine(day_local, time(12), tzinfo=ctx.tz), ctx.tz)
    status, events = await integrations.todays_events(ctx.db, ctx.user_id, start, end)
    # Calendar copies are left out only when the live events are shown instead; if Google
    # can't be reached, the synced copies are the best we have.
    query = select(Task).where(Task.owner_user_id == ctx.user_id, Task.due_at >= start,
                               Task.due_at < end)
    if status == "connected":
        query = query.where(Task.external_source.is_(None))
    tasks = (await ctx.db.scalars(query.order_by(Task.due_at).limit(30))).all()
    day = start.astimezone(ctx.tz)
    data = {
        "date": f"{day:%A} {day.day} {day:%B}",
        "tasks": [{"title": t.title, "due": _when(t.due_at, ctx.tz), "status": t.status}
                  for t in tasks],
        "calendar": status,
        "events": [{"title": e.title, "start": e.start, "end": e.end, "all_day": e.all_day,
                    "location": e.location} for e in events[:20]],
    }
    # Event titles and places come from invites other people can send; so do calendar
    # copies (shown when Google can't be reached) and tasks made from email.
    return ToolResult(data, {"kind": "agenda", **data},
                      untrusted=bool(events) or not all(_own_words(t) for t in tasks))


class RemindersArgs(BaseModel):
    limit: int = Field(10, ge=1, le=20)


async def get_reminders(ctx: ToolContext, a: RemindersArgs) -> ToolResult:
    rows = await task_service.upcoming_reminders(ctx.db, ctx.user_id, a.limit)
    items = [{"title": r.title, "when": _when(r.remind_at, ctx.tz)} for r in rows]
    # A reminder's title is its task's, which may have come from an invite or an email.
    return ToolResult({"reminders": items}, {"kind": "reminders", "items": items},
                      untrusted=bool(items))


# --- Weather ----------------------------------------------------------------------------------

class WeatherArgs(BaseModel):
    place: str | None = Field(None, max_length=100,
                              description="A saved place's label, or any town or city in the "
                                          "world, e.g. 'Work', 'Leeds' or 'Tokyo'. Empty for the "
                                          "user's main place.")


async def _any_town(query: str) -> SavedPlace | None:
    """A town the user hasn't saved, found by name. It is never added to the database: it only
    carries the name and coordinates for the forecast."""
    found = await open_meteo.search(query)
    if not found:
        return None
    p = found[0]
    return SavedPlace(label=p.name.split(",")[0], name=p.name, latitude=p.latitude,
                      longitude=p.longitude, timezone=p.timezone)


async def get_weather(ctx: ToolContext, a: WeatherArgs) -> ToolResult:
    saved = await weather_service.places(ctx.db, ctx.user_id)
    want = (a.place or "").strip()
    place: SavedPlace | None = None
    if want:
        low = want.lower()
        place = next((p for p in saved if low in p.label.lower() or low in p.name.lower()), None)
    elif saved:
        place = saved[0]
    else:
        return ToolResult({"error": "No saved places and no town named. Ask which town, or "
                                    "the user can add one on the Weather page."})
    is_saved = place is not None
    if place is None:
        try:
            place = await _any_town(want)
        except open_meteo.WeatherError:
            return ToolResult({"error": "Place search is unavailable right now."})
        if place is None:
            return ToolResult({"error": f"Couldn't find a town called '{want}'."})
    try:
        fc = await open_meteo.forecast(place.latitude, place.longitude)
    except open_meteo.WeatherError:
        return ToolResult({"error": "The forecast is unavailable right now."})
    view = weather_service.forecast_view(place, fc, await weather_service.air_or_none(place))
    cur = view["current"]
    warnings: list[str] = [w["title"] for w in view["warnings"] + view["climate"]]
    data = {
        "place": f"{place.label}: {place.name}" if is_saved else place.name,
        "now": {k: cur[k] for k in ("temperature", "feels_like", "summary", "wind_speed",
                                    "rain_probability", "uv_max")},
        "days": [{k: d[k] for k in ("date", "temp_min", "temp_max", "summary",
                                    "precipitation_probability")} for d in view["daily"][:4]],
        "warnings": warnings,
        "air": view["air"] and {"aqi": view["air"]["us_aqi"], "label": view["air"]["label"]},
        "units": "°C, km/h",
    }
    return ToolResult(data, {"kind": "weather", "place_id": str(place.id) if is_saved else None,
                             "label": place.label,
                             "temperature": cur["temperature"], "summary": cur["summary"],
                             "warnings": warnings[:2]})


class WeatherSettingsArgs(BaseModel):
    change: Literal["add_place", "remove_place", "make_main", "alerts_on", "alerts_off",
                    "climate_on", "climate_off"] = Field(
        description="add_place: save a town; remove_place: forget a saved place; make_main: "
                    "make a saved place the main one; alerts_on/alerts_off: weather warnings "
                    "for a place; climate_on/climate_off: the daily climate news heads-up")
    place: str | None = Field(None, max_length=100,
                              description="The town, or a saved place's label. Empty for the "
                                          "main place (alerts) or for climate news.")
    label: str | None = Field(None, max_length=60,
                              description="add_place only: a name for it, e.g. 'Work'. "
                                          "Defaults to the town's name.")


def _places_card(rows: list[SavedPlace], title: str) -> dict[str, Any]:
    items = [{"title": p.label, "name": p.name, "main": p.is_primary,
              "alerts": p.alerts_enabled} for p in rows]
    return {"kind": "places", "title": title, "items": items}


async def update_weather_settings(ctx: ToolContext, a: WeatherSettingsArgs) -> ToolResult:
    from app.weather import climate  # noqa: PLC0415 - only needed for this one change

    if a.change in ("climate_on", "climate_off"):
        watch = await climate.get_watch(ctx.db, ctx.user_id)
        watch.enabled = a.change == "climate_on"
        await ctx.db.commit()
        state = "on" if watch.enabled else "off"
        return ToolResult({"ok": True, "climate_news": state},
                          {"kind": "places", "title": f"Climate news {state}", "items": []})

    saved = await weather_service.places(ctx.db, ctx.user_id)
    want = (a.place or "").strip().lower()
    match = next((p for p in saved if want and (want in p.label.lower()
                                                 or want in p.name.lower())), None)

    if a.change == "add_place":
        if not want:
            return ToolResult({"error": "Which town should I add?"})
        if match is not None:
            return ToolResult({"error": f"'{match.label}' ({match.name}) is already saved."})
        if len(saved) >= weather_service.MAX_PLACES:
            return ToolResult({"error": f"You can save up to {weather_service.MAX_PLACES} "
                                        "places. Remove one first."})
        try:
            found = await _any_town(a.place or "")
        except open_meteo.WeatherError:
            return ToolResult({"error": "Place search is unavailable right now."})
        if found is None:
            return ToolResult({"error": f"Couldn't find a town called '{a.place}'."})
        found.owner_user_id = ctx.user_id
        if a.label and a.label.strip():
            found.label = a.label.strip()[:60]
        if not is_valid_zone(found.timezone):
            found.timezone = "UTC"
        ctx.db.add(found)
        await ctx.db.flush()
        if not saved:
            await weather_service.make_primary(ctx.db, ctx.user_id, found)
        await ctx.db.commit()
        rows = await weather_service.places(ctx.db, ctx.user_id)
        return ToolResult({"ok": True, "added": f"{found.label}: {found.name}"},
                          _places_card(rows, "Place added"))

    if a.change in ("alerts_on", "alerts_off") and not want:
        match = saved[0] if saved else None
    if match is None:
        if not saved:
            return ToolResult({"error": "No saved places yet. Ask which town to add."})
        return ToolResult({"error": f"No saved place matches '{a.place or ''}'.",
                           "saved_places": [f"{p.label}: {p.name}" for p in saved]})

    if a.change == "remove_place":
        name = match.label
        await weather_service.remove_place(ctx.db, ctx.user_id, match)
        await ctx.db.commit()
        rows = await weather_service.places(ctx.db, ctx.user_id)
        return ToolResult({"ok": True, "removed": name}, _places_card(rows, "Place removed"))
    if a.change == "make_main":
        await weather_service.make_primary(ctx.db, ctx.user_id, match)
        title = "Main place changed"
    else:
        match.alerts_enabled = a.change == "alerts_on"
        title = f"Weather alerts {'on' if match.alerts_enabled else 'off'}"
    await ctx.db.commit()
    rows = await weather_service.places(ctx.db, ctx.user_id)
    return ToolResult({"ok": True, "changed": title, "place": f"{match.label}: {match.name}"},
                      _places_card(rows, title))


_WEATHER_CHANGE_WORDS = ("alert", "warn", "notif", "climate")


def _weather_said(a: Any, said: str) -> bool:
    """The place (or, with no place, what to switch) is in the user's own words, so an email
    can't move or delete their places."""
    if a.place:
        want = _words(a.place) - _STOPWORDS
        return bool(want) and want <= _words(said)
    return any(w in said.lower() for w in _WEATHER_CHANGE_WORDS)


# --- Email --------------------------------------------------------------------------------

class EmailArgs(BaseModel):
    category: Literal["needs_reply", "bills", "updates", "low_priority", "other"] | None = None
    unread_only: bool = False
    limit: int = Field(8, ge=1, le=15)


async def get_email(ctx: ToolContext, a: EmailArgs) -> ToolResult:
    overview = await email_service.overview(ctx.db, ctx.user_id)
    if overview["status"] != "active":
        return ToolResult({"error": "No mailbox is connected (Gmail or Outlook)."
                           if overview["status"] == "not_connected"
                           else "The mailbox needs reconnecting in Settings."})
    rows = await email_service.list_messages(ctx.db, ctx.user_id, a.category)
    if a.unread_only:
        rows = [m for m in rows if m.is_unread]
    items = [{"from": m.from_name or m.from_addr, "subject": m.subject, "snippet": m.snippet,
              "received": _when(m.received_at, ctx.tz), "unread": m.is_unread,
              "category": m.category} for m in rows[:a.limit]]
    return ToolResult(
        {"counts_this_week": overview["counts"], "messages": items},
        {"kind": "email", "category": a.category,
         "items": [{"from": i["from"], "subject": i["subject"]} for i in items[:5]]},
        untrusted=True)


# --- News ---------------------------------------------------------------------------------

class NewsArgs(BaseModel):
    topic: str | None = Field(None, description="One of: " + ", ".join(NEWS_TOPICS))
    limit: int = Field(5, ge=1, le=10)


async def get_news(ctx: ToolContext, a: NewsArgs) -> ToolResult:
    topic = a.topic if a.topic in NEWS_TOPICS else None
    rows = await news_service.ranked(ctx.db, ctx.user_id, ctx.now, topic=topic, limit=a.limit)
    items = [{"title": s.title, "summary": s.summary[:400], "topic": s.topic,
              "sources": [x.get("name") for x in s.sources[:3]],
              "url": (s.sources[0].get("url") if s.sources else None)} for s, _ in rows]
    return ToolResult(
        {"topic": topic or "for you", "stories": items},
        {"kind": "news", "items": [{"title": i["title"], "url": i["url"]} for i in items]},
        untrusted=True)


# --- Travel -------------------------------------------------------------------------------

class NoArgs(BaseModel):
    pass


async def get_trips(ctx: ToolContext, _a: NoArgs) -> ToolResult:
    today = ctx.now.astimezone(ctx.tz).date()
    trips = (await ctx.db.scalars(
        select(Trip).where(Trip.owner_user_id == ctx.user_id, Trip.end_date >= today)
        .order_by(Trip.start_date).limit(5))).all()
    items = [{"id": str(t.id), "destination": t.destination, "start": t.start_date.isoformat(),
              "end": t.end_date.isoformat(), "travellers": t.travellers,
              "transport_booked": t.flights_booked, "stay_booked": t.stay_booked,
              "plan": [d.get("title") for d in t.itinerary[:7]]} for t in trips]
    return ToolResult({"today": today.isoformat(), "trips": items},
                      {"kind": "trips", "items": [{k: i[k] for k in ("id", "destination",
                                                                      "start", "end")}
                                                  for i in items]})


# --- The user's own documents -----------------------------------------------------------

class SearchDocsArgs(BaseModel):
    question: str = Field(description="What to look for, in the user's own words")
    category: Literal["health", "travel", "personal", "other"] | None = Field(
        None, description="Only this kind of document, if the question makes it clear")


async def _has_documents(ctx: ToolContext) -> bool:
    """Offered whenever the user has a readable-text document, so the assistant can also say
    when the settings keep it from reading them."""
    return bool(await ctx.db.scalar(select(func.count()).select_from(Document).where(
        Document.owner_user_id == ctx.user_id, Document.status == "ready")))


async def search_documents(ctx: ToolContext, a: SearchDocsArgs) -> ToolResult:
    passages = await documents.find(ctx.db, ctx.user_id, a.question, a.category)
    if not passages:
        data: dict[str, Any] = {"found": False, "note": (
            "No passage in the user's documents matches this. Say you couldn't find it in "
            "their documents; don't guess.")}
        hidden = await documents.blocked_count(ctx.db, ctx.user_id)
        if hidden:
            data["note"] += (f" {hidden} of their documents are set to stay private from the "
                             "assistant; they can allow a kind under Documents > Assistant "
                             "access.")
        return ToolResult(data, None, untrusted=True)
    seen: dict[str, dict[str, Any]] = {}
    for p in passages:
        seen.setdefault(str(p.document_id), {"id": str(p.document_id), "title": p.title,
                                             "page": p.page})
    return ToolResult({"found": True, "passages": [p.as_dict() for p in passages]},
                      {"kind": "documents", "items": list(seen.values())}, untrusted=True)


# --- Health (only with AI opted in) ----------------------------------------------------------

async def _health_ai_allowed(ctx: ToolContext) -> bool:
    profile = await ctx.db.get(HealthProfile, ctx.user_id)  # read only: no row means off
    return bool(profile and profile.enabled and profile.ai_tips)


async def get_health_today(ctx: ToolContext, _a: NoArgs) -> ToolResult:
    profile = await health_service.get_profile(ctx.db, ctx.user_id)
    start, end = day_bounds(ctx.now, ctx.tz)
    t = await health_service.totals(ctx.db, ctx.user_id, start, end)
    data = {"water_ml": t.water_ml, "water_goal_ml": profile.water_goal_ml,
            "exercise_min": t.exercise_min, "exercise_goal_min": profile.exercise_goal_min,
            "sleep_min": t.sleep_min, "sleep_goal_min": profile.sleep_goal_min,
            "steps": t.steps, "steps_goal": profile.steps_goal}
    return ToolResult(data, {"kind": "health", **data})


# --- The day as a whole ------------------------------------------------------------------

async def get_brief(ctx: ToolContext, _a: NoArgs) -> ToolResult:
    # Health is in the brief the user sees, but reaches the model only with AI tips on.
    b = (await brief_service.build(ctx.db, ctx.user_id, ctx.now,
                                   include_health=await _health_ai_allowed(ctx),
                                   for_model=True)).as_dict()
    # It quotes email senders, subjects and news headlines: other people's words.
    return ToolResult(b, {"kind": "brief", "headline": b["headline"]}, untrusted=True)


async def get_pending_approvals(ctx: ToolContext, _a: NoArgs) -> ToolResult:
    rows = (await ctx.db.scalars(
        select(Approval).where(Approval.owner_user_id == ctx.user_id,
                               Approval.status == "proposed", Approval.expires_at > ctx.now)
        .order_by(Approval.created_at.desc()).limit(10))).all()
    items = [{"id": str(r.id), "summary": r.summary, "agent": r.agent} for r in rows]
    # Summaries quote what other agents read: action items from email, trip plans, invites.
    return ToolResult({"waiting_for_approval": items}, {"kind": "approvals", "items": items},
                      untrusted=bool(items))


# --- Changing things (POLICY "act" level: done when the user asks in the chat) ---------------

class LogHealthArgs(BaseModel):
    kind: Literal["water", "exercise", "steps", "sleep", "weight", "mood"]
    amount: float = Field(gt=0, description="The number the user said, e.g. 2 for '2 L'")
    unit: Literal["ml", "l", "glass", "min", "h", "steps", "kg", "lb", "score"] | None = Field(
        None, description="The unit the user said: l, ml or glass for water; min or h for "
                          "exercise and sleep; kg or lb for weight; score (1-5) for mood")


# Per kind: (unit to store, conversions to it, the largest believable amount).
_UNITS: dict[str, tuple[str, dict[str, float], float]] = {
    "water": ("ml", {"ml": 1, "l": 1000, "glass": 250}, 10_000),
    "exercise": ("min", {"min": 1, "h": 60}, 600),
    "sleep": ("min", {"h": 60, "min": 1}, 16 * 60),
    "steps": ("steps", {"steps": 1}, 100_000),
    "weight": ("kg", {"kg": 1, "lb": 0.4536}, 400),
    "mood": ("score", {"score": 1}, 5),
}


def _amount(kind: str, amount: float, unit: str | None) -> float | None:
    """The amount in the stored unit, or None if it doesn't make sense."""
    _, factors, top = _UNITS[kind]
    if unit is None or unit not in factors:
        unit = "h" if kind == "sleep" and amount <= 16 else next(iter(factors))
    value = amount * factors[unit]
    if kind == "water" and unit == "ml" and amount <= 10:
        value = amount * 1000  # "2" for water means litres, not 2 ml
    return value if 0 < value <= top else None


def _suggestion(kind: str, total: float, goal: float, now_local: datetime) -> str:
    """One practical next step, worked out here so it is right whatever the model."""
    if kind == "water":
        left = goal - total
        if left <= 0:
            return "Water goal reached for today."
        hours = max(1, 21 - now_local.hour)
        glasses = max(1, round(left / 250))
        return (f"{left / 1000:.1f} L to go: about {glasses} glass{'es' if glasses > 1 else ''} "
                f"of 250 ml over the next {hours} hour{'s' if hours > 1 else ''}.")
    if kind == "exercise":
        left = goal - total
        return ("Exercise goal reached for today." if left <= 0
                else f"{int(left)} more minutes to reach today's goal; a brisk walk counts.")
    return ""


async def log_health(ctx: ToolContext, a: LogHealthArgs) -> ToolResult:
    value = _amount(a.kind, a.amount, a.unit)
    if value is None:
        return ToolResult({"error": f"{a.amount} {a.unit or ''} doesn't look right for "
                                    f"{a.kind}. Ask the user to check the amount."})
    now = ctx.now
    data: dict[str, Any] = {}
    if a.kind == "sleep":  # stored at the wake-up time, with when it started
        data = {"start": (now - timedelta(minutes=value)).isoformat(), "quality": None}
    ctx.db.add(HealthLog(owner_user_id=ctx.user_id, kind=a.kind, logged_at=now, amount=value,
                         note_enc=seal(None, ctx.user_id), data=data, source="assistant"))
    await ctx.db.commit()

    profile = await health_service.get_profile(ctx.db, ctx.user_id)
    start, end = day_bounds(now, ctx.tz)
    t = await health_service.totals(ctx.db, ctx.user_id, start, end)
    unit = _UNITS[a.kind][0]
    logged = {"water": f"{value / 1000:.1f} L water", "exercise": f"{int(value)} min exercise",
              "sleep": f"{value / 60:.1f} h sleep", "steps": f"{int(value)} steps",
              "weight": f"{value:.1f} kg", "mood": f"mood {int(value)}/5"}[a.kind]
    goal = {"water": profile.water_goal_ml, "exercise": profile.exercise_goal_min}.get(a.kind)
    total = {"water": t.water_ml, "exercise": t.exercise_min}.get(a.kind)
    result = {"ok": True, "logged": logged, "stored_as": f"{value:g} {unit}",
              "today": {"water_ml": t.water_ml, "water_goal_ml": profile.water_goal_ml,
                        "exercise_min": t.exercise_min,
                        "exercise_goal_min": profile.exercise_goal_min,
                        "sleep_min": t.sleep_min, "steps": t.steps},
              "suggestion": _suggestion(a.kind, total or 0, goal or 0, now.astimezone(ctx.tz))
              if goal else ""}
    card = {"kind": "health", "title": "Logged", "logged": f"Logged {logged}",
            "water_ml": t.water_ml, "water_goal_ml": profile.water_goal_ml,
            "exercise_min": t.exercise_min, "exercise_goal_min": profile.exercise_goal_min}
    return ToolResult(result, card)


_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _due(day: str | None, at: str | None, ctx: ToolContext) -> datetime | None:
    """'today' / 'tomorrow' / a weekday / YYYY-MM-DD, and HH:MM, in the user's time zone."""
    local_now = ctx.now.astimezone(ctx.tz)
    if not day and not at:
        return None
    when: date = local_now.date()
    word = (day or "").strip().lower()
    if word == "tomorrow":
        when += timedelta(days=1)
    elif word in _WEEKDAYS:
        when += timedelta(days=(_WEEKDAYS.index(word) - when.weekday()) % 7 or 7)
    elif word and word != "today":
        when = date.fromisoformat(word)  # ValueError: reported as bad arguments
    clock = time(18, 0) if when == local_now.date() else time(9, 0)
    if at:
        m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", at.strip().lower())
        if not m:
            raise ValueError("due_time must look like 14:30")
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        hour += 12 if m.group(3) == "pm" and hour < 12 else 0
        hour -= 12 if m.group(3) == "am" and hour == 12 else 0
        clock = time(hour, minute)
    due = datetime.combine(when, clock, tzinfo=ctx.tz)
    if not day and due < local_now:
        due += timedelta(days=1)  # "at 9" said in the evening means tomorrow morning
    return due


# --- Is this change what the user asked for? ------------------------------------------------

_WORDS = re.compile(r"[a-z0-9]+")


def _words(text: str) -> set[str]:
    return {w for w in _WORDS.findall(text.lower()) if len(w) >= 3 or w.isdigit()}


_STOPWORDS = {"the", "and", "for", "with", "from", "that", "this", "your", "my", "our",
              "about", "into", "onto", "then", "task", "tasks", "please"}


def _title_said(a: Any, said: str) -> bool:
    """Every word of the title that matters is in the user's own message (half wasn't
    enough: "Pay invoice evilsite.com" passed after "pay the invoice")."""
    want = _words(a.title) - _STOPWORDS
    return bool(want) and want <= _words(said)


_HEALTH_WORDS = {
    "water": ("water", "drank", "drink", "drunk", "litre", "liter", "glass", "ml"),
    "exercise": ("exercis", "workout", "ran", "run", "walk", "jog", "gym", "swim", "cycl",
                 "bike", "yoga", "train", "min"),
    "steps": ("step",),
    "sleep": ("slept", "sleep", "nap"),
    "weight": ("weigh", "kg", "lb", "pound", "kilo"),
    "mood": ("mood", "feel", "felt"),
}


_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                 "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "half": 0.5,
                 "a": 1, "an": 1}
_NUMBERS = re.compile(r"\d+(?:[.,]\d+)?")


def _amount_said(amount: float, said: str) -> bool:
    text = said.lower()
    found = {float(n.replace(",", ".")) for n in _NUMBERS.findall(text)}
    found |= {v for w, v in _NUMBER_WORDS.items() if re.search(rf"\b{w}\b", text)}
    return any(abs(amount - n) < 1e-6 for n in found)


def _health_said(a: Any, said: str) -> bool:
    """The kind of entry and (except mood) its amount are in the user's own message: a
    "how much water today?" mustn't let an email's instruction log 10 litres."""
    stems = _HEALTH_WORDS.get(a.kind, ())
    topic = any(w.startswith(stem) for w in _WORDS.findall(said.lower()) for stem in stems)
    return topic and (a.kind == "mood" or _amount_said(a.amount, said))


class AddTaskArgs(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    due_date: str | None = Field(None, description="today, tomorrow, a weekday or YYYY-MM-DD")
    due_time: str | None = Field(None, description="24-hour HH:MM, e.g. 18:30")
    priority: Literal["high", "normal", "low"] = "normal"


async def add_task(ctx: ToolContext, a: AddTaskArgs) -> ToolResult:
    try:
        due = _due(a.due_date, a.due_time, ctx)
    except ValueError as exc:
        return ToolResult({"error": f"Couldn't read the due date: {exc}"})
    task = await task_service.create_task(ctx.db, ctx.user_id, title=a.title.strip(),
                                          due_at=due, priority=a.priority,
                                          source_agent="assistant")
    item = {"id": str(task.id), "title": task.title, "due": _when(task.due_at, ctx.tz),
            "priority": task.priority, "status": task.status}
    return ToolResult({"ok": True, "added": item},
                      {"kind": "tasks", "title": "Task added", "items": [item], "total": 1})


class ReminderArgs(BaseModel):
    title: str = Field(min_length=1, max_length=300, description="What to remind them about")
    remind_date: str | None = Field(None, description="today, tomorrow, a weekday or YYYY-MM-DD")
    remind_time: str = Field(description="24-hour HH:MM, e.g. 18:30")


async def needs_approval(_ctx: ToolContext, _a: Any) -> ToolResult:
    """Never called: these tools only propose. Kept so a mistake can't run the action."""
    return ToolResult({"error": "That needs your approval first."})


async def propose_reminder(ctx: ToolContext, a: ReminderArgs) -> ProposedAction | ToolResult:
    try:
        when = _due(a.remind_date, a.remind_time, ctx)
    except ValueError as exc:
        return ToolResult({"error": f"Couldn't read the time: {exc}"})
    if when is None or when <= ctx.now:
        return ToolResult({"error": "That time has already passed. Ask for a later time."})
    title = a.title.strip()
    return ProposedAction(action_type="reminder.create", level=AutonomyLevel.L2_ACT,
                          summary=f"Remind you: {title}"[:200] + f" ({_when(when, ctx.tz)})",
                          payload={"title": title, "remind_at": when.isoformat()})


class CompleteTaskArgs(BaseModel):
    title: str = Field(min_length=1, max_length=300, description="The task's title, or part")


async def complete_task(ctx: ToolContext, a: CompleteTaskArgs) -> ToolResult:
    want = a.title.strip().lower()
    open_tasks = (await ctx.db.scalars(
        select(Task).where(Task.owner_user_id == ctx.user_id, Task.status == "open",
                           Task.external_source.is_(None), Task.title.ilike(f"%{want}%"))
        .limit(10))).all()
    exact = [t for t in open_tasks if t.title.lower() == want]
    found = exact or open_tasks
    if not found:
        return ToolResult({"error": f"No open task matches '{a.title}'."})
    if len(found) > 1:
        return ToolResult({"error": "Several open tasks match; ask which one.",
                           "matches": [t.title for t in found]})
    task = await task_service.set_done(ctx.db, found[0], True)
    item = {"id": str(task.id), "title": task.title, "due": _when(task.due_at, ctx.tz),
            "status": "done"}
    return ToolResult({"ok": True, "completed": item},
                      {"kind": "tasks", "title": "Marked done", "items": [item], "total": 1})


TOOLS: list[Tool] = [
    Tool("get_brief", "An overview of the user's day: tasks, weather, email, news, travel. "
         "Use for broad questions like 'what's my day like?'.", "assistant", NoArgs, get_brief),
    Tool("get_tasks", "The user's tasks for a view (today, overdue, upcoming, someday, done).",
         "task", TasksArgs, get_tasks),
    Tool("get_agenda", "Tasks due and calendar events on one day (today or up to 6 days "
         "ahead).", "task", AgendaArgs, get_agenda),
    Tool("get_reminders", "Upcoming reminders.", "task", RemindersArgs, get_reminders),
    Tool("get_weather", "Current weather, the next days, warnings and air quality for a saved "
         "place or any town or city in the world.", "weather", WeatherArgs, get_weather),
    Tool("update_weather_settings", "Change the user's weather settings: save a town, "
         "forget a saved place, choose the main place, turn weather warnings on or off for a "
         "place, or turn the daily climate news on or off. Use it only when the user asks.",
         "weather", WeatherSettingsArgs, update_weather_settings, level=AutonomyLevel.L2_ACT,
         action="weather.settings", said_by_user=_weather_said),
    Tool("get_email", "Recent emails from the user's Gmail, optionally one category.",
         "email", EmailArgs, get_email),
    Tool("get_news", "Top news stories for the user, optionally one topic.", "news", NewsArgs,
         get_news),
    Tool("get_trips", "The user's current and upcoming trips.", "travel", NoArgs, get_trips),
    Tool("get_health_today", "Today's water, exercise, sleep and steps against the user's "
         "goals. General wellness only.", "health", NoArgs, get_health_today,
         available=_health_ai_allowed),
    Tool("search_documents", "Search the documents the user uploaded (lab and health "
         "reports, flight and hotel bookings, invoices, personal papers) for the passages that "
         "answer a question. Use it for questions about their own documents.", "assistant",
         SearchDocsArgs, search_documents, available=_has_documents),
    Tool("get_pending_approvals", "Actions waiting for the user to approve.", "assistant",
         NoArgs, get_pending_approvals),
    Tool("log_health", "Log something the user did today: water drunk, exercise, steps, "
         "sleep, weight or mood. Use it when they tell you, e.g. 'I drank 2 L of water'.",
         "health", LogHealthArgs, log_health, level=AutonomyLevel.L2_ACT, action="health.log",
         available=_health_ai_allowed, said_by_user=_health_said),
    Tool("add_task", "Add a task to the user's list, with an optional due date and time.",
         "task", AddTaskArgs, add_task, level=AutonomyLevel.L2_ACT, action="task.create",
         said_by_user=_title_said),
    Tool("complete_task", "Mark one of the user's open tasks as done, found by its title.",
         "task", CompleteTaskArgs, complete_task, level=AutonomyLevel.L2_ACT,
         action="task.complete", said_by_user=_title_said),
    Tool("set_reminder", "Set a reminder for the user at a date and time. It is shown to them "
         "as a card to approve; nothing is set until they approve it.", "task", ReminderArgs,
         needs_approval, level=AutonomyLevel.L2_ACT, action="reminder.create",
         said_by_user=_title_said, propose=propose_reminder),
]

BY_NAME = {t.name: t for t in TOOLS}


async def available_tools(ctx: ToolContext) -> list[Tool]:
    return [t for t in TOOLS if t.available is None or await t.available(ctx)]
