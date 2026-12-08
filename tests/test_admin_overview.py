"""The admin overview endpoint and the sample-data command."""

from httpx import AsyncClient
from sqlalchemy import func, select

from app import seed
from app.auth import roles
from app.models import AuditLog, Task, User

PASSWORD = "correct-horse-42"


async def _admin(client: AsyncClient, db_session_factory, email: str = "boss@example.org") -> dict:
    res = await client.post("/api/v1/auth/register", json={
        "email": email, "password": PASSWORD, "display_name": "Boss"})
    assert res.status_code == 201, res.text
    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == email))
        await roles.grant(db, user, roles.ADMIN, None)
        await db.commit()
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


async def test_overview_is_admin_only(client: AsyncClient) -> None:
    res = await client.post("/api/v1/auth/register", json={
        "email": "member@example.org", "password": PASSWORD, "display_name": "Member"})
    assert res.status_code == 201, res.text
    headers = {"Authorization": f"Bearer {res.json()['access_token']}"}
    assert (await client.get("/api/v1/admin/overview", headers=headers)).status_code == 403
    assert (await client.get("/api/v1/admin/overview")).status_code == 401


async def test_overview_shape(client: AsyncClient, db_session_factory) -> None:
    headers = await _admin(client, db_session_factory)
    body = (await client.get("/api/v1/admin/overview", headers=headers)).json()
    assert body["users"] == 1 and body["admins"] == 1
    assert len(body["signins"]) == 14
    assert body["signins"][-1]["users"] == 1  # registering signs you in
    assert {u["agent"] for u in body["agent_usage"]} == set(seed.AGENTS) | {"health"}
    names = [h["name"] for h in body["health"]]
    assert names[:2] == ["API", "Database"] and "Worker" in names
    assert next(h for h in body["health"] if h["name"] == "WhatsApp")["state"] == "off"


async def test_seed_load_and_reset(client: AsyncClient, db_session_factory, monkeypatch) -> None:
    headers = await _admin(client, db_session_factory)
    monkeypatch.setattr(seed, "SessionLocal", db_session_factory)

    assert await seed.load() == 0
    assert await seed.load() == 1  # only once until reset
    body = (await client.get("/api/v1/admin/overview", headers=headers)).json()
    assert body["users"] == 1 + len(seed.PEOPLE)
    assert body["admins"] == 3 and body["disabled"] == 2
    assert body["approvals_pending"] == 2
    assert sum(d["users"] for d in body["signins"]) > 14
    assert (await client.get("/api/v1/tasks", headers=headers)).json()  # today's list
    async with db_session_factory() as db:
        boss = await db.scalar(select(User.id).where(User.email == "boss@example.org"))
        mine = select(func.count()).select_from(Task).where(Task.owner_user_id == boss)
        assert await db.scalar(mine) == 13

    assert await seed.reset() == 0
    async with db_session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(User)) == 1
        assert await db.scalar(select(func.count()).select_from(Task)) == 0
        sample = AuditLog.details["sample"].astext == "true"
        assert await db.scalar(select(func.count()).select_from(AuditLog).where(sample)) == 0
    body = (await client.get("/api/v1/admin/overview", headers=headers)).json()
    assert body["users"] == 1 and body["approvals_pending"] == 0


async def test_health_reports_the_model_server_and_approvals(
        client: AsyncClient, db_session_factory, monkeypatch) -> None:
    from datetime import timedelta

    from app.core.config import get_settings
    from app.models import ApiUsage, Approval, User
    from app.models.base import utcnow

    headers = await _admin(client, db_session_factory)

    def health(body: dict) -> dict[str, dict]:
        return {h["name"]: h for h in body["health"]}

    first = health((await client.get("/api/v1/admin/overview", headers=headers)).json())
    assert first["AI model"]["state"] == "off" and first["Approvals"]["state"] == "ok"

    monkeypatch.setattr(get_settings(), "llm_base_url", "http://model.test/v1")
    async with db_session_factory() as db:
        owner = (await db.scalars(select(User))).first()
        for ok, ms in ((True, 40_000), (True, 50_000), (False, 1_000)):
            db.add(ApiUsage(agent="assistant", service="llm", ok=ok, latency_ms=ms))
        db.add(Approval(owner_user_id=owner.id, agent="task", action_type="task.create",
                        status="executing", payload={}, payload_hash="x" * 64, level="L1",
                        summary="Add a task",
                        decided_at=utcnow() - timedelta(minutes=9),
                        expires_at=utcnow() + timedelta(days=1)))
        await db.commit()
    body = health((await client.get("/api/v1/admin/overview", headers=headers)).json())
    assert body["AI model"]["state"] == "warn"
    detail = body["AI model"]["detail"]
    assert "1 of 3 calls failed" in detail and "slow" in detail
    assert body["Approvals"]["state"] == "warn" and "1 stuck" in body["Approvals"]["detail"]
