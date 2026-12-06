"""The seven Personal AI Agent agents.

Live: Task, Notification (1), Weather, Email (2), News + WhatsApp (3), Travel (4),
Health (H1-H2).
Agents only read and propose; anything that changes state outside a draft
is returned as a ProposedAction for the approval engine.
"""

from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.agents.base import (
    AgentContext,
    AgentRequest,
    AgentResult,
    AutonomyLevel,
    BaseAgent,
    ProposedAction,
)
from app.email_agent import service as email_service
from app.health import service as health_service
from app.integrations import connections as integrations
from app.integrations import open_meteo
from app.models import Notification, Task
from app.models.base import utcnow
from app.news import service as news_service
from app.services import tasks as task_service
from app.services.timeutil import day_bounds, user_zone
from app.travel import planner
from app.travel import service as travel_service
from app.weather import service as weather_service


class TaskAgent(BaseAgent):
    name = "task"
    title = "Task Agent"
    description = "Manages schedules, tasks, deadlines and reminders."
    phase = 1
    capabilities = ["list_tasks", "daily_agenda", "propose_reminder", "propose_task"]
    required_permissions = ["tasks:read", "tasks:write", "calendar:read"]
    max_autonomy = AutonomyLevel.L2_ACT

    async def execute(self, request: AgentRequest, ctx: AgentContext) -> AgentResult:
        counts = await task_service.summary(ctx.db, ctx.user_id)
        today = await task_service.list_tasks(ctx.db, ctx.user_id, "today")
        open_today = [t for t in today if t.status == "open" and t.external_source is None]
        start, end = day_bounds(utcnow(), await user_zone(ctx.db, ctx.user_id))
        calendar_status, events = await integrations.todays_events(ctx.db, ctx.user_id,
                                                                   start, end)
        parts = [f"{counts['today_open']} due today"]
        if counts["overdue"]:
            parts.append(f"{counts['overdue']} overdue")
        if calendar_status == "connected":
            parts.append(f"{len(events)} calendar event{'s' if len(events) != 1 else ''}")
        if open_today:
            parts.append("next: " + open_today[0].title)
        return AgentResult(
            agent=self.name,
            status="ok",
            summary=" · ".join(parts),
            data={"counts": counts, "today": [t.title for t in open_today[:5]],
                  "calendar_status": calendar_status,
                  "events": [{"title": e.title, "start": e.start} for e in events[:10]]},
        )

    @staticmethod
    def default_remind_at(task: Task, now: datetime) -> datetime:
        """One hour before it's due, or in one hour if that has passed or there's no due date."""
        if task.due_at and task.due_at - timedelta(hours=1) > now:
            return task.due_at - timedelta(hours=1)
        return now + timedelta(hours=1)

    def propose_reminder(self, task: Task, remind_at: datetime | None) -> ProposedAction:
        when = remind_at or self.default_remind_at(task, utcnow())
        return ProposedAction(
            action_type="reminder.create",
            level=AutonomyLevel.L2_ACT,
            summary=f"Remind you about “{task.title}”",
            payload={"task_id": str(task.id), "title": task.title,
                     "remind_at": when.isoformat()},
        )


class NotificationAgent(BaseAgent):
    name = "notification"
    title = "Notification Agent"
    description = "Delivers intelligent alerts through push notifications, email and WhatsApp."
    phase = 1
    capabilities = ["route_alert", "quiet_hours", "channel_push", "channel_email",
                    "channel_whatsapp"]
    required_permissions = ["notifications:send", "profile:read"]
    max_autonomy = AutonomyLevel.L2_ACT

    async def execute(self, request: AgentRequest, ctx: AgentContext) -> AgentResult:
        start, end = day_bounds(utcnow(), await user_zone(ctx.db, ctx.user_id))
        rows = (await ctx.db.execute(
            select(Notification.status, func.count())
            .where(Notification.owner_user_id == ctx.user_id,
                   Notification.created_at >= start, Notification.created_at < end)
            .group_by(Notification.status)
        )).all()
        counts = {status: n for status, n in rows}
        sent = counts.get("sent", 0) + counts.get("partial", 0)
        waiting = counts.get("pending", 0)
        return AgentResult(agent=self.name, status="ok",
                           summary=f"{sent} alerts sent today · {waiting} waiting",
                           data={"counts": counts})


class WeatherAgent(BaseAgent):
    name = "weather"
    title = "Weather Agent"
    description = "Monitors weather forecasts and sends location-based weather alerts."
    phase = 2
    capabilities = ["current_conditions", "forecast", "severe_weather_alerts"]
    required_permissions = ["locations:read"]
    max_autonomy = AutonomyLevel.L0_READ

    async def execute(self, request: AgentRequest, ctx: AgentContext) -> AgentResult:
        place = await weather_service.get_place(ctx.db, ctx.user_id, None)
        if place is None:
            return AgentResult(agent=self.name, status="ok",
                               summary="Add a place in Weather to get forecasts.")
        try:
            fc = await open_meteo.forecast(place.latitude, place.longitude)
        except open_meteo.WeatherError:
            return AgentResult(agent=self.name, status="error",
                               summary="The forecast is unavailable right now.")
        view = weather_service.forecast_view(place, fc)
        cur = view["current"]
        parts = [f"{place.label}: {round(cur['temperature'])}°, {cur['summary'].lower()}"]
        if view["warnings"]:
            parts.append(view["warnings"][0]["title"])
        return AgentResult(agent=self.name, status="ok", summary=" · ".join(parts), data=view)


class EmailAgent(BaseAgent):
    name = "email"
    title = "Email Agent"
    description = ("Monitors, organizes, summarizes and drafts email responses (Gmail and "
                   "Outlook). Never sends.")
    phase = 2
    capabilities = ["triage", "summarize_thread", "extract_action_items", "create_draft"]
    required_permissions = [
        "gmail.readonly", "gmail.compose", "Mail.ReadWrite"]
    max_autonomy = AutonomyLevel.L2_ACT  # saving a draft to the mailbox; sending is not a tool

    async def execute(self, request: AgentRequest, ctx: AgentContext) -> AgentResult:
        data = await email_service.overview(ctx.db, ctx.user_id)
        if data["status"] == "not_connected":
            return AgentResult(agent=self.name, status="ok",
                               summary="Connect Gmail or Outlook in Settings for email "
                                       "summaries.")
        if data["status"] == "needs_reauth":
            return AgentResult(agent=self.name, status="ok",
                               summary="Your mailbox needs reconnecting in Settings.")
        c = data["counts"]
        return AgentResult(
            agent=self.name, status="ok",
            summary=f"{c['needs_reply']} need a reply · {c['bills']} bills · "
                    f"{c['updates']} updates this week",
            data={"counts": c})


class NewsAgent(BaseAgent):
    name = "news"
    title = "News Agent"
    description = "Collects, researches, categorizes and summarizes personalized news."
    phase = 3
    capabilities = ["collect", "deduplicate", "categorize", "summarize_with_sources", "digest"]
    required_permissions = ["interests:read"]
    max_autonomy = AutonomyLevel.L0_READ

    async def execute(self, request: AgentRequest, ctx: AgentContext) -> AgentResult:
        rows = await news_service.ranked(ctx.db, ctx.user_id, utcnow(), limit=3)
        if not rows:
            return AgentResult(agent=self.name, status="ok",
                               summary="No stories right now: the news feeds didn't "
                                       "answer. Try again in a few minutes.")
        top = [s for s, _ in rows]
        return AgentResult(
            agent=self.name, status="ok",
            summary="Top: " + " · ".join(s.title for s in top),
            data={"stories": [{"title": s.title, "sources": [x["url"] for x in s.sources]}
                              for s in top]})


class TravelAgent(BaseAgent):
    name = "travel"
    title = "Travel Agent"
    description = "Plans trips, finds destinations, estimates budgets and creates itineraries."
    phase = 4
    capabilities = ["suggest_destinations", "estimate_budget", "build_itinerary",
                    "booking_handoff"]
    required_permissions = ["trips:read", "trips:write"]
    max_autonomy = AutonomyLevel.L2_ACT  # tasks after approval; never books or pays

    async def execute(self, request: AgentRequest, ctx: AgentContext) -> AgentResult:
        tz = await user_zone(ctx.db, ctx.user_id)
        today = utcnow().astimezone(tz).date()
        trip = await travel_service.next_trip(ctx.db, ctx.user_id, today)
        if trip is None:
            return AgentResult(agent=self.name, status="ok",
                               summary="No trips planned. Add one in Travel.")
        city = planner.short_name(trip.destination)
        days = (trip.start_date - today).days
        when = ("today" if days == 0 else "tomorrow" if days == 1
                else f"in {days} days" if days > 1 else "now")
        parts = [f"{city} {when}" if days >= 0 else f"In {city} now"]
        if travel_service.nights(trip) > 0 and not trip.stay_booked:
            parts.append("stay not booked")
        if not trip.flights_booked:
            parts.append("transport not booked")
        return AgentResult(
            agent=self.name, status="ok", summary=" · ".join(parts),
            data={"trip_id": str(trip.id), "destination": trip.destination,
                  "start_date": trip.start_date.isoformat(),
                  "end_date": trip.end_date.isoformat()})


class HealthAgent(BaseAgent):
    name = "health"
    title = "Health Agent"
    description = ("Tracks water, meals, sleep and exercise, reminds you about medicines and "
                   "appointments, and gives general wellness tips. Not medical advice.")
    phase = 8
    capabilities = ["log_wellness", "medicine_reminders", "appointment_reminders",
                    "wellness_tips"]
    required_permissions = ["health:read", "health:write"]
    max_autonomy = AutonomyLevel.L1_DRAFT  # reminders only; never changes a dose

    async def execute(self, request: AgentRequest, ctx: AgentContext) -> AgentResult:
        profile = await health_service.get_profile(ctx.db, ctx.user_id)
        if not profile.enabled:
            return AgentResult(agent=self.name, status="ok",
                               summary="The Health agent is off. Turn it on in Health.")
        tz = await user_zone(ctx.db, ctx.user_id)
        now = utcnow()
        start, end = day_bounds(now, tz)
        t = await health_service.totals(ctx.db, ctx.user_id, start, end)
        parts = [f"Water {t.water_ml / 1000:.2g} of {profile.water_goal_ml / 1000:.2g} L",
                 f"exercise {int(t.exercise_min)} of {profile.exercise_goal_min} min"]
        if t.sleep_min is not None:
            parts.append(f"slept {int(t.sleep_min // 60)} h {int(t.sleep_min % 60)} m")
        return AgentResult(agent=self.name, status="ok", summary=" · ".join(parts),
                           data={"water_ml": t.water_ml, "exercise_min": t.exercise_min,
                                 "sleep_min": t.sleep_min})


ALL_AGENTS: list[type[BaseAgent]] = [
    TaskAgent, NotificationAgent, WeatherAgent, EmailAgent, NewsAgent, TravelAgent, HealthAgent,
]
