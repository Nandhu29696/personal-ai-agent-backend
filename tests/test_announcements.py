from httpx import AsyncClient
from sqlalchemy import select

from app.auth import roles
from app.models import User

PASSWORD = "lisbon-trip-2026"


async def _signed_in(client: AsyncClient, email: str) -> str:
    res = await client.post("/api/v1/auth/register", json={
        "display_name": email.split("@")[0], "email": email, "password": PASSWORD})
    assert res.status_code == 201, res.text
    return res.json()["access_token"]


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_admins_post_announcements_and_everyone_reads_the_running_ones(
        client: AsyncClient, db_session_factory) -> None:
    member = await _signed_in(client, "member@example.org")
    admin = await _signed_in(client, "boss@example.org")
    async with db_session_factory() as db:
        user = await db.scalar(select(User).where(User.email == "boss@example.org"))
        await roles.grant(db, user, roles.ADMIN, None)
        await db.commit()

    body = {"title": "Maintenance", "message": "Short downtime tonight at 22:00.",
            "level": "warning", "days": 2}
    # Members can't post or list the admin view.
    posted = await client.post("/api/v1/admin/announcements", headers=_h(member), json=body)
    listed = await client.get("/api/v1/admin/announcements", headers=_h(member))
    assert posted.status_code == 403 and listed.status_code == 403

    created = await client.post("/api/v1/admin/announcements", headers=_h(admin), json=body)
    assert created.status_code == 201
    item = created.json()
    assert item["level"] == "warning" and item["expires_at"]

    seen = await client.get("/api/v1/announcements", headers=_h(member))
    assert [a["title"] for a in seen.json()] == ["Maintenance"]

    # Bad input is refused.
    bad = await client.post("/api/v1/admin/announcements", headers=_h(admin),
                            json={**body, "days": 400})
    assert bad.status_code == 422

    gone = await client.delete(f"/api/v1/admin/announcements/{item['id']}", headers=_h(admin))
    assert gone.status_code == 204
    assert (await client.get("/api/v1/announcements", headers=_h(member))).json() == []
    assert (await client.delete(f"/api/v1/admin/announcements/{item['id']}",
                                headers=_h(admin))).status_code == 404
