"""Open-Meteo forecast and geocoding client, with a small in-process cache."""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.config import get_settings
from app.services import usage

transport: httpx.AsyncBaseTransport | None = None
CACHE_SECONDS = 600
_cache: dict[tuple[float, float], tuple[float, "Forecast"]] = {}


class WeatherError(Exception):
    pass


@dataclass
class Hour:
    time: str  # local ISO time at the place, e.g. 2026-11-29T15:00
    temperature: float
    precipitation: float  # mm
    precipitation_probability: int  # %
    weather_code: int
    wind_gusts: float  # km/h


@dataclass
class Day:
    date: str
    temp_min: float
    temp_max: float
    precipitation_probability: int
    weather_code: int
    # Forecast only (not in daily_range): feels-like extremes, UV and daylight.
    feels_max: float | None = None
    feels_min: float | None = None
    uv_max: float | None = None
    sunrise: str | None = None  # local ISO time
    sunset: str | None = None


@dataclass
class AirQuality:
    us_aqi: int | None  # now
    pm2_5: float | None
    peak_aqi: int | None  # highest in the next 24 hours
    peak_time: str | None  # local ISO time of that peak


@dataclass
class Forecast:
    timezone: str
    utc_offset_seconds: int
    current_time: str
    temperature: float
    apparent_temperature: float
    precipitation: float
    weather_code: int
    wind_speed: float
    hours: list[Hour] = field(default_factory=list)
    days: list[Day] = field(default_factory=list)
    is_day: bool = True


@dataclass
class PlaceResult:
    name: str
    latitude: float
    longitude: float
    timezone: str
    country_code: str | None = None


# Open-Meteo forecasts reach 16 days ahead (today plus 15).
MAX_FORECAST_DAYS = 16
_range_cache: dict[tuple[float, float, str, str], tuple[float, list[Day]]] = {}


CACHE_MAX = 2000  # entries per cache: coordinates can be anything, so memory must stay bounded


def _remember(cache: dict, key: Any, value: Any) -> None:  # type: ignore[type-arg]
    """Store, dropping the oldest entries once the cache is full."""
    cache.pop(key, None)
    cache[key] = value
    while len(cache) > CACHE_MAX:
        cache.pop(next(iter(cache)))


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10, transport=transport,
                             event_hooks=usage.http_hooks("open_meteo"))


async def search(query: str) -> list[PlaceResult]:
    url = f"{get_settings().open_meteo_geocoding_url}/search"
    try:
        async with _client() as c:
            res = await c.get(url, params={"name": query, "count": 5, "language": "en"})
        res.raise_for_status()
        rows = res.json().get("results") or []
    except (httpx.HTTPError, ValueError) as exc:
        raise WeatherError("Place search is unavailable") from exc
    return [
        PlaceResult(
            name=", ".join(p for p in (r.get("name"), r.get("admin1"), r.get("country")) if p),
            latitude=r["latitude"], longitude=r["longitude"], timezone=r.get("timezone", "UTC"),
            country_code=(r.get("country_code") or None),
        )
        for r in rows
    ]


_reverse_cache: dict[tuple[float, float], str | None] = {}
_reverse_lock = asyncio.Lock()
_reverse_last = [0.0]


async def reverse(latitude: float, longitude: float) -> str | None:
    """The town at these coordinates ("Leeds, England, United Kingdom"), or None if unknown.

    Asked at city level from OpenStreetMap Nominatim, once per spot (about 1 km), so only a
    rounded position leaves the server and never anything about the user.
    """
    key = (round(latitude, 2), round(longitude, 2))
    if key in _reverse_cache:
        return _reverse_cache[key]
    async with _reverse_lock:  # Nominatim's policy: at most one request a second
        wait = _reverse_last[0] + 1.0 - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _reverse_last[0] = time.monotonic()
    params: dict[str, str | float] = {"lat": key[0], "lon": key[1], "format": "jsonv2",
                                      "zoom": 10, "accept-language": "en"}
    try:
        async with _client() as c:
            res = await c.get(f"{get_settings().reverse_geocoding_url}/reverse", params=params,
                              headers={"User-Agent": "PersonalAIAgent/1.0 (weather places)"})
        res.raise_for_status()
        addr = res.json().get("address") or {}
    except (httpx.HTTPError, ValueError, AttributeError):
        return None  # not cached: try again next time
    town = next((addr[k] for k in ("city", "town", "village", "municipality", "suburb",
                                   "county") if addr.get(k)), None)
    parts = [town, addr.get("state"), addr.get("country")]
    name = ", ".join(dict.fromkeys(p for p in parts if p)) or None
    _remember(_reverse_cache, key, name)
    return name


async def forecast(latitude: float, longitude: float) -> Forecast:
    key = (round(latitude, 2), round(longitude, 2))
    hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "current": "temperature_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m,"
                   "is_day",
        "hourly": "temperature_2m,precipitation,precipitation_probability,weather_code,"
                  "wind_gusts_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max,apparent_temperature_max,"
                 "apparent_temperature_min,uv_index_max,sunrise,sunset",
        "timezone": "auto",
        "forecast_days": 5,
    }
    try:
        async with _client() as c:
            res = await c.get(f"{get_settings().open_meteo_base_url}/forecast", params=params)
        res.raise_for_status()
        data = res.json()
        cur, h, d = data["current"], data["hourly"], data["daily"]
        result = Forecast(
            timezone=data.get("timezone", "UTC"),
            utc_offset_seconds=int(data.get("utc_offset_seconds", 0)),
            current_time=cur["time"],
            temperature=cur["temperature_2m"],
            apparent_temperature=cur["apparent_temperature"],
            precipitation=cur["precipitation"],
            weather_code=int(cur["weather_code"]),
            wind_speed=cur["wind_speed_10m"],
            is_day=bool(cur.get("is_day", 1)),
            hours=[
                Hour(t, h["temperature_2m"][i], h["precipitation"][i] or 0.0,
                     int(h["precipitation_probability"][i] or 0), int(h["weather_code"][i]),
                     h["wind_gusts_10m"][i] or 0.0)
                for i, t in enumerate(h["time"])
            ],
            days=[
                Day(t, d["temperature_2m_min"][i], d["temperature_2m_max"][i],
                    int(d["precipitation_probability_max"][i] or 0), int(d["weather_code"][i]),
                    feels_max=_at(d, "apparent_temperature_max", i),
                    feels_min=_at(d, "apparent_temperature_min", i),
                    uv_max=_at(d, "uv_index_max", i),
                    sunrise=_at(d, "sunrise", i), sunset=_at(d, "sunset", i))
                for i, t in enumerate(d["time"])
            ],
        )
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise WeatherError("Forecast is unavailable right now") from exc
    _remember(_cache, key, (time.monotonic() + CACHE_SECONDS, result))
    return result


def _at(block: dict, key: str, i: int):  # type: ignore[no-untyped-def]
    """block[key][i], or None when the field or value is missing."""
    values = block.get(key) or []
    return values[i] if i < len(values) else None


_air_cache: dict[tuple[float, float], tuple[float, AirQuality]] = {}
AIR_CACHE_SECONDS = 1800


async def air_quality(latitude: float, longitude: float) -> AirQuality:
    """US AQI now and its peak over the next 24 hours (Open-Meteo air quality, free)."""
    key = (round(latitude, 2), round(longitude, 2))
    hit = _air_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    params = {"latitude": latitude, "longitude": longitude, "timezone": "auto",
              "current": "us_aqi,pm2_5", "hourly": "us_aqi", "forecast_days": 2}
    try:
        async with _client() as c:
            res = await c.get(f"{get_settings().open_meteo_air_url}/air-quality", params=params)
        res.raise_for_status()
        data = res.json()
        cur, h = data.get("current") or {}, data.get("hourly") or {}
        now = cur.get("time", "")
        upcoming = [(t, v) for t, v in zip(h.get("time", []), h.get("us_aqi", []), strict=False)
                    if v is not None and t >= now[:13]][:24]
        peak = max(upcoming, key=lambda p: p[1]) if upcoming else (None, None)
        result = AirQuality(
            us_aqi=int(cur["us_aqi"]) if cur.get("us_aqi") is not None else None,
            pm2_5=cur.get("pm2_5"),
            peak_aqi=int(peak[1]) if peak[1] is not None else None, peak_time=peak[0])
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        raise WeatherError("Air quality is unavailable right now") from exc
    _remember(_air_cache, key, (time.monotonic() + AIR_CACHE_SECONDS, result))
    return result


async def daily_range(latitude: float, longitude: float, start: str, end: str) -> list[Day]:
    """Daily forecast for start..end (ISO dates, local to the place), within the 16-day window."""
    key = (round(latitude, 2), round(longitude, 2), start, end)
    hit = _range_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    params = {
        "latitude": latitude, "longitude": longitude, "timezone": "auto",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max",
        "start_date": start, "end_date": end,
    }
    try:
        async with _client() as c:
            res = await c.get(f"{get_settings().open_meteo_base_url}/forecast", params=params)
        res.raise_for_status()
        d = res.json()["daily"]
        days = [
            Day(t, d["temperature_2m_min"][i], d["temperature_2m_max"][i],
                int(d["precipitation_probability_max"][i] or 0), int(d["weather_code"][i]))
            for i, t in enumerate(d["time"])
            if d["temperature_2m_max"][i] is not None
        ]
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise WeatherError("Forecast is unavailable right now") from exc
    _remember(_range_cache, key, (time.monotonic() + CACHE_SECONDS, days))
    return days
