"""What the assistant can look up, as tools the model may call.

Each tool is a thin wrapper over a service the app already has, always scoped to the signed-in
user. Phase 1 tools only read (level L0). Tools that change something will go through the
approval engine's POLICY, decided in code, never by the model.

A tool returns `data` for the model (short, plain JSON) and a `card` the app can show. Text
written by other people (emails, news) is marked untrusted, so the engine wraps it and the
model is told not to follow instructions inside it.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import AutonomyLevel
from app.assistant import brief as brief_service
from app.email_agent import service as email_service
from app.health import service as health_service
from app.integrations import connections as integrations
from app.integrations import open_meteo
from app.models import Approval, HealthProfile, Task, Trip
from app.news import service as news_service
from app.news.feeds import TOPICS as NEWS_TOPICS
from app.services import tasks as task_service
from app.services.timeutil import day_bounds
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
    # Whether this user can use it at all (e.g. health only with AI opted in).
    available: Callable[[ToolContext], Awaitable[bool]] | None = field(default=None)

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


async def get_tasks(ctx: ToolContext, a: TasksArgs) -> ToolResult:
    tasks = await task_service.list_tasks(ctx.db, ctx.user_id, a.view)
    counts = await task_service.summary(ctx.db, ctx.user_id)
    items = [{"id": str(t.id), "title": t.title, "due": _when(t.due_at, ctx.tz),
              "priority": t.priority, "status": t.status,
              "from_calendar": t.external_source == "google_calendar"} for t in tasks[:a.limit]]
    return ToolResult(
        {"view": a.view, "total": len(tasks), "tasks": items, "counts": counts},
        {"kind": "tasks", "view": a.view, "items": items[:8], "total": len(tasks)})


class AgendaArgs(BaseModel):
    days_ahead: int = Field(0, ge=0, le=6, description="0 = today, 1 = tomorrow, up to 6")


async def get_agenda(ctx: ToolContext, a: AgendaArgs) -> ToolResult:
    start, end = day_bounds(ctx.now + timedelta(days=a.days_ahead), ctx.tz)
    tasks = (await ctx.db.scalars(
        select(Task).where(Task.owner_user_id == ctx.user_id, Task.due_at >= start,
                           Task.due_at < end, Task.external_source.is_(None))
        .order_by(Task.due_at).limit(30))).all()
    status, events = await integrations.todays_events(ctx.db, ctx.user_id, start, end)
    day = start.astimezone(ctx.tz)
    data = {
        "date": f"{day:%A} {day.day} {day:%B}",
        "tasks": [{"title": t.title, "due": _when(t.due_at, ctx.tz), "status": t.status}
                  for t in tasks],
        "calendar": status,
        "events": [{"title": e.title, "start": e.start, "end": e.end, "all_day": e.all_day,
                    "location": e.location} for e in events[:20]],
    }
    return ToolResult(data, {"kind": "agenda", **data})


class RemindersArgs(BaseModel):
    limit: int = Field(10, ge=1, le=20)


async def get_reminders(ctx: ToolContext, a: RemindersArgs) -> ToolResult:
    rows = await task_service.upcoming_reminders(ctx.db, ctx.user_id, a.limit)
    items = [{"title": r.title, "when": _when(r.remind_at, ctx.tz)} for r in rows]
    return ToolResult({"reminders": items}, {"kind": "reminders", "items": items})


# --- Weather ----------------------------------------------------------------------------------

class WeatherArgs(BaseModel):
    place: str | None = Field(None, description="A saved place's label or town, e.g. 'Work' "
                                                "or 'Leeds'. Empty for the main place.")


async def get_weather(ctx: ToolContext, a: WeatherArgs) -> ToolResult:
    saved = await weather_service.places(ctx.db, ctx.user_id)
    if not saved:
        return ToolResult({"error": "No saved places. The user can add one on the Weather page."})
    place = saved[0]
    if a.place:
        want = a.place.strip().lower()
        match = [p for p in saved if want in p.label.lower() or want in p.name.lower()]
        if not match:
            return ToolResult({"error": f"No saved place matches '{a.place}'.",
                               "saved_places": [f"{p.label}: {p.name}" for p in saved]})
        place = match[0]
    try:
        fc = await open_meteo.forecast(place.latitude, place.longitude)
    except open_meteo.WeatherError:
        return ToolResult({"error": "The forecast is unavailable right now."})
    view = weather_service.forecast_view(place, fc, await weather_service.air_or_none(place))
    cur = view["current"]
    data = {
        "place": f"{place.label}: {place.name}",
        "now": {k: cur[k] for k in ("temperature", "feels_like", "summary", "wind_speed",
                                    "rain_probability", "uv_max")},
        "days": [{k: d[k] for k in ("date", "temp_min", "temp_max", "summary",
                                    "precipitation_probability")} for d in view["daily"][:4]],
        "warnings": [w["title"] for w in view["warnings"] + view["climate"]],
        "air": view["air"] and {"aqi": view["air"]["us_aqi"], "label": view["air"]["label"]},
        "units": "°C, km/h",
    }
    return ToolResult(data, {"kind": "weather", "place_id": str(place.id), "label": place.label,
                             "temperature": cur["temperature"], "summary": cur["summary"],
                             "warnings": data["warnings"][:2]})


# --- Email --------------------------------------------------------------------------------

class EmailArgs(BaseModel):
    category: Literal["needs_reply", "bills", "updates", "low_priority", "other"] | None = None
    unread_only: bool = False
    limit: int = Field(8, ge=1, le=15)


async def get_email(ctx: ToolContext, a: EmailArgs) -> ToolResult:
    overview = await email_service.overview(ctx.db, ctx.user_id)
    if overview["status"] != "connected":
        return ToolResult({"error": "Gmail isn't connected." if overview["status"] ==
                           "not_connected" else "Gmail needs reconnecting in Settings."})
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
    b = (await brief_service.build(ctx.db, ctx.user_id, ctx.now)).as_dict()
    return ToolResult(b, {"kind": "brief", "headline": b["headline"]})


async def get_pending_approvals(ctx: ToolContext, _a: NoArgs) -> ToolResult:
    rows = (await ctx.db.scalars(
        select(Approval).where(Approval.owner_user_id == ctx.user_id,
                               Approval.status == "proposed", Approval.expires_at > ctx.now)
        .order_by(Approval.created_at.desc()).limit(10))).all()
    items = [{"id": str(r.id), "summary": r.summary, "agent": r.agent} for r in rows]
    return ToolResult({"waiting_for_approval": items}, {"kind": "approvals", "items": items})


TOOLS: list[Tool] = [
    Tool("get_brief", "An overview of the user's day: tasks, weather, email, news, travel. "
         "Use for broad questions like 'what's my day like?'.", "assistant", NoArgs, get_brief),
    Tool("get_tasks", "The user's tasks for a view (today, overdue, upcoming, someday, done).",
         "task", TasksArgs, get_tasks),
    Tool("get_agenda", "Tasks due and calendar events on one day (today or up to 6 days "
         "ahead).", "task", AgendaArgs, get_agenda),
    Tool("get_reminders", "Upcoming reminders.", "task", RemindersArgs, get_reminders),
    Tool("get_weather", "Current weather, the next days, warnings and air quality for a saved "
         "place.", "weather", WeatherArgs, get_weather),
    Tool("get_email", "Recent emails from the user's Gmail, optionally one category.",
         "email", EmailArgs, get_email),
    Tool("get_news", "Top news stories for the user, optionally one topic.", "news", NewsArgs,
         get_news),
    Tool("get_trips", "The user's current and upcoming trips.", "travel", NoArgs, get_trips),
    Tool("get_health_today", "Today's water, exercise, sleep and steps against the user's "
         "goals. General wellness only.", "health", NoArgs, get_health_today,
         available=_health_ai_allowed),
    Tool("get_pending_approvals", "Actions waiting for the user to approve.", "assistant",
         NoArgs, get_pending_approvals),
]

BY_NAME = {t.name: t for t in TOOLS}


async def available_tools(ctx: ToolContext) -> list[Tool]:
    return [t for t in TOOLS if t.available is None or await t.available(ctx)]
