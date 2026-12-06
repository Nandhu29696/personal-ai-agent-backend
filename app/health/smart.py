"""Health & Wellness Agent, the smarter parts (H3).

- Plain-words logging: "drank 500 ml water and ran 30 min" -> draft entries to confirm.
- Suggestions: fixed rules by default. Model suggestions only when the user turned on
  `ai_tips`, and then the model sees only numbers (totals and goals), never names, notes or
  medicines. Anything that reads like medical advice is dropped.
- A weather link: a workout planned today and rain forecast -> suggest an indoor session.
- Workout plans: built from fixed templates and added to tasks only after approval.
- A weekly report, sent on Sunday evening, also shown as a printable page.
"""

import json
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import AutonomyLevel, ProposedAction
from app.core.logging import log
from app.health import service as health
from app.integrations import open_meteo
from app.models import (
    Appointment,
    Approval,
    HealthProfile,
    JobRun,
    MedicationDose,
    Profile,
    Task,
)
from app.notifications.service import notify
from app.services import approvals, llm
from app.services.timeutil import day_bounds, user_zone, zone
from app.weather import service as weather_service

AI_TIPS_EVERY = timedelta(hours=3)
REPORT_JOB = "health_report"
REPORT_EVERY = timedelta(minutes=15)
REPORT_HOUR = 18  # Sunday, local time
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def minutes_text(minutes: float | None) -> str:
    if minutes is None:
        return "–"
    h, m = divmod(round(minutes), 60)
    return f"{h} h {m} m" if h and m else f"{h} h" if h else f"{m} min"


# ---- plain words -> draft log entries --------------------------------------------------

_NUMBER_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                 "six": 6, "seven": 7, "eight": 8}
_CONTAINER_ML = {"glass": 250, "cup": 250, "mug": 250, "bottle": 500}
_ACTIVITIES = {
    "ran": "Run", "run": "Run", "running": "Run", "jogged": "Jog", "jog": "Jog",
    "jogging": "Jog", "walked": "Walk", "walk": "Walk", "walking": "Walk", "cycled": "Cycling",
    "biked": "Cycling", "cycling": "Cycling", "bike": "Cycling", "swam": "Swim",
    "swim": "Swim", "swimming": "Swim", "yoga": "Yoga", "gym": "Gym", "workout": "Workout",
    "worked out": "Workout", "exercised": "Workout", "lifted": "Strength",
    "weights": "Strength", "stretched": "Stretching", "stretching": "Stretching",
    "hiked": "Hike", "hike": "Hike", "danced": "Dance", "pilates": "Pilates",
}
_MOODS = {"great": 5, "amazing": 5, "fantastic": 5, "good": 4, "happy": 4, "well": 4,
          "okay": 3, "ok": 3, "fine": 3, "alright": 3, "meh": 2, "tired": 2, "low": 2,
          "stressed": 2, "sad": 2, "bad": 1, "awful": 1, "terrible": 1, "rough": 1}
_MOOD_NAMES = {1: "rough", 2: "low", 3: "okay", 4: "good", 5: "great"}
_SLOTS = {"breakfast": "breakfast", "lunch": "lunch", "dinner": "dinner",
          "supper": "dinner", "snack": "snack", "a snack": "snack"}
_SPLIT = re.compile(
    r"[,;\n]|\.(?!\d)|\bthen\b|\band\b(?=\s+(?:i\s+)?(?:drank|drink|had|ate|ran|walked|jogged|"
    r"cycled|swam|slept|did|went|feel|felt|am feeling|mood|weigh|weighed|hiked|lifted)\b)",
    re.I)


def _slot_for_hour(hour: int) -> str:
    return "breakfast" if hour < 11 else "lunch" if hour < 15 else (
        "dinner" if 17 <= hour < 22 else "snack")


def _clock(hour: int, minute: int, ampm: str | None, bed: bool) -> time | None:
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    elif ampm is None and bed:
        hour = 0 if hour == 12 else hour + 12 if 6 <= hour <= 11 else hour
    return time(hour, minute) if hour < 24 and minute < 60 else None


def sleep_window(bed: time, wake: time, local_now: datetime) -> tuple[datetime, datetime]:
    """Wake is the latest past `wake` time; bed is the `bed` time before it."""
    end = datetime.combine(local_now.date(), wake, local_now.tzinfo)
    if end > local_now:
        end -= timedelta(days=1)
    start = datetime.combine(end.date(), bed, local_now.tzinfo)
    if start >= end:
        start -= timedelta(days=1)
    return start, end


def _sleep_draft(start: datetime, end: datetime) -> dict[str, Any]:
    minutes = (end - start).total_seconds() / 60
    return {"kind": "sleep", "sleep_start": start.isoformat(), "logged_at": end.isoformat(),
            "label": f"Sleep {start:%H:%M} → {end:%H:%M} ({minutes_text(minutes)})"}


def _parse_sleep(c: str, local_now: datetime) -> dict[str, Any] | None:
    if not re.search(r"\b(slept|sleep|bed|woke)\b", c):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:h|hours?|hrs?)\b"
                  r"(?:\s+(?:and\s+)?(\d+)\s*(?:m|min|mins|minutes))?", c)
    if m:
        minutes = float(m.group(1)) * 60 + int(m.group(2) or 0)
        # Wake now if it's still morning, else this morning at 07:00.
        end = local_now if local_now.hour < 12 else local_now.replace(hour=7, minute=0,
                                                                     second=0, microsecond=0)
        return _sleep_draft(end - timedelta(minutes=minutes), end)
    times = re.findall(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\b", c)
    if len(times) >= 2:
        bed = _clock(int(times[0][0]), int(times[0][1] or 0), times[0][2] or None, bed=True)
        wake = _clock(int(times[1][0]), int(times[1][1] or 0), times[1][2] or None, bed=False)
        if bed and wake:
            return _sleep_draft(*sleep_window(bed, wake, local_now))
    return None


def _parse_water(c: str) -> dict[str, Any] | None:
    if "water" not in c and not re.search(r"\b(drank|drink)\b", c):
        return None
    ml: float | None = None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(ml|millilit(?:re|er)s?|l|lit(?:re|er)s?)\b", c)
    if m:
        ml = float(m.group(1)) * (1 if m.group(2).startswith("m") else 1000)
    elif "water" in c:
        m = re.search(r"\b(\d+|a|an|one|two|three|four|five|six|seven|eight)\s+"
                      r"(glass|cup|mug|bottle)(?:es|s)?\b", c)
        if m:
            count = int(m.group(1)) if m.group(1).isdigit() else _NUMBER_WORDS[m.group(1)]
            ml = count * _CONTAINER_ML[m.group(2)]
    if not ml or ml > 10_000:
        return None
    return {"kind": "water", "amount": round(ml), "label": f"Water {round(ml)} ml"}


def _parse_exercise(c: str) -> dict[str, Any] | None:
    activity = next((name for word, name in _ACTIVITIES.items()
                     if re.search(rf"\b{word}\b", c)), None)
    if activity is None:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(minutes?|mins?|m|hours?|hrs?|h)\b", c)
    if m:
        minutes = float(m.group(1)) * (60 if m.group(2).startswith("h") else 1)
    elif re.search(r"\bhalf an hour\b", c):
        minutes = 30
    elif re.search(r"\ban hour\b", c):
        minutes = 60
    else:
        return None
    if not 1 <= minutes <= 600:
        return None
    km = re.search(r"(\d+(?:\.\d+)?)\s*(km|k|kilomet(?:re|er)s?|miles?)\b", c)
    note = f"{activity} {km.group(1)} {'mi' if km.group(2).startswith('mile') else 'km'}" \
        if km else activity
    return {"kind": "exercise", "amount": round(minutes), "note": note,
            "label": f"{note}, {round(minutes)} min"}


def _parse_weight(c: str) -> dict[str, Any] | None:
    m = re.search(r"\bweigh(?:ed|t|ing)?\s*(?:is\s+|was\s+|in at\s+)?(\d+(?:\.\d+)?)\s*"
                  r"(kg|kgs|kilos?|lbs?|pounds)?\b", c)
    if not m:
        return None
    kg = float(m.group(1)) * (0.4536 if (m.group(2) or "").startswith(("lb", "pound")) else 1)
    if not 20 <= kg <= 400:
        return None
    return {"kind": "weight", "amount": round(kg, 1), "label": f"Weight {round(kg, 1)} kg"}


def _parse_mood(c: str) -> dict[str, Any] | None:
    m = re.search(r"\bmood(?:\s+is|\s+was)?\s+([1-5])\b", c)
    score = int(m.group(1)) if m else None
    if score is None:
        m = re.search(r"\b(?:feel|feeling|felt|mood(?:\s+is|\s+was)?)\s+(?:very\s+|really\s+|"
                      r"pretty\s+|quite\s+|a bit\s+|so\s+)?([a-z]+)", c)
        score = _MOODS.get(m.group(1)) if m else None
    if score is None:
        return None
    return {"kind": "mood", "amount": score,
            "label": f"Mood: {_MOOD_NAMES[score]} ({score}/5)"}


def _parse_meal(raw: str, c: str, local_now: datetime) -> dict[str, Any] | None:
    slot, food = None, None
    m = re.search(r"\b(?:had|ate|eaten|eat)\s+(.+?)\s+for\s+(breakfast|lunch|dinner|supper|"
                  r"a snack|snack)\b", c)
    if m:
        slot, food = _SLOTS[m.group(2)], raw[m.start(1):m.end(1)]
    else:
        m = re.search(r"\b(?:for\s+)?(breakfast|lunch|dinner|supper|snack)\s*(?:was|:|-|"
                      r"i had|i ate|had|ate)?\s+(.+)$", c)
        if m:
            slot, food = _SLOTS[m.group(1)], raw[m.start(2):m.end(2)]
        else:
            m = re.search(r"\b(?:ate|eaten)\s+(.+)$", c)
            if m:
                slot, food = _slot_for_hour(local_now.hour), raw[m.start(1):m.end(1)]
    if not slot or not food:
        return None
    kcal = re.search(r"\(?\b(\d{2,4})\s*(?:kcal|cal|calories)\b\)?", food, re.I)
    if kcal:
        food = (food[:kcal.start()] + food[kcal.end():])
    food = re.sub(r"^(?:some|a|an|the)\s+", "", food.strip(" .!-:"), flags=re.I)
    food = re.sub(r"\s+(?:with|of)$", "", food).strip()
    if not food:
        return None
    draft: dict[str, Any] = {"kind": "meal", "meal_slot": slot, "note": food[:200],
                             "label": f"{slot.capitalize()}: {food[:200]}"}
    if kcal:
        draft["amount"] = int(kcal.group(1))
        draft["label"] += f" ({kcal.group(1)} kcal)"
    return draft


def parse_simple(text: str, local_now: datetime) -> list[dict[str, Any]]:
    """Rule-based reading of short notes. Each clause gives at most one entry."""
    out: list[dict[str, Any]] = []
    for raw in _SPLIT.split(text[:500]):
        raw = (raw or "").strip()
        c = raw.lower()
        if not c:
            continue
        found = (_parse_sleep(c, local_now) or _parse_water(c) or _parse_exercise(c)
                 or _parse_weight(c) or _parse_mood(c) or _parse_meal(raw, c, local_now))
        if found:
            out.append(found)
    return out[:8]


class _ModelEntry(BaseModel):
    kind: Literal["water", "meal", "sleep", "exercise", "weight", "mood", "unsupported"]
    amount: float | None = None
    meal_slot: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    note: str | None = None
    bed_time: str | None = None
    wake_time: str | None = None


class _ModelEntries(BaseModel):
    entries: list[_ModelEntry] = Field(default_factory=list, max_length=8)


def _hhmm(value: str | None) -> time | None:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (value or "").strip())
    return time(int(m.group(1)), int(m.group(2))) if m else None


def _from_model(e: _ModelEntry, local_now: datetime) -> dict[str, Any] | None:
    if e.kind == "sleep":
        bed, wake = _hhmm(e.bed_time), _hhmm(e.wake_time)
        return _sleep_draft(*sleep_window(bed, wake, local_now)) if bed and wake else None
    if e.kind == "water" and e.amount:
        return {"kind": "water", "amount": round(e.amount), "label": f"Water {round(e.amount)} ml"}
    if e.kind == "exercise" and e.amount:
        note = (e.note or "Exercise")[:60]
        return {"kind": "exercise", "amount": round(e.amount), "note": note,
                "label": f"{note}, {round(e.amount)} min"}
    if e.kind == "weight" and e.amount:
        return {"kind": "weight", "amount": round(e.amount, 1),
                "label": f"Weight {round(e.amount, 1)} kg"}
    if e.kind == "mood" and e.amount and 1 <= round(e.amount) <= 5:
        s = round(e.amount)
        return {"kind": "mood", "amount": s, "label": f"Mood: {_MOOD_NAMES[s]} ({s}/5)"}
    if e.kind == "meal" and e.note:
        slot = e.meal_slot or _slot_for_hour(local_now.hour)
        draft: dict[str, Any] = {"kind": "meal", "meal_slot": slot, "note": e.note[:200],
                                 "label": f"{slot.capitalize()}: {e.note[:200]}"}
        if e.amount:
            draft["amount"] = round(e.amount)
        return draft
    return None


async def parse_text(text: str, profile: HealthProfile,
                     local_now: datetime) -> tuple[list[dict[str, Any]], bool]:
    """(drafts, used_ai). The note goes to a model only if the user turned AI on."""
    if profile.ai_tips and llm.is_configured("fast"):
        try:
            got = await llm.complete_json(
                "fast",
                "Turn the user's note about their day into health log entries. Kinds: water "
                "(amount in ml), meal (meal_slot breakfast|lunch|dinner|snack, note = what "
                "they ate, optional amount in kcal), sleep (bed_time and wake_time as 24-hour "
                "HH:MM), exercise (amount in minutes, note = the activity), weight (amount in "
                "kg), mood (amount 1-5). Convert units (1 glass = 250 ml, lb to kg). Skip "
                "anything else, including medicines. Never invent numbers that aren't there. "
                + llm.untrusted_rule("note"),
                llm.untrusted("note", text[:500]),
                _ModelEntries,
            )
            drafts = [d for e in got.entries if (d := _from_model(e, local_now))]
            if drafts:
                return drafts, True
        except llm.LLMError as exc:
            log.info("health_parse_fallback", reason=type(exc).__name__)
    return parse_simple(text, local_now), False


# ---- suggestions -----------------------------------------------------------------------

_NOT_WELLNESS = re.compile(
    r"\b(mg|mcg|dose|dosage|medicat\w*|medicine\w*|pills?|tablets?|prescri\w*|diagnos\w*|"
    r"disease\w*|disorder\w*|treat\w*|cure\w*|symptom\w*|supplement\w*|insulin|blood "
    r"pressure|diabet\w*|calorie deficit|lose weight|weight loss|fast(?:ing)?)\b", re.I)


class _Tip(BaseModel):
    title: str = Field(max_length=80)
    why: str = Field(max_length=240)


class _Tips(BaseModel):
    tips: list[_Tip] = Field(default_factory=list, max_length=3)


async def ai_tips(profile: HealthProfile, today: health.DayTotals,
                  last_week: list[dict[str, Any]], local_now: datetime,
                  now: datetime) -> list[dict[str, str]] | None:
    """Model suggestions from numbers only, cached for a few hours. None: use rule tips."""
    if not profile.ai_tips or not llm.is_configured("fast"):
        return None
    day = local_now.date().isoformat()
    cache = profile.ai_tips_cache or {}
    if cache.get("date") == day and cache.get("at") and \
            now - datetime.fromisoformat(cache["at"]) < AI_TIPS_EVERY:
        return cache.get("tips") or None
    numbers = {
        "local_time": f"{local_now:%H:%M}",
        "goals": {"water_ml": profile.water_goal_ml, "sleep_min": profile.sleep_goal_min,
                  "exercise_min": profile.exercise_goal_min, "steps": profile.steps_goal},
        "today_so_far": {"water_ml": today.water_ml, "exercise_min": today.exercise_min,
                         "sleep_min_last_night": today.sleep_min, "steps": today.steps},
        "last_7_days": [{k: d[k] for k in ("water_ml", "exercise_min", "sleep_min", "steps")}
                        for d in last_week],
    }
    tips: list[dict[str, str]] = []
    try:
        got = await llm.complete_json(
            "fast",
            "You write short, friendly general wellness suggestions from a person's own "
            "tracking numbers (JSON). Give up to 3. Each has a title (at most 8 words) and a "
            "one-sentence 'why' that refers to their numbers. Only talk about drinking water, "
            "sleep routine, movement, steps and regular meals. Never give medical advice; "
            "never mention medicines, doses, supplements, illnesses, diagnoses, calorie "
            "targets or weight loss. If things look good, say what is going well.",
            json.dumps(numbers),
            _Tips,
        )
        tips = [{"key": f"ai{i}", "title": t.title, "why": t.why, "source": "ai"}
                for i, t in enumerate(got.tips)
                if not _NOT_WELLNESS.search(f"{t.title} {t.why}")][:3]
    except llm.LLMError as exc:
        log.info("health_ai_tips_failed", reason=type(exc).__name__)
    # Cache failures too, so a broken model isn't called every minute.
    profile.ai_tips_cache = {"date": day, "at": now.isoformat(), "tips": tips}
    return tips or None


def rain_likely(day: open_meteo.Day) -> bool:
    return (day.precipitation_probability >= 60 or day.weather_code >= 95
            or day.weather_code in {61, 63, 65, 80, 81, 82})


async def weather_tip(db: AsyncSession, user_id: uuid.UUID, start: datetime, end: datetime,
                      local_now: datetime) -> dict[str, str] | None:
    """A planned workout today (a task from a workout plan) and rain on the way."""
    workout = await db.scalar(select(Task).where(
        Task.owner_user_id == user_id, Task.source_agent == "health", Task.status == "open",
        Task.due_at >= start, Task.due_at < end).order_by(Task.due_at).limit(1))
    if workout is None:
        return None
    place = await weather_service.get_place(db, user_id, None)
    if place is None:
        return None
    try:
        fc = await open_meteo.forecast(place.latitude, place.longitude)
    except open_meteo.WeatherError:
        return None
    day = next((d for d in fc.days if d.date == local_now.date().isoformat()), None)
    if day is None or not rain_likely(day):
        return None
    return {"key": "weather", "title": "Rain likely: try an indoor workout",
            "why": f"{day.precipitation_probability}% chance of rain in {place.label} today, "
                   f"and you planned “{workout.title.removeprefix('Workout: ')}”.",
            "source": "rule"}


async def tips_for_today(db: AsyncSession, profile: HealthProfile, today: health.DayTotals,
                         last_week: list[dict[str, Any]], local_now: datetime,
                         start: datetime, end: datetime, now: datetime) -> list[dict[str, str]]:
    weather = await weather_tip(db, profile.user_id, start, end, local_now)
    ai = await ai_tips(profile, today, last_week, local_now, now)
    base = ai if ai is not None else [{**t, "source": "rule"} for t in
                                      health.tips(profile, today, last_week, local_now)]
    return ([weather] if weather else []) + base[: 3 - bool(weather)]


# ---- workout plans (need approval) ------------------------------------------------------

WORKOUT_GOALS: dict[str, list[str]] = {
    "general": ["Brisk walk", "Bodyweight circuit", "Easy cycle or swim",
                "Stretch and mobility"],
    "strength": ["Upper body strength", "Lower body strength", "Core and mobility",
                 "Full body strength"],
    "endurance": ["Easy run or walk", "Intervals", "Long steady session", "Recovery walk"],
    "flexibility": ["Yoga flow", "Hips and back mobility", "Full-body stretch"],
}
MAX_SESSIONS = 56


class WorkoutSession(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    minutes: int = Field(ge=5, le=180)
    due_at: AwareDatetime


class WorkoutPayload(BaseModel):
    goal: str = Field(max_length=20)
    weeks: int = Field(ge=1, le=8)
    sessions: list[WorkoutSession] = Field(min_length=1, max_length=MAX_SESSIONS)


def build_plan(goal: str, days: list[int], at: time, minutes: int, weeks: int, tz: ZoneInfo,
               now: datetime) -> list[dict[str, Any]]:
    """Sessions from tomorrow on the chosen weekdays, a little longer each week (+5 min,
    at most +15). Fixed templates; nothing here is tailored medical guidance."""
    names = WORKOUT_GOALS[goal]
    first = now.astimezone(tz).date() + timedelta(days=1)
    out: list[dict[str, Any]] = []
    for offset in range(weeks * 7):
        day = first + timedelta(days=offset)
        if day.weekday() not in days:
            continue
        length = min(minutes + 5 * (offset // 7), minutes + 15, 180)
        out.append({"title": names[len(out) % len(names)], "minutes": length,
                    "due_at": datetime.combine(day, at, tz).astimezone(UTC).isoformat()})
    return out[:MAX_SESSIONS]


async def _execute_workout(db: AsyncSession, user_id: uuid.UUID, approval_id: uuid.UUID,
                           raw: dict[str, Any]) -> dict[str, Any]:
    payload = WorkoutPayload.model_validate(raw)
    note = (f"Part of your {payload.weeks}-week {payload.goal} plan. Go at your own pace "
            "and stop if anything hurts.")
    tasks = [Task(owner_user_id=user_id, title=f"Workout: {s.title} ({s.minutes} min)",
                  notes=note, due_at=s.due_at, source_agent="health")
             for s in payload.sessions]
    db.add_all(tasks)
    await db.flush()
    return {"task_ids": [str(t.id) for t in tasks]}


approvals.register("health.workout_plan", AutonomyLevel.L2_ACT, WorkoutPayload,
                   _execute_workout)


def _day_list(days: list[int]) -> str:
    days = sorted(days)
    if days == list(range(7)):
        return "every day"
    return ", ".join(DAY_NAMES[d] for d in days)


async def propose_workout(db: AsyncSession, user_id: uuid.UUID, goal: str, days: list[int],
                          at: time, minutes: int, weeks: int,
                          now: datetime) -> tuple[Approval, list[dict[str, Any]]]:
    tz = await user_zone(db, user_id)
    sessions = build_plan(goal, days, at, minutes, weeks, tz, now)
    action = ProposedAction(
        action_type="health.workout_plan", level=AutonomyLevel.L2_ACT,
        summary=f"Add a {weeks}-week {goal} workout plan to your tasks: {len(sessions)} "
                f"sessions, {_day_list(days)} at {at:%H:%M}",
        payload={"goal": goal, "weeks": weeks, "sessions": sessions})
    approval = await approvals.create_proposal(db, user_id, health.AGENT, action)
    return approval, sessions


# ---- weekly report ----------------------------------------------------------------------

def _avg(values: list[float | None]) -> float | None:
    got = [v for v in values if v is not None]
    return round(sum(got) / len(got)) if got else None


async def report(db: AsyncSession, profile: HealthProfile, now: datetime) -> dict[str, Any]:
    """The 7 days ending on `now`'s local day: averages, goal days, doses and what's next."""
    uid = profile.user_id
    tz = await user_zone(db, uid)
    days = await health.week(db, uid, now)
    start, _ = day_bounds(now - timedelta(days=6), tz)
    _, end = day_bounds(now, tz)
    due = min(end, now)
    dose_rows = (await db.execute(
        select(MedicationDose.status, func.count())
        .where(MedicationDose.owner_user_id == uid, MedicationDose.scheduled_at >= start,
               MedicationDose.scheduled_at < due)
        .group_by(MedicationDose.status))).all()
    doses = {s: n for s, n in dose_rows}
    upcoming = await db.scalar(select(func.count()).select_from(Appointment).where(
        Appointment.owner_user_id == uid, Appointment.status == "upcoming",
        Appointment.starts_at >= now, Appointment.starts_at < now + timedelta(days=7)))
    workouts = [d for d in days if d["exercise_min"] > 0]
    has_steps = any(d["steps"] for d in days)
    goal_days = {
        "water": sum(d["water_ml"] >= profile.water_goal_ml for d in days),
        "sleep": sum(d["sleep_min"] is not None and d["sleep_min"] >= profile.sleep_goal_min
                     for d in days),
        "exercise": sum(d["exercise_min"] >= max(profile.exercise_goal_min, 1) for d in days),
        "steps": sum(d["steps"] >= profile.steps_goal for d in days) if has_steps else None,
    }
    averages = {
        "water_ml": _avg([d["water_ml"] for d in days]),
        "sleep_min": _avg([d["sleep_min"] for d in days]),
        "exercise_min": _avg([d["exercise_min"] for d in days]),
        "steps": _avg([d["steps"] for d in days]) if has_steps else None,
    }
    taken, total = doses.get("taken", 0), sum(doses.values())
    lines = [f"Water goal met on {goal_days['water']} of 7 days "
             f"(about {averages['water_ml'] or 0} ml a day)."]
    if averages["sleep_min"] is not None:
        lines.append(f"Average sleep {minutes_text(averages['sleep_min'])}; goal met on "
                     f"{goal_days['sleep']} nights.")
    lines.append(f"Exercise on {len(workouts)} day{'s' if len(workouts) != 1 else ''}, "
                 f"{round(sum(d['exercise_min'] for d in days))} min in total.")
    if has_steps:
        lines.append(f"About {averages['steps']:,} steps a day; goal met on "
                     f"{goal_days['steps']} days.")
    if total:
        lines.append(f"{taken} of {total} medicine doses marked taken.")
    if upcoming:
        lines.append(f"{upcoming} appointment{'s' if upcoming != 1 else ''} in the next 7 days.")
    return {
        "start": days[0]["date"], "end": days[-1]["date"], "days": days,
        "goals": {"water_ml": profile.water_goal_ml, "sleep_min": profile.sleep_goal_min,
                  "exercise_min": profile.exercise_goal_min, "steps": profile.steps_goal},
        "averages": averages, "goal_days": goal_days,
        "doses": {"taken": taken, "total": total}, "appointments_next_week": upcoming or 0,
        "highlights": lines,
    }


def week_key(local: date) -> str:
    year, week_no, _ = local.isocalendar()
    return f"{year}-W{week_no:02d}"


async def _enabled_profiles(db: AsyncSession) -> AsyncIterator[tuple[HealthProfile, str | None]]:
    """Every user with Health turned on, a page at a time, so none is skipped."""
    after = None
    while True:
        page = (select(HealthProfile, Profile.timezone)
                .outerjoin(Profile, Profile.user_id == HealthProfile.user_id)
                .where(HealthProfile.enabled.is_(True)))
        if after is not None:
            page = page.where(HealthProfile.user_id > after)
        rows = (await db.execute(page.order_by(HealthProfile.user_id).limit(500))).all()
        if not rows:
            return
        after = rows[-1][0].user_id
        for profile, tz_name in rows:
            yield profile, tz_name


async def weekly_reports(db: AsyncSession, now: datetime) -> int:
    """Sunday from 18:00 local: one "Your health week" notification per user per week.
    The text has numbers only, never medicine names, since it can show on a lock screen."""
    job = await db.get(JobRun, REPORT_JOB, with_for_update=True)
    if job is None:
        job = JobRun(name=REPORT_JOB)
        db.add(job)
    elif job.last_run_at and now - job.last_run_at < REPORT_EVERY:
        return 0
    job.last_run_at = now
    sent = 0
    async for profile, tz_name in _enabled_profiles(db):
        local = now.astimezone(zone(tz_name))
        key = week_key(local.date())
        if local.weekday() != 6 or local.hour < REPORT_HOUR or profile.last_report_week == key:
            continue
        profile.last_report_week = key
        try:
            async with db.begin_nested():  # a database error mustn't spoil the others' run
                data = await report(db, profile, now)
        except Exception:  # noqa: BLE001 - one user's data mustn't stop the rest
            log.exception("health_report_failed")
            continue
        await notify(db, profile.user_id, health.AGENT, "Your health week",
                     " ".join(data["highlights"][:3]) if profile.alert_details
                     else "Your weekly health summary is ready in Health.", now)
        sent += 1
    return sent
