"""Weather Agent runtime: forecasts for saved places and severe-weather alerts."""

import uuid
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import log
from app.integrations import open_meteo
from app.models import SavedPlace, Task, WeatherAlertLog
from app.notifications.service import notify
from app.weather.rules import CLIMATE_KINDS, aqi_label, climate_warnings, describe, detect

MAX_PLACES = 10


async def make_primary(db: AsyncSession, user_id: uuid.UUID, place: SavedPlace) -> None:
    await db.execute(update(SavedPlace).where(SavedPlace.owner_user_id == user_id)
                     .values(is_primary=False))
    place.is_primary = True


async def remove_place(db: AsyncSession, user_id: uuid.UUID, place: SavedPlace) -> None:
    """Delete a saved place; if it was the main one, the next becomes main. Doesn't commit."""
    was_primary = place.is_primary
    await db.delete(place)
    await db.flush()
    if was_primary:
        rest = await places(db, user_id)
        if rest:
            rest[0].is_primary = True


async def places(db: AsyncSession, user_id: uuid.UUID) -> list[SavedPlace]:
    q = (select(SavedPlace).where(SavedPlace.owner_user_id == user_id)
         .order_by(SavedPlace.is_primary.desc(), SavedPlace.created_at))
    return list((await db.scalars(q)).all())


async def get_place(db: AsyncSession, user_id: uuid.UUID,
                    place_id: uuid.UUID | None) -> SavedPlace | None:
    if place_id is None:
        rows = await places(db, user_id)
        return rows[0] if rows else None
    place = await db.get(SavedPlace, place_id)
    return place if place and place.owner_user_id == user_id else None


def _next_hours(fc: open_meteo.Forecast, count: int) -> list[open_meteo.Hour]:
    current_hour = fc.current_time[:13]
    upcoming = [h for h in fc.hours if h.time[:13] >= current_hour]
    return upcoming[:count]


def forecast_view(place: SavedPlace, fc: open_meteo.Forecast,
                  air: open_meteo.AirQuality | None = None) -> dict:
    hours = _next_hours(fc, 12)
    today = fc.days[0] if fc.days else None
    return {
        "place": {"id": str(place.id), "label": place.label, "name": place.name},
        "timezone": fc.timezone,
        "utc_offset_seconds": fc.utc_offset_seconds,
        "current": {
            "temperature": fc.temperature,
            "feels_like": fc.apparent_temperature,
            "wind_speed": fc.wind_speed,
            "precipitation": fc.precipitation,
            "summary": describe(fc.weather_code),
            "weather_code": fc.weather_code,
            "rain_probability": hours[0].precipitation_probability if hours else 0,
            "is_day": fc.is_day,
            "local_time": fc.current_time,
            "sunrise": today.sunrise if today else None,
            "sunset": today.sunset if today else None,
            "uv_max": today.uv_max if today else None,
        },
        "air": None if air is None else {
            "us_aqi": air.us_aqi, "pm2_5": air.pm2_5, "peak_aqi": air.peak_aqi,
            "peak_time": air.peak_time, "label": aqi_label(air.us_aqi),
        },
        "hourly": [asdict(h) for h in hours],
        "daily": [asdict(d) | {"summary": describe(d.weather_code)} for d in fc.days],
        "warnings": [asdict(w) for w in detect(hours)],
        "climate": [asdict(w) for w in climate_warnings(fc.days, air)],
    }


async def air_or_none(place: SavedPlace) -> open_meteo.AirQuality | None:
    """Air quality, or None when it can't be had (it must never block the forecast)."""
    try:
        return await open_meteo.air_quality(place.latitude, place.longitude)
    except open_meteo.WeatherError:
        log.info("air_quality_unavailable")
        return None


def _local_to_utc(local_iso: str, offset_seconds: int) -> datetime:
    naive = datetime.fromisoformat(local_iso)
    return (naive - timedelta(seconds=offset_seconds)).replace(tzinfo=UTC)


async def _clashing_task(db: AsyncSession, user_id: uuid.UUID, start: datetime,
                         end: datetime) -> Task | None:
    return await db.scalar(
        select(Task).where(Task.owner_user_id == user_id, Task.status == "open",
                           Task.due_at >= start - timedelta(hours=1), Task.due_at <= end)
        .order_by(Task.due_at).limit(1))


async def _logged_recently(db: AsyncSession, place_id: uuid.UUID, kind: str,
                           since: datetime) -> bool:
    """A multi-day warning (heatwave, cold wave) is sent once, not again every morning."""
    return await db.scalar(select(WeatherAlertLog.id).where(
        WeatherAlertLog.place_id == place_id, WeatherAlertLog.alert_key.like(f"%:{kind}"),
        WeatherAlertLog.created_at >= since).limit(1)) is not None


async def check_place(db: AsyncSession, place: SavedPlace, now: datetime) -> int:
    """Send any new warnings for this place. Returns how many alerts were created."""
    fc = await open_meteo.forecast(place.latitude, place.longitude)
    place.last_checked_at = now
    air = await air_or_none(place)
    sent = 0
    found = detect(_next_hours(fc, 12)) + [
        w for w in climate_warnings(fc.days, air) if w.kind in CLIMATE_KINDS]
    for w in found:
        if w.kind in ("heatwave", "cold_wave") and await _logged_recently(
                db, place.id, w.kind, now - timedelta(days=3)):
            continue
        key = f"{w.start[:10]}:{w.kind}"
        try:
            async with db.begin_nested():
                db.add(WeatherAlertLog(place_id=place.id, alert_key=key))
        except IntegrityError:
            continue  # already warned about this today
        body = f"{place.label}: {w.title[0].lower()}{w.title[1:]}."
        if w.kind not in CLIMATE_KINDS:  # hourly warnings: check the task list for clashes
            start = _local_to_utc(w.start, fc.utc_offset_seconds)
            end = _local_to_utc(w.end, fc.utc_offset_seconds) + timedelta(hours=1)
            clash = await _clashing_task(db, place.owner_user_id, start, end)
            if clash:
                body += f" Overlaps “{clash.title}”."
            title = f"{w.title} in {place.label}"
        else:
            title = f"{w.title.split(':')[0]} in {place.label}"
        await notify(db, place.owner_user_id, "weather", title, body, now, urgent=w.urgent)
        sent += 1
    return sent


async def check_due_places(db: AsyncSession, now: datetime) -> int:
    """Worker job: check places not checked for WEATHER_CHECK_MINUTES."""
    cutoff = now - timedelta(minutes=get_settings().weather_check_minutes)
    due = (await db.scalars(
        select(SavedPlace)
        .where(SavedPlace.alerts_enabled.is_(True),
               (SavedPlace.last_checked_at.is_(None)) | (SavedPlace.last_checked_at <= cutoff))
        .limit(50).with_for_update(skip_locked=True)
    )).all()
    sent = 0
    for place in due:
        try:
            sent += await check_place(db, place, now)
        except open_meteo.WeatherError:
            place.last_checked_at = now  # try again next interval
    await db.commit()
    return sent
