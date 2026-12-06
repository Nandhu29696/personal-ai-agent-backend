"""Health records: vitals readings, the medical profile, medicine and appointment details.
All of it is encrypted (where it's text), kept to its owner, and exported."""

from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import select

from app.models import Appointment, HealthLog, MedicalProfile, Medication

EMAIL = "records@example.com"


async def _enabled(client: AsyncClient, email: str = EMAIL) -> dict:
    res = await client.post("/api/v1/auth/dev-login", json={"email": email})
    h = {"Authorization": f"Bearer {res.json()['access_token']}"}
    assert (await client.put("/api/v1/health/profile", headers=h,
                             json={"enabled": True})).status_code == 200
    return h


async def test_vitals_are_stored_in_one_unit_and_shown_as_typed(
        client: AsyncClient, db_session_factory) -> None:
    h = await _enabled(client)
    readings = [
        {"kind": "blood_pressure", "systolic": 128, "diastolic": 84},
        {"kind": "pulse", "amount": 64},
        {"kind": "blood_sugar", "amount": 5.4, "unit": "mmol/L", "context": "fasting"},
        {"kind": "blood_sugar", "amount": 140},
        {"kind": "temperature", "amount": 98.6, "unit": "F"},
        {"kind": "temperature", "amount": 37.2},
    ]
    for body in readings:
        res = await client.post("/api/v1/health/logs", headers=h, json=body)
        assert res.status_code == 201, (body, res.text)

    vitals = (await client.get("/api/v1/health/logs?days=30&kind=blood_pressure&kind=pulse"
                               "&kind=blood_sugar&kind=temperature", headers=h)).json()
    by = {}
    for v in vitals:
        by.setdefault(v["kind"], []).append(v)
    [bp] = by["blood_pressure"]
    assert bp["amount"] == 128 and bp["data"] == {"systolic": 128, "diastolic": 84}
    assert by["pulse"][0]["amount"] == 64
    sugar = {v["data"]["unit"]: v for v in by["blood_sugar"]}
    assert sugar["mmol/L"]["amount"] == 97.3  # stored in mg/dL
    assert sugar["mmol/L"]["data"] == {"unit": "mmol/L", "value": 5.4, "context": "fasting"}
    assert sugar["mg/dL"]["data"]["context"] == "random"
    temps = {v["data"]["unit"]: v for v in by["temperature"]}
    assert temps["F"]["amount"] == 37.0 and temps["F"]["data"]["value"] == 98.6
    assert temps["C"]["amount"] == 37.2

    # Only vitals came back, nothing else that was logged.
    await client.post("/api/v1/health/logs", headers=h, json={"kind": "water", "amount": 250})
    again = (await client.get("/api/v1/health/logs?days=30&kind=pulse", headers=h)).json()
    assert [v["kind"] for v in again] == ["pulse"]


async def test_impossible_vitals_are_refused(client: AsyncClient) -> None:
    h = await _enabled(client)
    for body in (
        {"kind": "blood_pressure", "systolic": 120},
        {"kind": "blood_pressure", "systolic": 80, "diastolic": 120},
        {"kind": "pulse", "amount": 400},
        {"kind": "blood_sugar", "amount": 140, "unit": "mmol/L"},
        {"kind": "blood_sugar", "amount": 5, "unit": "C"},
        {"kind": "temperature", "amount": 98.6},  # °C unless it says F
    ):
        res = await client.post("/api/v1/health/logs", headers=h, json=body)
        assert res.status_code == 422, body


async def test_medical_profile_is_one_encrypted_record(client: AsyncClient,
                                                       db_session_factory) -> None:
    h = await _enabled(client)
    empty = (await client.get("/api/v1/health/medical", headers=h)).json()
    assert empty["allergies"] == [] and empty["blood_group"] is None and empty["updated_at"] is None

    body = {"height_cm": 172, "birth_date": "1988-04-02", "blood_group": "O+",
            "allergies": ["Penicillin", " peanuts ", "Penicillin", ""],
            "conditions": ["Asthma"],
            "emergency_contact": {"name": "Priya", "phone": "+44 7700 900123",
                                  "relation": "Sister"}}
    res = await client.put("/api/v1/health/medical", headers=h, json=body)
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["allergies"] == ["Penicillin", "peanuts"]  # trimmed, no repeats
    assert out["emergency_contact"]["name"] == "Priya" and out["updated_at"]
    assert (await client.get("/api/v1/health/medical", headers=h)).json()["blood_group"] == "O+"

    async with db_session_factory() as db:
        row = await db.scalar(select(MedicalProfile))
        assert "Penicillin" not in (row.data_enc or "") or row.data_enc.startswith("p:")

    for bad in ({"blood_group": "Z"}, {"height_cm": 900}, {"birth_date": "2999-01-01"},
                {"emergency_contact": {"name": "X", "phone": "call me"}},
                {"allergies": ["x" * 81]}):
        res = await client.put("/api/v1/health/medical", headers=h, json=bad)
        assert res.status_code == 422, bad

    # Someone else sees their own (empty) record, never this one.
    other = await _enabled(client, "other-records@example.com")
    assert (await client.get("/api/v1/health/medical", headers=other)).json()["allergies"] == []
    # It's part of the person's export, readable.
    export = (await client.get("/api/v1/me/export", headers=h)).json()
    assert "Penicillin" in export["medical_profiles"][0]["data"]


async def test_medicine_and_appointment_details(client: AsyncClient, db_session_factory) -> None:
    h = await _enabled(client)
    res = await client.post("/api/v1/health/medications", headers=h, json={
        "name": "Metformin", "dose": "500 mg", "times": ["08:00"], "purpose": "Blood sugar",
        "prescribed_by": "Dr Rao", "instructions": "With breakfast"})
    assert res.status_code == 201, res.text
    med = res.json()
    assert (med["purpose"], med["prescribed_by"], med["instructions"]) == (
        "Blood sugar", "Dr Rao", "With breakfast")
    res = await client.patch(f"/api/v1/health/medications/{med['id']}", headers=h,
                             json={"instructions": "With food", "prescribed_by": None})
    assert res.json()["instructions"] == "With food" and res.json()["prescribed_by"] is None
    assert res.json()["purpose"] == "Blood sugar"

    starts = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    res = await client.post("/api/v1/health/appointments", headers=h, json={
        "title": "Eye test", "starts_at": starts, "doctor": "Clear Vision Clinic",
        "specialty": "Optometry", "phone": "+44 20 7946 0000", "kind": "eye"})
    assert res.status_code == 201, res.text
    appt = res.json()
    assert (appt["doctor"], appt["specialty"], appt["kind"]) == (
        "Clear Vision Clinic", "Optometry", "eye")
    res = await client.patch(f"/api/v1/health/appointments/{appt['id']}", headers=h,
                             json={"kind": "checkup", "phone": None})
    assert res.json()["kind"] == "checkup" and res.json()["phone"] is None
    assert res.json()["doctor"] == "Clear Vision Clinic"
    bad = await client.post("/api/v1/health/appointments", headers=h, json={
        "title": "X", "starts_at": starts, "kind": "surgery"})
    assert bad.status_code == 422

    async with db_session_factory() as db:
        m = await db.scalar(select(Medication))
        a = await db.scalar(select(Appointment))
        assert m.prescriber_enc is None  # cleared above
        for enc in (m.purpose_enc, m.instructions_enc, a.doctor_enc, a.specialty_enc):
            assert enc and enc not in ("Blood sugar", "Dr Rao", "With food",
                                       "Clear Vision Clinic", "Optometry")
        assert (await db.scalar(select(HealthLog))) is None
