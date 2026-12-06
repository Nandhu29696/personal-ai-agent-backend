"""Climate extremes (heat, cold, UV, air) and the daily climate-news heads-up."""

from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import select

from app.integrations.open_meteo import AirQuality, Day
from app.models import Notification
from app.news import service as news
from app.weather import climate, rules
from app.weather.service import check_due_places
from tests.test_weather import FakeMeteo, _add_leeds, _login, meteo  # noqa: F401


def _day(date: str, hi: float = 20, lo: float = 10, feels_hi: float | None = None,
         feels_lo: float | None = None, uv: float | None = None) -> Day:
    return Day(date, lo, hi, 0, 1, feels_max=feels_hi, feels_min=feels_lo, uv_max=uv)


DATES = ["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04", "2026-06-05"]


def test_heatwave_needs_three_hot_days() -> None:
    days = [_day(DATES[0], 33), _day(DATES[1], 36), _day(DATES[2], 37, feels_hi=41),
            _day(DATES[3], 38), _day(DATES[4], 30)]
    (w,) = rules.climate_warnings(days)
    assert w.kind == "heatwave" and w.start == DATES[1] and w.end == DATES[3]
    assert "41°C" in w.title and not w.urgent

    two_days = [_day(DATES[0], 36), _day(DATES[1], 36), _day(DATES[2], 30)]
    assert rules.climate_warnings(two_days) == []


def test_extreme_heat_on_one_day_and_danger_is_urgent() -> None:
    (w,) = rules.climate_warnings([_day(DATES[0], 34, feels_hi=46), _day(DATES[1], 30)])
    assert w.kind == "extreme_heat" and w.urgent and "today" in w.title


def test_cold_uv_and_air() -> None:
    days = [_day(DATES[0], -8, -14, feels_lo=-21, uv=9), _day(DATES[1])]
    air = AirQuality(us_aqi=120, pm2_5=40.0, peak_aqi=215, peak_time="2026-06-01T20:00")
    kinds = {w.kind: w for w in rules.climate_warnings(days, air)}
    assert set(kinds) == {"cold_wave", "uv", "air_quality"}
    assert kinds["air_quality"].urgent and "AQI 215" in kinds["air_quality"].title
    assert rules.aqi_label(42) == "Good" and rules.aqi_label(160) == "Unhealthy"


def test_mild_weather_has_no_climate_warnings() -> None:
    air = AirQuality(us_aqi=40, pm2_5=8.0, peak_aqi=55, peak_time=None)
    assert rules.climate_warnings([_day(d) for d in DATES], air) == []


async def test_forecast_shows_air_sky_and_climate(client: AsyncClient, meteo: FakeMeteo) -> None:  # noqa: F811
    meteo.daily_extra = {"apparent_temperature_max": [44.0, 30.0], "uv_index_max": [9.1, 6.0],
                         "sunrise": ["2026-11-29T07:40", "2026-11-30T07:41"],
                         "sunset": ["2026-11-29T15:50", "2026-11-30T15:49"]}
    meteo.aqi = 170
    h = await _login(client)
    await _add_leeds(client, h)
    fc = (await client.get("/api/v1/weather/forecast", headers=h)).json()
    assert fc["current"]["sunset"] == "2026-11-29T15:50" and "is_day" in fc["current"]
    assert fc["air"]["us_aqi"] == 170 and fc["air"]["label"] == "Unhealthy"
    assert {w["kind"] for w in fc["climate"]} == {"extreme_heat", "uv", "air_quality"}


async def test_climate_alerts_sent_once_uv_stays_on_page(
        client: AsyncClient, meteo: FakeMeteo, db_session_factory) -> None:  # noqa: F811
    meteo.heavy_rain = False
    meteo.aqi = 160
    meteo.daily_extra = {"apparent_temperature_max": [42.0, 30.0], "uv_index_max": [10.0, 5.0]}
    h = await _login(client)
    await client.put("/api/v1/notifications/preferences", headers=h,
                     json={"quiet_hours_enabled": False})
    await _add_leeds(client, h)
    now = datetime.now(UTC)
    async with db_session_factory() as db:
        assert await check_due_places(db, now) == 2  # extreme heat + air, not UV
        titles = set((await db.scalars(select(Notification.title))).all())
    assert titles == {"Extreme heat today in Home", "Unhealthy air (AQI 164) in Home"}
    async with db_session_factory() as db:
        assert await check_due_places(db, now + timedelta(hours=2)) == 0


async def _story(db_session_factory, title: str, topic: str = "climate",
                 hours_ago: int = 2, base: datetime | None = None) -> None:
    del db_session_factory  # news lives in the in-memory cache, not the database
    url = f"https://x.test/{title[:8]}"
    news.seed([news.Story(id=news.story_id(url), title=title, topic=topic, summary="Details.",
                          sources=[{"name": "The Guardian", "url": url}],
                          published_at=(base or datetime.now(UTC)) - timedelta(hours=hours_ago))])


async def test_climate_watch_prefers_local_story_once_a_day(
        client: AsyncClient, meteo: FakeMeteo, db_session_factory) -> None:  # noqa: F811
    h = await _login(client)
    await client.put("/api/v1/notifications/preferences", headers=h,
                     json={"quiet_hours_enabled": False})
    await _add_leeds(client, h)
    noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    await _story(db_session_factory, "Wildfires spread across southern Europe", base=noon)
    await _story(db_session_factory, "Flood warnings issued for Leeds as rivers rise", "top",
                 base=noon)
    await _story(db_session_factory, "New phone launched", "technology", base=noon)
    await _story(db_session_factory, "Record heat in 2019 recalled", hours_ago=60, base=noon)

    async with db_session_factory() as db:
        assert await climate.watch_due(db, noon) == 1
        n = await db.scalar(select(Notification))
    assert n.title == "Near you: Flood warnings issued for Leeds as rivers rise"
    assert n.link == "https://x.test/Flood wa"  # tapping opens the article itself
    async with db_session_factory() as db:  # once a day
        assert await climate.watch_due(db, noon + timedelta(hours=3)) == 0
    async with db_session_factory() as db:  # next morning: a different story (still within a day)
        assert await climate.watch_due(db, noon + timedelta(hours=20)) == 1
        titles = (await db.scalars(select(Notification.title))).all()
    assert "Climate watch: Wildfires spread across southern Europe" in titles


async def test_climate_watch_reaches_everyone_past_those_not_due_yet(
        client: AsyncClient, meteo: FakeMeteo, db_session_factory, monkeypatch) -> None:  # noqa: F811
    noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    for email, tz in (("early@example.com", "Pacific/Honolulu"), ("a@example.com", "UTC"),
                      ("b@example.com", "Europe/London"), ("c@example.com", "UTC")):
        h = await _login(client, email)
        await client.patch("/api/v1/me", headers=h, json={"timezone": tz})
        await client.put("/api/v1/notifications/preferences", headers=h,
                         json={"quiet_hours_enabled": False})
        await _add_leeds(client, h)
    await _story(db_session_factory, "Wildfires spread across southern Europe", base=noon)
    monkeypatch.setattr(climate, "WATCH_PAGE", 1)  # every watch on a page of its own
    async with db_session_factory() as db:
        # 2am in Honolulu: that one waits; the three others all get theirs.
        assert await climate.watch_due(db, noon) == 3


async def test_climate_watch_can_be_turned_off(
        client: AsyncClient, meteo: FakeMeteo, db_session_factory) -> None:  # noqa: F811
    h = await _login(client)
    await _add_leeds(client, h)
    assert (await client.get("/api/v1/weather/climate-watch", headers=h)).json()["enabled"]
    res = await client.put("/api/v1/weather/climate-watch", headers=h, json={"enabled": False})
    assert res.status_code == 200 and res.json()["enabled"] is False
    noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    await _story(db_session_factory, "Heatwave grips the UK", base=noon)
    async with db_session_factory() as db:
        assert await climate.watch_due(db, noon) == 0


async def test_notification_links_are_app_paths_or_https_only(
        client: AsyncClient, db_session_factory) -> None:
    from app.notifications.channels import open_url  # noqa: PLC0415
    from app.notifications.service import notify  # noqa: PLC0415
    await _login(client)
    async with db_session_factory() as db:
        from app.models import User  # noqa: PLC0415
        user = await db.scalar(select(User))
        now = datetime.now(UTC)
        bad = await notify(db, user.id, "weather", "t", "b", now, link="javascript:alert(1)")
        plain = await notify(db, user.id, "weather", "t", "b", now, link="http://example.com")
        good = await notify(db, user.id, "weather", "t", "b", now, link="https://example.com/a")
        app_path = await notify(db, user.id, "news", "t", "b", now, link="/news")
    assert bad.link is None and open_url(bad) == "/weather"
    assert plain.link is None
    assert open_url(good) == "https://example.com/a" and open_url(app_path) == "/news"
