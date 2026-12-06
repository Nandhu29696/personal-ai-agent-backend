"""Health H3/H4: plain-words logging, AI tips (opt-in), workout plans, weekly report,
health rules and phone sync."""

from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select

from app.assistant import rules
from app.health import smart
from app.models import HealthLog, HealthProfile, Notification, Task, User

EMAIL = "smart-health@example.com"


async def _enabled(client: AsyncClient, email: str = EMAIL) -> dict:
    res = await client.post("/api/v1/auth/dev-login", json={"email": email})
    h = {"Authorization": f"Bearer {res.json()['access_token']}"}
    assert (await client.put("/api/v1/health/profile", headers=h,
                             json={"enabled": True})).status_code == 200
    return h


async def _titles(db_session_factory) -> list[str]:
    async with db_session_factory() as db:
        rows = (await db.scalars(select(Notification).where(Notification.source_agent == "health")
                                 .order_by(Notification.created_at))).all()
        return [n.title for n in rows]


async def test_plain_words_drafts_without_ai(client: AsyncClient, monkeypatch) -> None:
    h = await _enabled(client)

    async def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the model must not be called without opt-in")

    monkeypatch.setattr(smart.llm, "is_configured", lambda _p="general": True)
    monkeypatch.setattr(smart.llm, "complete_json", boom)
    res = await client.post("/api/v1/health/parse", headers=h, json={
        "text": "drank 2 glasses of water and ran 5 km in 30 minutes, slept 11 to 6:30"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["used_ai"] is False
    assert [e["kind"] for e in data["entries"]] == ["water", "exercise", "sleep"]
    assert data["entries"][0]["amount"] == 500
    # Nothing is saved until the app posts the entries.
    assert (await client.get("/api/v1/health/logs", headers=h)).json() == []
    for e in data["entries"]:
        body = {k: v for k, v in e.items() if k != "label"}
        assert (await client.post("/api/v1/health/logs", headers=h, json=body)).status_code == 201
    nothing = await client.post("/api/v1/health/parse", headers=h, json={"text": "hello there"})
    assert nothing.status_code == 422


async def test_ai_tips_only_numbers_and_filtered(client: AsyncClient, monkeypatch) -> None:
    h = await _enabled(client)
    calls: list[str] = []

    async def fake(_profile: str, _system: str, user: str, schema: type) -> Any:
        calls.append(user)
        return schema(tips=[{"title": "Keep the water going", "why": "You're at 0 ml."},
                            {"title": "Take 500 mg of magnesium", "why": "Helps sleep."}])

    monkeypatch.setattr(smart.llm, "is_configured", lambda _p="general": True)
    monkeypatch.setattr(smart.llm, "complete_json", fake)
    await client.post("/api/v1/health/medications", headers=h,
                      json={"name": "Secretmed", "times": ["08:00"]})
    off = (await client.get("/api/v1/health/today", headers=h)).json()
    assert calls == [] and all(t["source"] == "rule" for t in off["tips"])

    await client.put("/api/v1/health/profile", headers=h, json={"ai_tips": True})
    tips = (await client.get("/api/v1/health/today", headers=h)).json()["tips"]
    assert [t["title"] for t in tips] == ["Keep the water going"]  # dose advice dropped
    assert tips[0]["source"] == "ai"
    assert "Secretmed" not in calls[0] and '"water_ml"' in calls[0]
    await client.get("/api/v1/health/today", headers=h)
    assert len(calls) == 1  # cached


async def test_workout_plan_needs_approval(client: AsyncClient, db_session_factory) -> None:
    h = await _enabled(client)
    res = await client.post("/api/v1/health/workout-plan", headers=h, json={
        "goal": "strength", "days": [0, 2, 4], "time": "07:30", "minutes": 30, "weeks": 2})
    assert res.status_code == 201, res.text
    plan = res.json()
    assert len(plan["sessions"]) == 6 and plan["sessions"][0]["title"] == "Upper body strength"
    assert plan["sessions"][-1]["minutes"] == 35  # a little longer in week 2
    async with db_session_factory() as db:
        assert (await db.scalars(select(Task))).all() == []
    approval = next(a for a in (await client.get("/api/v1/approvals", headers=h)).json()
                    if a["id"] == plan["approval_id"])
    assert approval["agent"] == "health" and approval["action_type"] == "health.workout_plan"
    done = await client.post(f"/api/v1/approvals/{approval['id']}/approve", headers=h,
                             json={"payload_hash": approval["payload_hash"]})
    assert done.json()["execution_status"] == "succeeded", done.text
    async with db_session_factory() as db:
        tasks = (await db.scalars(select(Task))).all()
    assert len(tasks) == 6 and all(t.source_agent == "health" for t in tasks)
    assert all(t.title.startswith("Workout: ") for t in tasks)


async def test_weekly_report_and_sunday_notification(client: AsyncClient,
                                                     db_session_factory) -> None:
    h = await _enabled(client)
    for body in ({"kind": "water", "amount": 2500}, {"kind": "exercise", "amount": 40}):
        await client.post("/api/v1/health/logs", headers=h, json=body)
    report = (await client.get("/api/v1/health/report", headers=h)).json()
    assert len(report["days"]) == 7 and report["goal_days"]["water"] == 1
    assert report["highlights"][0].startswith("Water goal met on 1 of 7 days")
    assert report["disclaimer"].endswith("not medical advice.")

    sunday = datetime(2026, 3, 8, tzinfo=UTC)  # a Sunday
    async with db_session_factory() as db:
        await smart.weekly_reports(db, sunday + timedelta(hours=17))  # too early
        await db.commit()
    async with db_session_factory() as db:
        assert await smart.weekly_reports(db, sunday + timedelta(hours=18, minutes=5)) == 1
        await db.commit()
    async with db_session_factory() as db:  # once a week, even after the throttle
        assert await smart.weekly_reports(db, sunday + timedelta(hours=19)) == 0
        await db.commit()
    assert await _titles(db_session_factory) == ["Your health week"]


async def test_health_rule(client: AsyncClient, db_session_factory) -> None:
    h = await _enabled(client)
    draft = (await client.post("/api/v1/assistant/rules/parse", headers=h, json={
        "text": "At 20:00 tell me if my water is under 1.5 L"})).json()
    assert draft["kind"] == "health" and draft["params"]["below"] == 1500
    created = await client.post("/api/v1/assistant/rules", headers=h,
                                json={"kind": "health", "params": draft["params"]})
    assert created.status_code == 201, created.text
    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == EMAIL))
        db.add(HealthLog(owner_user_id=user.id, kind="water", amount=600, data={},
                         logged_at=datetime(2026, 3, 2, 12, tzinfo=UTC)))
        await db.commit()
    async with db_session_factory() as db:
        await rules.rules_due(db, datetime(2026, 3, 2, 19, 0, tzinfo=UTC))  # not yet
        await rules.rules_due(db, datetime(2026, 3, 2, 20, 1, tzinfo=UTC))
        await rules.rules_due(db, datetime(2026, 3, 2, 20, 30, tzinfo=UTC))  # once a day
    assert await _titles(db_session_factory) == ["Water so far today: 600 ml"]


async def test_phone_sync_is_idempotent(client: AsyncClient, db_session_factory) -> None:
    h = await _enabled(client)
    now = datetime.now(UTC)
    day = now.date().isoformat()
    items = [
        {"kind": "steps", "external_id": f"steps:{day}", "end": now.isoformat(),
         "amount": 4200},
        {"kind": "exercise", "external_id": "hc-ex-1", "title": "Running",
         "start": (now - timedelta(minutes=25)).isoformat(), "end": now.isoformat(),
         "amount": 25},
        {"kind": "water", "external_id": "hc-w-1", "end": now.isoformat(), "amount": 300},
        {"kind": "weight", "external_id": "hc-bad", "end": now.isoformat(), "amount": 3},
    ]
    res = await client.post("/api/v1/health/sync", headers=h,
                            json={"source": "health_connect", "items": items})
    assert res.status_code == 200, res.text
    assert res.json()["saved"] == 3
    items[0]["amount"] = 6100  # later in the day: the total replaces the old one
    await client.post("/api/v1/health/sync", headers=h,
                      json={"source": "health_connect", "items": items})
    today = (await client.get("/api/v1/health/today", headers=h)).json()
    assert today["steps"] == 6100 and today["exercise_min"] == 25 and today["water_ml"] == 300
    assert today["goals"]["sync_source"] == "health_connect"

    other = await _enabled(client, "someone-else@example.com")
    await client.post("/api/v1/health/sync", headers=other,
                      json={"source": "health_connect", "items": items[:1]})
    async with db_session_factory() as db:
        assert len((await db.scalars(select(HealthLog))).all()) == 4

    profile = (await client.delete("/api/v1/health/sync?remove_data=true", headers=h)).json()
    assert profile["sync_source"] is None
    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == EMAIL))
        assert (await db.scalars(select(HealthLog).where(
            HealthLog.owner_user_id == user.id))).all() == []
        assert (await db.get(HealthProfile, user.id)).last_synced_at is None


async def test_watch_heart_rate_oxygen_and_devices(client: AsyncClient) -> None:
    h = await _enabled(client)
    now = datetime.now(UTC)
    items = [
        {"kind": "heart_rate", "external_id": "hr:today", "end": now.isoformat(), "amount": 72,
         "min": 51, "max": 140, "resting": 58, "origin": "Galaxy Watch"},
        {"kind": "oxygen", "external_id": "spo2:today", "end": now.isoformat(), "amount": 97,
         "origin": "Galaxy Watch"},
        {"kind": "steps", "external_id": "steps:today", "end": now.isoformat(), "amount": 4000,
         "origin": "Samsung Health"},
        {"kind": "heart_rate", "external_id": "hr:bad", "end": now.isoformat(), "amount": 400},
        {"kind": "oxygen", "external_id": "spo2:bad", "end": now.isoformat(), "amount": 20},
    ]
    res = await client.post("/api/v1/health/sync", headers=h,
                            json={"source": "health_connect", "items": items})
    assert res.status_code == 200, res.text
    assert res.json()["saved"] == 3  # out-of-range readings are dropped

    today = (await client.get("/api/v1/health/today", headers=h)).json()
    hr = today["vitals"]["heart_rate"]
    assert (hr["avg"], hr["min"], hr["max"], hr["resting"]) == (72, 51, 140, 58)
    assert today["vitals"]["oxygen"] == 97 and len(today["vitals"]["heart_week"]) == 1
    devices = {d["name"]: d["kinds"] for d in today["goals"]["devices"]}
    assert devices == {"Galaxy Watch": ["heart_rate", "oxygen"], "Samsung Health": ["steps"]}

    profile = (await client.delete("/api/v1/health/sync", headers=h)).json()
    assert profile["devices"] == []


async def test_the_same_record_twice_in_one_sync_is_fine(client: AsyncClient,
                                                        db_session_factory) -> None:
    h = await _enabled(client)
    now = datetime.now(UTC)
    item = {"kind": "steps", "external_id": "steps:today", "end": now.isoformat(), "amount": 4200}
    res = await client.post("/api/v1/health/sync", headers=h, json={
        "source": "health_connect", "items": [item, {**item, "amount": 5100}]})
    assert res.status_code == 200, res.text
    today = (await client.get("/api/v1/health/today", headers=h)).json()
    assert today["steps"] == 5100  # the later reading wins
