"""Weather Agent: rules (pure), places API, forecasts and alerts. Open-Meteo is mocked."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.integrations import open_meteo
from app.integrations.open_meteo import Hour
from app.models import Notification, SavedPlace
from app.weather import rules
from app.weather.service import check_due_places


def _hour(t: str, precip=0.0, prob=0, code=3, gust=20.0, temp=8.0) -> Hour:  # noqa: ANN001
    return Hour(t, temp, precip, prob, code, gust)


def test_heavy_rain_window_and_title() -> None:
    hours = [_hour("2026-11-29T14:00"), _hour("2026-11-29T15:00", 5, 95, 65),
             _hour("2026-11-29T16:00", 6, 95, 65), _hour("2026-11-29T17:00")]
    [w] = rules.detect(hours)
    assert w.kind == "heavy_rain" and w.title == "Heavy rain 15:00–17:00" and not w.urgent


def test_light_or_unlikely_rain_is_not_a_warning() -> None:
    assert rules.detect([_hour("2026-11-29T15:00", 0.5, 90, 61)]) == []
    assert rules.detect([_hour("2026-11-29T15:00", 2.0, 30, 61)]) == []
    [w] = rules.detect([_hour("2026-11-29T15:00", 2.0, 80, 63)])
    assert w.kind == "rain"


def test_thunder_and_violent_wind_are_urgent() -> None:
    hours = [_hour("2026-11-29T20:00", 3, 90, 95, gust=95)]
    kinds = {w.kind: w.urgent for w in rules.detect(hours)}
    assert kinds["thunderstorm"] is True and kinds["strong_wind"] is True
    assert rules.detect([_hour("2026-11-29T20:00", gust=65)])[0].urgent is False


def test_ice_and_snow() -> None:
    kinds = [w.kind for w in rules.detect([_hour("2026-11-30T06:00", 0.4, 60, 73, temp=-1)])]
    assert "ice" in kinds and "snow" in kinds


def test_describe_codes() -> None:
    assert rules.describe(65) == "Heavy rain" and rules.describe(1234) == "Unsettled"


class FakeMeteo:
    def __init__(self) -> None:
        self.calls = 0
        self.heavy_rain = True
        self.aqi = 40
        self.daily_extra: dict = {}
        self.reverse_requests: list[httpx.Request] = []
        self.reverse_fails = False
        self.towns_found = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        if "nominatim" in str(request.url):
            self.reverse_requests.append(request)
            if self.reverse_fails:
                return httpx.Response(503)
            return httpx.Response(200, json={"address": {
                "city": "Leeds", "state": "England", "country": "United Kingdom"}})
        if "geocoding" in str(request.url):
            if not self.towns_found:
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"results": [
                {"name": "Leeds", "admin1": "England", "country": "United Kingdom",
                 "latitude": 53.8, "longitude": -1.55, "timezone": "Europe/London"}]})
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        times = [(now + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(24)]
        if "air-quality" in str(request.url):
            return httpx.Response(200, json={
                "current": {"time": times[0], "us_aqi": self.aqi, "pm2_5": 9.5},
                "hourly": {"time": times, "us_aqi": [self.aqi + (i % 5) for i in range(24)]}})
        self.calls += 1
        rain = [5.0 if self.heavy_rain and 2 <= i <= 4 else 0.0 for i in range(24)]
        return httpx.Response(200, json={
            "timezone": "GMT", "utc_offset_seconds": 0,
            "current": {"time": times[0], "temperature_2m": 12.0, "apparent_temperature": 9.0,
                        "precipitation": 0.2, "weather_code": 61, "wind_speed_10m": 18.0},
            "hourly": {"time": times, "temperature_2m": [10.0] * 24,
                       "precipitation": rain, "precipitation_probability": [90] * 24,
                       "weather_code": [65 if r else 3 for r in rain],
                       "wind_gusts_10m": [25.0] * 24},
            "daily": {"time": ["2026-11-29", "2026-11-30"], "weather_code": [65, 3],
                      "temperature_2m_max": [12.0, 10.0], "temperature_2m_min": [8.0, 6.0],
                      "precipitation_probability_max": [95, 20], **self.daily_extra},
        })


@pytest.fixture
def meteo(monkeypatch) -> FakeMeteo:
    fake = FakeMeteo()
    monkeypatch.setattr(open_meteo, "transport", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(open_meteo, "_cache", {})
    monkeypatch.setattr(open_meteo, "_air_cache", {})
    monkeypatch.setattr(open_meteo, "_reverse_cache", {})
    return fake


async def _login(client: AsyncClient, email: str = "alex@example.com") -> dict:
    res = await client.post("/api/v1/auth/dev-login", json={"email": email})
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


async def _add_leeds(client: AsyncClient, h: dict) -> dict:
    found = (await client.get("/api/v1/weather/search?q=Leeds", headers=h)).json()[0]
    res = await client.post("/api/v1/weather/places", headers=h, json={"label": "Home", **found})
    assert res.status_code == 201, res.text
    return res.json()


async def test_assistant_weather_works_for_a_town_that_isnt_saved(
        meteo: FakeMeteo, db_session_factory) -> None:
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    from app.assistant import tools  # noqa: PLC0415
    from app.models import User  # noqa: PLC0415
    async with db_session_factory() as db:
        user = User(email="kim@example.com")
        db.add(user)
        await db.commit()
        ctx = tools.ToolContext(db=db, user_id=user.id, tz=ZoneInfo("UTC"), now=datetime.now(UTC))

        # No saved places and no town: ask which town rather than guess.
        assert "error" in (await tools.get_weather(ctx, tools.WeatherArgs())).data

        res = await tools.get_weather(ctx, tools.WeatherArgs(place="Leeds"))
        assert res.data["place"] == "Leeds, England, United Kingdom"
        assert res.data["now"]["temperature"] == 12.0
        assert res.card["label"] == "Leeds" and res.card["place_id"] is None
        # Looking a town up never saves it.
        assert (await db.scalars(select(SavedPlace))).all() == []

        meteo.towns_found = False
        res = await tools.get_weather(ctx, tools.WeatherArgs(place="Nowhereville"))
        assert res.data["error"] == "Couldn't find a town called 'Nowhereville'."


async def test_assistant_weather_prefers_a_saved_place(
        client: AsyncClient, meteo: FakeMeteo, db_session_factory) -> None:
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    from app.assistant import tools  # noqa: PLC0415
    from app.models import User  # noqa: PLC0415
    h = await _login(client)
    home = await _add_leeds(client, h)
    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == "alex@example.com"))
        ctx = tools.ToolContext(db=db, user_id=user.id, tz=ZoneInfo("UTC"), now=datetime.now(UTC))
        for asked in (None, "home"):
            res = await tools.get_weather(ctx, tools.WeatherArgs(place=asked))
            assert res.data["place"] == "Home: Leeds, England, United Kingdom"
            assert res.card["place_id"] == home["id"]


async def test_places_first_is_primary_and_owned(client: AsyncClient, meteo: FakeMeteo) -> None:
    alex = await _login(client)
    sam = await _login(client, "sam@example.com")
    home = await _add_leeds(client, alex)
    assert home["is_primary"] and home["name"] == "Leeds, England, United Kingdom"
    work = (await client.post("/api/v1/weather/places", headers=alex, json={
        "label": "Work", "name": "Bradford", "latitude": 53.79, "longitude": -1.75})).json()
    assert work["is_primary"] is False

    assert (await client.get("/api/v1/weather/places", headers=sam)).json() == []
    other = await client.delete(f"/api/v1/weather/places/{home['id']}", headers=sam)
    assert other.status_code == 404

    await client.delete(f"/api/v1/weather/places/{home['id']}", headers=alex)
    places = (await client.get("/api/v1/weather/places", headers=alex)).json()
    assert [p["label"] for p in places] == ["Work"] and places[0]["is_primary"]


async def test_forecast_view(client: AsyncClient, meteo: FakeMeteo) -> None:
    h = await _login(client)
    assert (await client.get("/api/v1/weather/forecast", headers=h)).status_code == 404
    await _add_leeds(client, h)
    fc = (await client.get("/api/v1/weather/forecast", headers=h)).json()
    assert fc["current"]["summary"] == "Light rain" and len(fc["hourly"]) == 12
    assert fc["warnings"][0]["kind"] == "heavy_rain"
    assert fc["daily"][0]["summary"] == "Heavy rain"
    await client.get("/api/v1/weather/forecast", headers=h)
    assert meteo.calls == 1  # cached for 10 minutes


async def test_alert_sent_once_and_mentions_clashing_task(
    client: AsyncClient, meteo: FakeMeteo, db_session_factory
) -> None:
    h = await _login(client)
    await client.put("/api/v1/notifications/preferences", headers=h,
                     json={"quiet_hours_enabled": False})
    await _add_leeds(client, h)
    due = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=3)
    await client.post("/api/v1/tasks", headers=h,
                      json={"title": "Dentist appointment", "due_at": due.isoformat()})

    now = datetime.now(UTC)
    async with db_session_factory() as db:
        assert await check_due_places(db, now) == 1
    async with db_session_factory() as db:  # checked recently: skipped
        assert await check_due_places(db, now) == 0
    async with db_session_factory() as db:  # due again, same warning: not repeated
        assert await check_due_places(db, now + timedelta(hours=1)) == 0
        n = await db.scalar(select(Notification).where(Notification.source_agent == "weather"))
        assert n.title.startswith("Heavy rain") and "Dentist appointment" in n.body
        assert n.channels == ["push"]


async def test_alerts_can_be_turned_off(client: AsyncClient, meteo: FakeMeteo,
                                        db_session_factory) -> None:
    h = await _login(client)
    place = await _add_leeds(client, h)
    await client.patch(f"/api/v1/weather/places/{place['id']}", headers=h,
                       json={"alerts_enabled": False})
    async with db_session_factory() as db:
        assert await check_due_places(db, datetime.now(UTC)) == 0
        assert (await db.scalar(select(SavedPlace))).last_checked_at is None


async def test_thunderstorm_breaks_quiet_hours(client: AsyncClient, monkeypatch,
                                               db_session_factory) -> None:
    def storm(request: httpx.Request) -> httpx.Response:
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        times = [(now + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(24)]
        return httpx.Response(200, json={
            "timezone": "GMT", "utc_offset_seconds": 0,
            "current": {"time": times[0], "temperature_2m": 15.0, "apparent_temperature": 14.0,
                        "precipitation": 0.0, "weather_code": 3, "wind_speed_10m": 10.0},
            "hourly": {"time": times, "temperature_2m": [15.0] * 24,
                       "precipitation": [2.0] * 24, "precipitation_probability": [80] * 24,
                       "weather_code": [95] * 24, "wind_gusts_10m": [30.0] * 24},
            "daily": {"time": ["2026-11-29"], "weather_code": [95], "temperature_2m_max": [16.0],
                      "temperature_2m_min": [11.0], "precipitation_probability_max": [80]},
        })

    monkeypatch.setattr(open_meteo, "transport", httpx.MockTransport(storm))
    monkeypatch.setattr(open_meteo, "_cache", {})
    h = await _login(client)
    now = datetime.now(UTC)
    start = (now - timedelta(minutes=1)).time().replace(second=0, microsecond=0)
    end = (now - timedelta(minutes=2)).time().replace(second=0, microsecond=0)
    await client.put("/api/v1/notifications/preferences", headers=h,
                     json={"quiet_start": start.isoformat(), "quiet_end": end.isoformat()})
    await client.post("/api/v1/weather/places", headers=h, json={
        "label": "Home", "name": "Leeds", "latitude": 53.8, "longitude": -1.55})
    async with db_session_factory() as db:
        await check_due_places(db, now)
        rows = (await db.scalars(select(Notification))).all()
        by_title = {n.title.split(" ")[0]: n for n in rows}
    assert by_title["Thunderstorms"].held_for_quiet_hours is False
    assert by_title["Rain"].held_for_quiet_hours is True


async def test_weather_agent_through_supervisor(client: AsyncClient, meteo: FakeMeteo) -> None:
    h = await _login(client)
    first = (await client.post("/api/v1/agents/ask", headers=h,
                               json={"text": "what's the weather?"})).json()
    assert "Add a place" in first["results"][0]["summary"]
    await _add_leeds(client, h)
    res = (await client.post("/api/v1/agents/ask", headers=h,
                             json={"text": "will it rain?"})).json()
    assert res["results"][0]["summary"].startswith("Home: 12°, light rain · Heavy rain")


async def test_locate_names_the_town_from_device_position(client: AsyncClient,
                                                          meteo: FakeMeteo) -> None:
    h = await _login(client)
    res = await client.get("/api/v1/weather/locate", headers=h, params={
        "latitude": 53.80123456, "longitude": -1.54987654, "timezone": "Europe/London"})
    assert res.status_code == 200, res.text
    assert res.json() == {"name": "Leeds, England, United Kingdom", "latitude": 53.8012,
                          "longitude": -1.5499, "timezone": "Europe/London",
                          "country_code": None}
    # Only a ~1 km position is sent out, with no user details.
    sent = meteo.reverse_requests[0]
    assert sent.url.params["lat"] == "53.8" and sent.url.params["lon"] == "-1.55"
    assert "alex" not in str(sent.url) and "alex" not in str(sent.headers)
    # The same spot again is answered from the cache.
    await client.get("/api/v1/weather/locate", headers=h,
                     params={"latitude": 53.801, "longitude": -1.549})
    assert len(meteo.reverse_requests) == 1
    # It saves like any searched place.
    place = await client.post("/api/v1/weather/places", headers=h,
                              json={"label": "Home", **res.json()})
    assert place.status_code == 201 and place.json()["is_primary"]


async def test_locate_still_works_when_the_town_is_unknown(client: AsyncClient,
                                                           meteo: FakeMeteo) -> None:
    h = await _login(client)
    meteo.reverse_fails = True
    res = await client.get("/api/v1/weather/locate", headers=h,
                           params={"latitude": 10.5, "longitude": 20.5, "timezone": "Not/AZone"})
    assert res.status_code == 200
    # Falls back to a plain name and the forecast's time zone.
    assert res.json()["name"] == "Current location" and res.json()["timezone"] == "GMT"
    assert (await client.get("/api/v1/weather/locate",
                             params={"latitude": 1, "longitude": 2})).status_code == 401
    bad = await client.get("/api/v1/weather/locate", headers=h,
                           params={"latitude": 95, "longitude": 2})
    assert bad.status_code == 422
