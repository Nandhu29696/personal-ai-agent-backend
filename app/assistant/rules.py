"""Standing rules: things the user asks Personal AI Agent to keep doing.

- reminder: "every Fri at 17:00 remind me to plan the weekend"
- weather:  "tell me the evening before if rain is forecast on gym days (Mon, Wed)"
- email:    "tell me when email from my landlord arrives"
- health:   "at 20:00 tell me if my water is under 1500 ml" (needs the Health agent on)

Rules only ever notify the user. They never create, change or send anything, so they need
no approval. Plain-English input is turned into a draft for the user to confirm; nothing
is saved until they do.
"""

import datetime as dt
import re
import uuid
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import log
from app.health import service as health_service
from app.integrations import open_meteo
from app.models import EmailMessage, HealthProfile, Profile, StandingRule
from app.notifications.service import notify
from app.services import llm
from app.services.timeutil import day_bounds, zone
from app.weather import service as weather_service
from app.weather.rules import describe

Kind = Literal["reminder", "weather", "email", "health"]
Metric = Literal["water", "exercise", "steps", "sleep"]
Condition = Literal["rain", "snow", "frost", "heat", "storm"]
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
LATE_LIMIT = timedelta(hours=3)  # after downtime, skip rather than fire hours late
MAX_RULES = 20


def _days(value: list[int]) -> list[int]:
    days = sorted(set(value))
    if not days or any(d < 0 or d > 6 for d in days):
        raise ValueError("Days must be 0 (Monday) to 6 (Sunday)")
    return days


class ReminderParams(BaseModel):
    days: list[int] = Field(min_length=1, max_length=7)
    time: time
    message: str = Field(min_length=1, max_length=200)
    @field_validator("days")
    @classmethod
    def _valid_days(cls, value: list[int]) -> list[int]:
        return _days(value)


class WeatherParams(BaseModel):
    days: list[int] = Field(min_length=1, max_length=7)  # days the user cares about
    condition: Condition
    place_id: uuid.UUID | None = None  # None: the primary saved place
    notify_time: time = time(19, 0)  # checked the evening before
    @field_validator("days")
    @classmethod
    def _valid_days(cls, value: list[int]) -> list[int]:
        return _days(value)


class EmailParams(BaseModel):
    from_contains: str = Field(min_length=2, max_length=100)
    subject_contains: str | None = Field(default=None, max_length=100)


class HealthParams(BaseModel):
    """Tell me at `time` if today's total is under `below` (ml, minutes or steps).
    For sleep, today's value is last night's sleep."""
    metric: Metric
    below: float = Field(gt=0, le=100_000)
    time: dt.time = dt.time(20, 0)
    days: list[int] = Field(default_factory=lambda: list(range(7)), min_length=1,
                            max_length=7)
    @field_validator("days")
    @classmethod
    def _valid_days(cls, value: list[int]) -> list[int]:
        return _days(value)


PARAMS: dict[str, type[BaseModel]] = {
    "reminder": ReminderParams, "weather": WeatherParams, "email": EmailParams,
    "health": HealthParams,
}
_METRIC_NAMES = {"water": "water is", "exercise": "exercise is", "steps": "steps are",
                 "sleep": "last night's sleep is"}


def metric_amount(metric: str, value: float) -> str:
    if metric == "water":
        return f"{value:,.0f} ml"
    if metric == "steps":
        return f"{value:,.0f} steps"
    h, m = divmod(round(value), 60)
    return f"{h} h {m} m" if h and m else f"{h} h" if h else f"{m} min"


class RuleError(ValueError):
    pass


def validate(kind: str, params: dict[str, Any]) -> dict[str, Any]:
    if kind not in PARAMS:
        raise RuleError("Unknown kind of rule")
    try:
        return PARAMS[kind].model_validate(params).model_dump(mode="json")
    except ValidationError as exc:
        first = exc.errors()[0]
        raise RuleError(f"{'.'.join(str(x) for x in first['loc'])}: {first['msg']}") from exc


def day_list(days: list[int]) -> str:
    days = sorted(days)
    if days == list(range(7)):
        return "every day"
    if days == list(range(5)):
        return "weekdays"
    if days == [5, 6]:
        return "weekends"
    return ", ".join(DAY_NAMES[d] for d in days)


def summary(kind: str, params: dict[str, Any]) -> str:
    if kind == "reminder":
        days = day_list(params["days"])
        return (f"{days[0].upper() + days[1:]} at {params['time'][:5]}: "
                f"remind me “{params['message']}”")
    if kind == "health":
        days = day_list(params["days"])
        return (f"{days[0].upper() + days[1:]} at {params['time'][:5]}: tell me if "
                f"{_METRIC_NAMES[params['metric']]} under "
                f"{metric_amount(params['metric'], params['below'])}")
    if kind == "weather":
        return (f"Tell me at {params['notify_time'][:5]} the evening before if "
                f"{params['condition']} is forecast on {day_list(params['days'])}")
    text = f"Tell me when email from “{params['from_contains']}” arrives"
    if params.get("subject_contains"):
        text += f" with “{params['subject_contains']}” in the subject"
    return text


# ---------- plain English → draft ----------

_DAY_WORDS = {
    "mon": 0, "monday": 0, "mondays": 0, "tue": 1, "tues": 1, "tuesday": 1, "tuesdays": 1,
    "wed": 2, "wednesday": 2, "wednesdays": 2, "thu": 3, "thur": 3, "thurs": 3,
    "thursday": 3, "thursdays": 3, "fri": 4, "friday": 4, "fridays": 4, "sat": 5,
    "saturday": 5, "saturdays": 5, "sun": 6, "sunday": 6, "sundays": 6,
}


def parse_days(text: str) -> list[int]:
    t = text.lower()
    if re.search(r"\b(every ?day|daily|each day)\b", t):
        return list(range(7))
    found: set[int] = set()
    if re.search(r"\bweekdays?\b", t):
        found |= set(range(5))
    if re.search(r"\bweekends?\b", t):
        found |= {5, 6}
    for word in re.findall(r"[a-z]+", t):
        if word in _DAY_WORDS:
            found.add(_DAY_WORDS[word])
    return sorted(found)


def parse_time(text: str) -> time | None:
    m = re.search(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\b", text.lower())
    if not m or (not m.group(2) and not m.group(3)):
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3) == "pm" and hour < 12:
        hour += 12
    if m.group(3) == "am" and hour == 12:
        hour = 0
    return time(hour, minute) if hour < 24 and minute < 60 else None


_CONDITIONS = {"rain": "rain", "rainy": "rain", "showers": "rain", "snow": "snow",
               "frost": "frost", "freezing": "frost", "ice": "frost", "icy": "frost",
               "heat": "heat", "hot": "heat", "heatwave": "heat", "storm": "storm",
               "storms": "storm", "thunder": "storm", "thunderstorm": "storm"}


def parse_simple(text: str) -> tuple[str, dict[str, Any]] | None:
    """A small phrase parser for the common shapes, used when no model is set up."""
    t = " ".join(text.strip().split())
    low = t.lower()
    m = re.search(r"\bemail(?:s)? from (.+?)(?: (?:arrives?|comes? in|lands?|gets? here))?[.!]?$",
                  low)
    if m and re.search(r"\b(tell|let|notify|alert|ping|warn)\b", low):
        sender = t[m.start(1):m.end(1)].strip(" \"'“”")
        return "email", {"from_contains": sender}
    m = re.search(r"\b(water|steps|exercise|workout|sleep|slept)\b.*?\b(?:under|below|less "
                  r"than|fewer than|lower than)\s+(\d[\d,]*(?:\.\d+)?)\s*(ml|l|lit(?:re|er)s?|"
                  r"steps|min(?:ute)?s?|h|hours?|hrs?)?\b", low)
    if m and re.search(r"\b(tell|let|warn|alert|notify|remind|ping)\b", low):
        metric = {"workout": "exercise", "slept": "sleep"}.get(m.group(1), m.group(1))
        value, unit = float(m.group(2).replace(",", "")), m.group(3) or ""
        if unit in ("l", "litre", "litres", "liter", "liters"):
            value *= 1000
        elif unit.startswith("h") or (metric == "sleep" and not unit and value <= 24):
            value *= 60
        rest = low[:m.start(2)] + low[m.end():]
        params = {"metric": metric, "below": value, "days": parse_days(rest) or list(range(7))}
        at = parse_time(rest)
        if at:
            params["time"] = at.isoformat()
        return "health", params
    cond = next((c for w, c in _CONDITIONS.items() if re.search(rf"\b{w}\b", low)), None)
    if cond and re.search(r"\b(tell|let|warn|alert|notify)\b", low):
        days = parse_days(low)
        if days:
            params: dict[str, Any] = {"days": days, "condition": cond}
            at = parse_time(low)
            if at:
                params["notify_time"] = at.isoformat()
            return "weather", params
    m = re.search(r"remind me(?: to)? (.+)$", t, re.I)
    if m:
        message = m.group(1).strip(" .")
        before = t[:m.start()]
        days, at = parse_days(before), parse_time(before)
        # "remind me to X every Friday at 5pm": the schedule comes after the message
        tail = re.search(r"\b(every|on|each)\b.*$", message, re.I)
        if tail and (parse_days(tail.group(0)) or parse_time(tail.group(0))):
            days = days or parse_days(tail.group(0))
            at = at or parse_time(tail.group(0))
            message = message[:tail.start()].strip(" ,.")
        if days and at and message:
            return "reminder", {"days": days, "time": at.isoformat(), "message": message}
    return None


class _ModelDraft(BaseModel):
    kind: Kind | Literal["unsupported"]
    days: list[int] | None = None
    time: str | None = None
    message: str | None = None
    condition: Condition | None = None
    notify_time: str | None = None
    from_contains: str | None = None
    subject_contains: str | None = None
    metric: Metric | None = None
    below: float | None = None


async def parse(text: str) -> tuple[str, dict[str, Any]]:
    """Turn plain English into (kind, params). Raises RuleError if it can't."""
    if llm.is_configured("fast"):
        try:
            d = await llm.complete_json(
                "fast",
                "Turn the user's request into a standing rule for a personal assistant. "
                "Kinds: 'reminder' (recurring reminder: days, time HH:MM, message), "
                "'weather' (warn the evening before if a condition is forecast on given "
                "days: days, condition rain|snow|frost|heat|storm, optional notify_time "
                "HH:MM), 'email' (tell me when email arrives: from_contains, optional "
                "subject_contains), 'health' (at a time, tell me if today's total is under a "
                "number: metric water|exercise|steps|sleep, below in ml for water, minutes for "
                "exercise and sleep, a count for steps, time HH:MM, days). Days are numbers, "
                "0 = Monday ... 6 = Sunday. If the "
                "request is anything else, use kind 'unsupported'. Rules can only notify; "
                "they never send, buy, delete or change anything.",
                llm.untrusted("request", text[:300]),
                _ModelDraft,
            )
            if d.kind != "unsupported":
                fields = d.model_dump(exclude_none=True, exclude={"kind"})
                return d.kind, validate(d.kind, fields)
        except (llm.LLMError, RuleError) as exc:
            log.info("rule_parse_fallback", reason=type(exc).__name__)
    found = parse_simple(text)
    if found is None:
        raise RuleError("I couldn't turn that into a rule. Try e.g. “every Friday at 17:00 "
                        "remind me to plan the weekend”, “tell me if rain is forecast on "
                        "Mondays and Wednesdays”, “tell me when email from Sam arrives” or "
                        "“at 20:00 tell me if water is under 1500 ml”.")
    return found[0], validate(*found)


# ---------- running rules (worker job) ----------

def _matches(condition: str, day: open_meteo.Day) -> bool:
    code = day.weather_code
    return {
        "rain": day.precipitation_probability >= 60 or code in {61, 63, 65, 80, 81, 82},
        "snow": code in {71, 73, 75, 77, 85, 86},
        "frost": day.temp_min <= 0,
        "heat": day.temp_max >= 28,
        "storm": code >= 95,
    }[condition]


def _due(local: datetime, at: time) -> bool:
    start = datetime.combine(local.date(), at, tzinfo=local.tzinfo)
    return start <= local < start + LATE_LIMIT


async def _run_reminder(db: AsyncSession, rule: StandingRule, local: datetime,
                        now: datetime) -> bool:
    p = ReminderParams.model_validate(rule.params)
    key = local.date().isoformat()
    if local.weekday() not in p.days or not _due(local, p.time) or rule.last_fired_key == key:
        return False
    rule.last_fired_key = key
    await notify(db, rule.owner_user_id, "task", p.message,
                 f"Your standing reminder ({day_list(p.days)} at {p.time:%H:%M}).", now)
    return True


async def _run_weather(db: AsyncSession, rule: StandingRule, local: datetime,
                       now: datetime) -> bool:
    p = WeatherParams.model_validate(rule.params)
    tomorrow: date = local.date() + timedelta(days=1)
    key = tomorrow.isoformat()
    if (tomorrow.weekday() not in p.days or not _due(local, p.notify_time)
            or rule.last_fired_key == key):
        return False
    retry_at = rule.state.get("weather_retry_at")
    if retry_at and datetime.fromisoformat(retry_at) > now:
        return False  # the forecast failed a moment ago; don't ask again every tick
    place = await weather_service.get_place(db, rule.owner_user_id, p.place_id)
    if place is None:
        rule.last_fired_key = key
        return False
    # On failure this raises before marking the day checked, so it's tried again shortly
    # (rules_due records when), still inside the alert window.
    fc = await open_meteo.forecast(place.latitude, place.longitude)
    rule.last_fired_key = key  # checked for tomorrow, whatever the result
    if "weather_retry_at" in rule.state:
        rule.state = {k: v for k, v in rule.state.items() if k != "weather_retry_at"}
    day = next((d for d in fc.days if d.date == key), None)
    if day is None or not _matches(p.condition, day):
        return False
    await notify(db, rule.owner_user_id, "weather",
                 f"{p.condition.capitalize()} forecast tomorrow in {place.label}",
                 f"{tomorrow:%A}: {describe(day.weather_code).lower()}, "
                 f"{round(day.temp_max)}°/{round(day.temp_min)}°, "
                 f"{day.precipitation_probability}% chance of rain. You asked to know on "
                 f"{day_list(p.days)}.", now)
    return True


async def _run_email(db: AsyncSession, rule: StandingRule, now: datetime) -> int:
    p = EmailParams.model_validate(rule.params)
    since = datetime.fromisoformat(rule.state.get("last_seen") or rule.created_at.isoformat())
    rows = (await db.scalars(
        select(EmailMessage).where(EmailMessage.owner_user_id == rule.owner_user_id,
                                   EmailMessage.received_at > since)
        .order_by(EmailMessage.received_at).limit(50))).all()
    if not rows:
        return 0
    rule.state = {**rule.state, "last_seen": rows[-1].received_at.isoformat()}
    needle = p.from_contains.lower()
    hits = [m for m in rows
            if needle in f"{m.from_name or ''} {m.from_addr or ''}".lower()
            and (not p.subject_contains or p.subject_contains.lower() in m.subject.lower())]
    if not hits:
        return 0
    if len(hits) == 1:
        m = hits[0]
        await notify(db, rule.owner_user_id, "email", f"Email from {m.from_name or m.from_addr}",
                     m.subject or "(no subject)", now)
    else:
        await notify(db, rule.owner_user_id, "email",
                     f"{len(hits)} emails from “{p.from_contains}”",
                     "; ".join(m.subject or "(no subject)" for m in hits[:5]), now)
    return 1


async def _run_health(db: AsyncSession, rule: StandingRule, local: datetime,
                      now: datetime) -> bool:
    p = HealthParams.model_validate(rule.params)
    key = local.date().isoformat()
    if local.weekday() not in p.days or not _due(local, p.time) or rule.last_fired_key == key:
        return False
    rule.last_fired_key = key
    profile = await db.get(HealthProfile, rule.owner_user_id)
    if profile is None or not profile.enabled:
        return False
    start, end = day_bounds(now, local.tzinfo)
    t = await health_service.totals(db, rule.owner_user_id, start, end)
    value = {"water": t.water_ml, "exercise": t.exercise_min, "steps": t.steps,
             "sleep": t.sleep_min}[p.metric]
    if value is None or value >= p.below:
        return False
    title = {"water": f"Water so far today: {metric_amount('water', value)}",
             "exercise": f"Exercise so far today: {metric_amount('exercise', value)}",
             "steps": f"Steps so far today: {metric_amount('steps', value)}",
             "sleep": f"Last night's sleep: {metric_amount('sleep', value)}"}[p.metric]
    await notify(db, rule.owner_user_id, "health", title,
                 f"Under the {metric_amount(p.metric, p.below)} you asked to hear about "
                 f"({day_list(p.days)} at {p.time:%H:%M}).", now)
    return True


WEATHER_RETRY = timedelta(minutes=10)


RULE_PAGE = 200  # rules locked and run per commit


async def rules_due(db: AsyncSession, now: datetime) -> int:
    """Worker job: run every enabled rule that's due. Each rule in its own savepoint, so one
    rule's error (of any kind) is undone on its own and the others still run. A page at a
    time, committed as it goes: locks are held for one page, not every rule at once."""
    fired = 0
    after: uuid.UUID | None = None
    while True:
        page = (select(StandingRule, Profile.timezone)
                .outerjoin(Profile, Profile.user_id == StandingRule.owner_user_id)
                .where(StandingRule.enabled.is_(True)))
        if after is not None:
            page = page.where(StandingRule.id > after)
        rows = (await db.execute(page.order_by(StandingRule.id).limit(RULE_PAGE)
                                 .with_for_update(of=StandingRule, skip_locked=True))).all()
        if not rows:
            break
        after = rows[-1][0].id
        fired += await _run_page(db, rows, now)
        await db.commit()
    return fired


async def _run_page(db: AsyncSession, rows: Sequence[Row[tuple[StandingRule, str | None]]],
                    now: datetime) -> int:
    fired = 0
    for rule, tz_name in rows:
        local = now.astimezone(zone(tz_name))
        rule_id, kind = str(rule.id), rule.kind  # plain values: a savepoint rollback expires
        try:
            async with db.begin_nested():
                if kind == "reminder":
                    fired += await _run_reminder(db, rule, local, now)
                elif kind == "weather":
                    fired += await _run_weather(db, rule, local, now)
                elif kind == "email":
                    fired += await _run_email(db, rule, now)
                elif kind == "health":
                    fired += await _run_health(db, rule, local, now)
        except open_meteo.WeatherError:
            log.warning("rule_failed", rule_id=rule_id, kind=kind)
            # The savepoint undid the retry time; keep it, so the next tick waits.
            await _note_weather_retry(db, rule_id, now)
        except Exception as exc:  # noqa: BLE001 - one bad rule mustn't stop everyone's
            log.warning("rule_failed", rule_id=rule_id, kind=kind, error=type(exc).__name__)
    return fired


async def _note_weather_retry(db: AsyncSession, rule_id: str, now: datetime) -> None:
    rule = await db.get(StandingRule, uuid.UUID(rule_id), populate_existing=True)
    if rule is not None:
        rule.state = {**rule.state, "weather_retry_at": (now + WEATHER_RETRY).isoformat()}
