"""Health & Wellness Agent: consent, logging, medicines, reminders, appointments, privacy."""

from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import select, update

from app.health import service as health
from app.models import Medication, MedicationDose, Notification, User

EMAIL = "health@example.com"


async def _login(client: AsyncClient, email: str = EMAIL) -> dict:
    res = await client.post("/api/v1/auth/dev-login", json={"email": email})
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


async def _enabled(client: AsyncClient, email: str = EMAIL, details: bool = False) -> dict:
    h = await _login(client, email)
    res = await client.put("/api/v1/health/profile", headers=h, json={"enabled": True})
    assert res.status_code == 200 and res.json()["consented_at"]
    assert res.json()["alert_details"] is False  # private unless the person turns it on
    if details:
        res = await client.put("/api/v1/health/profile", headers=h, json={"alert_details": True})
        assert res.json()["alert_details"] is True
    return h


async def test_needs_consent_first(client: AsyncClient) -> None:
    h = await _login(client)
    profile = (await client.get("/api/v1/health/profile", headers=h)).json()
    assert profile["enabled"] is False and profile["ai_tips"] is False
    res = await client.post("/api/v1/health/logs", headers=h, json={"kind": "water", "amount": 250})
    assert res.status_code == 409


async def test_logging_and_today(client: AsyncClient) -> None:
    h = await _enabled(client)
    now = datetime.now(UTC)
    for body in (
        {"kind": "water", "amount": 500},
        {"kind": "water", "amount": 250},
        {"kind": "exercise", "amount": 20, "note": "Walk"},
        {"kind": "meal", "meal_slot": "breakfast", "note": "Oats", "amount": 420},
        {"kind": "sleep", "sleep_start": (now - timedelta(minutes=400)).isoformat(),
         "logged_at": now.isoformat(), "quality": 2},  # woke "now": always today
    ):
        res = await client.post("/api/v1/health/logs", headers=h, json=body)
        assert res.status_code == 201, res.text

    bad = await client.post("/api/v1/health/logs", headers=h, json={
        "kind": "sleep", "sleep_start": (now - timedelta(hours=30)).isoformat(),
        "logged_at": now.isoformat()})
    assert bad.status_code == 422

    today = (await client.get("/api/v1/health/today", headers=h)).json()
    assert today["water_ml"] == 750 and today["exercise_min"] == 20
    assert today["sleep_min"] == 400
    assert [m["note"] for m in today["meals"]] == ["Oats"]
    assert today["disclaimer"].endswith("not medical advice.")
    week = (await client.get("/api/v1/health/week", headers=h)).json()
    assert len(week) == 7 and week[-1]["water_ml"] == 750


async def test_medicine_is_encrypted_and_private(client: AsyncClient, db_session_factory) -> None:
    h = await _enabled(client)
    res = await client.post("/api/v1/health/medications", headers=h, json={
        "name": "Amoxicillin", "dose": "500 mg", "times": ["08:00", "20:00"]})
    assert res.status_code == 201, res.text
    med = res.json()
    assert med["name"] == "Amoxicillin" and len(med["last_7_days"]) == 7

    async with db_session_factory() as db:
        row = await db.get(Medication, med["id"])
        assert "Amoxicillin" not in row.name_enc

    other = await _enabled(client, "someone-else@example.com")
    res = await client.patch(f"/api/v1/health/medications/{med['id']}", headers=other,
                             json={"active": False})
    assert res.status_code == 404

    export = await client.get("/api/v1/me/export", headers=h)
    assert export.status_code == 200
    assert [m["name"] for m in export.json()["medications"]] == ["Amoxicillin"]


async def _schedule(client: AsyncClient, db_session_factory, details: bool = True,
                    **extra) -> tuple[dict, str]:
    """A 09:00 daily medicine that has existed since January, for clock-controlled tests."""
    h = await _enabled(client, details=details)
    body = {"name": "Vitamin D", "dose": "1 tablet", "times": ["09:00"],
            "start_date": "2026-01-01", **extra}
    med = (await client.post("/api/v1/health/medications", headers=h, json=body)).json()
    async with db_session_factory() as db:
        await db.execute(update(Medication).where(Medication.id == med["id"])
                         .values(created_at=datetime(2025, 12, 1, tzinfo=UTC)))
        await db.commit()
    return h, med["id"]


async def _health_notes(db_session_factory) -> list[str]:
    async with db_session_factory() as db:
        rows = (await db.scalars(select(Notification).where(Notification.source_agent == "health")
                                 .order_by(Notification.created_at))).all()
        return [n.title for n in rows]


async def test_dose_reminder_follow_up_and_missed(client: AsyncClient, db_session_factory) -> None:
    await _schedule(client, db_session_factory)
    day = datetime(2026, 3, 2, tzinfo=UTC)
    async with db_session_factory() as db:
        await health.health_due(db, day + timedelta(hours=8))  # plans the doses, nothing due
        assert await _health_notes(db_session_factory) == []
        await health.health_due(db, day + timedelta(hours=9, minutes=1))
        await health.health_due(db, day + timedelta(hours=9, minutes=2))  # no second ping
        await health.health_due(db, day + timedelta(hours=10, minutes=5))
    assert await _health_notes(db_session_factory) == ["Time for Vitamin D",
                                                      "Did you take Vitamin D?"]
    async with db_session_factory() as db:
        await health.health_due(db, day + timedelta(hours=21, minutes=30))
        dose = await db.scalar(select(MedicationDose).where(
            MedicationDose.scheduled_at == day + timedelta(hours=9)))
        assert dose.status == "missed"


async def test_taking_counts_pills_and_warns_to_refill(client: AsyncClient,
                                                       db_session_factory) -> None:
    h, med_id = await _schedule(client, db_session_factory, pills_left=3, refill_at=2)
    async with db_session_factory() as db:
        await health.ensure_doses(db, await db.get(Medication, med_id), UTC,
                                  datetime.now(UTC))
        await db.commit()
        dose = await db.scalar(select(MedicationDose).where(
            MedicationDose.medication_id == med_id).order_by(MedicationDose.scheduled_at))
    res = await client.post(f"/api/v1/health/doses/{dose.id}", headers=h,
                            json={"status": "taken"})
    assert res.status_code == 200 and res.json()["status"] == "taken"
    meds = (await client.get("/api/v1/health/medications", headers=h)).json()
    assert meds[0]["pills_left"] == 2 and meds[0]["needs_refill"] is True
    assert await _health_notes(db_session_factory) == ["Time to refill Vitamin D"]
    # Undoing gives the pill back.
    await client.post(f"/api/v1/health/doses/{dose.id}", headers=h, json={"status": "pending"})
    meds = (await client.get("/api/v1/health/medications", headers=h)).json()
    assert meds[0]["pills_left"] == 3


async def test_appointment_reminders(client: AsyncClient, db_session_factory) -> None:
    h = await _enabled(client, details=True)
    starts = datetime(2026, 3, 5, 10, 30, tzinfo=UTC)
    res = await client.post("/api/v1/health/appointments", headers=h, json={
        "title": "Dentist", "starts_at": starts.isoformat(), "place": "Main St"})
    assert res.status_code == 201 and res.json()["title"] == "Dentist"
    async with db_session_factory() as db:
        await health.health_due(db, datetime(2026, 3, 4, 12, 0, tzinfo=UTC))  # too early
        await health.health_due(db, datetime(2026, 3, 4, 18, 1, tzinfo=UTC))
        await health.health_due(db, datetime(2026, 3, 4, 20, 0, tzinfo=UTC))
        await health.health_due(db, datetime(2026, 3, 5, 9, 45, tzinfo=UTC))
    assert await _health_notes(db_session_factory) == ["Tomorrow: Dentist", "In 1 hour: Dentist"]


async def _health_alerts(db_session_factory) -> list[tuple[str, str]]:
    async with db_session_factory() as db:
        rows = (await db.scalars(select(Notification).where(Notification.source_agent == "health")
                                 .order_by(Notification.created_at))).all()
        return [(n.title, n.body) for n in rows]


async def test_alerts_keep_medicines_and_appointments_private_by_default(
        client: AsyncClient, db_session_factory) -> None:
    """Alerts can show on a lock screen: no medicine or appointment names unless asked for."""
    h, med_id = await _schedule(client, db_session_factory, details=False,
                                pills_left=3, refill_at=2)
    await client.post("/api/v1/health/appointments", headers=h, json={
        "title": "Cardiology", "starts_at": datetime(2026, 3, 2, 15, 30, tzinfo=UTC).isoformat(),
        "place": "City Clinic", "notes": "Bring scans"})
    day = datetime(2026, 3, 2, tzinfo=UTC)
    async with db_session_factory() as db:
        await health.health_due(db, day + timedelta(hours=8))
        await health.health_due(db, day + timedelta(hours=9, minutes=1))
        await health.health_due(db, day + timedelta(hours=10, minutes=5))
        await health.health_due(db, day + timedelta(hours=14, minutes=45))
        dose = await db.scalar(select(MedicationDose).where(
            MedicationDose.medication_id == med_id).order_by(MedicationDose.scheduled_at))
    await client.post(f"/api/v1/health/doses/{dose.id}", headers=h, json={"status": "taken"})
    alerts = await _health_alerts(db_session_factory)
    assert [t for t, _ in alerts] == [
        "Today: health appointment", "Time for your medicine", "Did you take your medicine?",
        "Health appointment in 1 hour", "Time to refill a medicine"]
    text = " ".join(f"{t} {b}" for t, b in alerts)
    for secret in ("Vitamin D", "1 tablet", "Cardiology", "City Clinic", "Bring scans"):
        assert secret not in text
    assert "15:30" in text and "09:00" in text  # times are still useful and not revealing


async def test_supervisor_routes_health_and_respects_off(client: AsyncClient) -> None:
    h = await _login(client)
    res = await client.post("/api/v1/agents/ask", headers=h,
                            json={"text": "how much water did I drink"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert "health" in data["routed_to"]
    result = next(r for r in data["results"] if r["agent"] == "health")
    assert "off" in result["summary"]


async def test_brief_has_health_section(client: AsyncClient, db_session_factory) -> None:
    from app.assistant import brief

    await _schedule(client, db_session_factory)
    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == EMAIL))
        now = datetime(2026, 3, 2, 7, 0, tzinfo=UTC)
        await health.health_due(db, now)
        result = await brief.build(db, user.id, now)
    section = next(s for s in result.sections if s.key == "health")
    assert section.lines[0].startswith("1 dose today: Vitamin D 09:00")


async def test_the_models_copy_of_the_brief_has_no_medicine_names(client: AsyncClient,
                                                                  db_session_factory) -> None:
    from app.assistant import brief

    await _schedule(client, db_session_factory)
    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == EMAIL))
        now = datetime(2026, 3, 2, 7, 0, tzinfo=UTC)
        await health.health_due(db, now)
        for_model = await brief.build(db, user.id, now, for_model=True)
    section = next(s for s in for_model.sections if s.key == "health")
    assert section.lines[0] == "1 dose today: 09:00"
    assert "Vitamin" not in " ".join(section.lines)


async def test_changing_time_zone_moves_doses_instead_of_doubling_them(
        client: AsyncClient, db_session_factory) -> None:
    from app.models.base import utcnow
    h, med_id = await _schedule(client, db_session_factory)
    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == EMAIL))
        from zoneinfo import ZoneInfo
        await health.ensure_doses(db, await db.get(Medication, med_id), ZoneInfo("UTC"), utcnow())
        await db.commit()
    res = await client.patch("/api/v1/me", headers=h, json={"timezone": "America/New_York"})
    assert res.status_code == 200
    async with db_session_factory() as db:
        times = (await db.scalars(select(MedicationDose.scheduled_at).where(
            MedicationDose.owner_user_id == user.id, MedicationDose.status == "pending",
            MedicationDose.scheduled_at > utcnow()))).all()
    ny = ZoneInfo("America/New_York")
    assert times and {t.astimezone(ny).strftime("%H:%M") for t in times} == {"09:00"}


async def test_a_database_error_in_one_schedule_doesnt_stop_the_others(
        client: AsyncClient, db_session_factory, monkeypatch) -> None:
    from sqlalchemy import delete, text  # noqa: PLC0415
    h, _first = await _schedule(client, db_session_factory)
    await client.post("/api/v1/health/medications", headers=h, json={
        "name": "Iron", "dose": "1 tablet", "times": ["09:00"], "start_date": "2026-01-01"})
    async with db_session_factory() as db:
        await db.execute(delete(MedicationDose))
        # Both existed long before the planned day, so either can be the one that's planned.
        await db.execute(update(Medication).values(created_at=datetime(2025, 12, 1, tzinfo=UTC)))
        await db.commit()
    real, calls = health.ensure_doses, []

    async def flaky(db, med, tz, now):  # noqa: ANN001, ANN202
        calls.append(med.id)
        if len(calls) == 1:
            await db.execute(text("SELECT 1/0"))  # breaks the transaction it runs in
        return await real(db, med, tz, now)

    monkeypatch.setattr(health, "ensure_doses", flaky)
    async with db_session_factory() as db:
        await health.health_due(db, datetime(2026, 3, 2, 8, tzinfo=UTC))
    async with db_session_factory() as db:
        planned = set((await db.scalars(select(MedicationDose.medication_id))).all())
    assert len(calls) == 2 and planned == {calls[1]}
