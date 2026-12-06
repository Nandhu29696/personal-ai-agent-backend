"""Admin: server settings saved in the database, applied without a restart."""

from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import get_settings
from app.models import AppSetting, AuditLog
from app.services import runtime_settings as runtime
from tests.test_admin_overview import PASSWORD, _admin


def _flat(groups: list[dict]) -> dict[str, dict]:
    return {s["key"]: s for g in groups for s in g["settings"]}


async def test_settings_are_admin_only(client: AsyncClient) -> None:
    res = await client.post("/api/v1/auth/register", json={
        "email": "member@example.org", "password": PASSWORD, "display_name": "Member"})
    h = {"Authorization": f"Bearer {res.json()['access_token']}"}
    assert (await client.get("/api/v1/admin/settings", headers=h)).status_code == 403
    put = await client.put("/api/v1/admin/settings", headers=h,
                           json={"values": {"news_refresh_minutes": 5}})
    assert put.status_code == 403
    assert (await client.delete("/api/v1/admin/settings/news_refresh_minutes",
                                headers=h)).status_code == 403
    assert (await client.get("/api/v1/admin/settings")).status_code == 401


async def test_change_applies_now_is_audited_and_resets(
    client: AsyncClient, db_session_factory
) -> None:
    h = await _admin(client, db_session_factory)
    before = _flat((await client.get("/api/v1/admin/settings", headers=h)).json())
    news = before["news_refresh_minutes"]
    env = get_settings().news_refresh_minutes
    assert news["value"] == env and news["default"] == env and news["overridden"] is False
    assert news["env_name"] == "NEWS_REFRESH_MINUTES" and news["max"] == 120
    # No secrets or addresses are offered.
    assert not any("key" in k or "secret" in k or "url" in k or "password" in k
                   for k in before if k != "key")

    res = await client.put("/api/v1/admin/settings", headers=h, json={"values": {
        "news_refresh_minutes": 3, "gmail_sync_interval_minutes": 15}})
    assert res.status_code == 200, res.text
    after = _flat(res.json())
    assert after["news_refresh_minutes"]["value"] == 3
    assert after["news_refresh_minutes"]["default"] == env
    assert after["news_refresh_minutes"]["overridden"] is True
    assert after["news_refresh_minutes"]["updated_at"]
    # Every `get_settings()` reader sees it straight away, e.g. the Email page's interval.
    assert get_settings().news_refresh_minutes == 3
    overview = (await client.get("/api/v1/email/overview", headers=h)).json()
    assert overview["sync_interval_minutes"] == 15

    async with db_session_factory() as db:
        logs = (await db.scalars(select(AuditLog).where(
            AuditLog.action == "admin.setting_changed"))).all()
        changes = {log.target: log.details for log in logs}
        assert changes["news_refresh_minutes"] == {"from": env, "to": 3}

    res = await client.delete("/api/v1/admin/settings/news_refresh_minutes", headers=h)
    assert res.status_code == 200
    assert _flat(res.json())["news_refresh_minutes"]["overridden"] is False
    assert get_settings().news_refresh_minutes == env
    # Saving the .env value again removes the saved row instead of pinning it.
    await client.put("/api/v1/admin/settings", headers=h,
                     json={"values": {"gmail_sync_interval_minutes": 5}})
    async with db_session_factory() as db:
        assert (await db.scalars(select(AppSetting.key))).all() == []
    assert (await client.delete("/api/v1/admin/settings/llm_api_key",
                                headers=h)).status_code == 404


async def test_invalid_values_save_nothing(client: AsyncClient, db_session_factory) -> None:
    h = await _admin(client, db_session_factory)
    travel = get_settings().travel_check_minutes
    for values in ({"news_refresh_minutes": 0}, {"news_refresh_minutes": 121},
                   {"news_refresh_minutes": "10"}, {"news_refresh_minutes": True},
                   {"news_refresh_minutes": 2.5}, {"llm_api_key": "x"},
                   {"jwt_signing_key": "x"}, {"auth_dev_login_enabled": True},
                   {"travel_check_minutes": travel + 30, "trusted_device_days": 999}):
        res = await client.put("/api/v1/admin/settings", headers=h, json={"values": values})
        assert res.status_code == 422, values
    async with db_session_factory() as db:
        assert (await db.scalars(select(AppSetting))).all() == []  # not even the valid one
    assert get_settings().travel_check_minutes == travel
    assert get_settings().auth_dev_login_enabled is True  # tests' .env, untouched


async def test_another_process_picks_up_saved_values(db_session_factory) -> None:
    env = get_settings().approval_ttl_hours
    async with db_session_factory() as db:  # saved by an admin in the API process
        db.add(AppSetting(key="approval_ttl_hours", value=12))
        db.add(AppSetting(key="audit_retention_days", value=5))  # below the minimum: ignored
        db.add(AppSetting(key="llm_api_key", value="sneaky"))  # not a runtime setting
        await db.commit()
    assert get_settings().approval_ttl_hours == env
    await runtime.reload_if_stale(db_session_factory)  # the worker's next loop
    assert get_settings().approval_ttl_hours == 12
    assert get_settings().audit_retention_days == 365
    assert get_settings().llm_api_key != "sneaky"
    async with db_session_factory() as db:  # the admin resets it elsewhere
        await db.delete(await db.get(AppSetting, "approval_ttl_hours"))
        await db.commit()
    await runtime.reload_if_stale(db_session_factory)  # within half a minute: not yet
    assert get_settings().approval_ttl_hours == 12
    runtime._loaded_at -= runtime.RELOAD_SECONDS
    await runtime.reload_if_stale(db_session_factory)
    assert get_settings().approval_ttl_hours == env
