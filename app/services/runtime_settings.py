"""Server settings an admin can change in the app, without editing .env or restarting.

Each setting here is a field of app.core.config.Settings. A value saved in the database
(app_settings) replaces the .env value on the shared Settings object, so every
`get_settings().x` in the code sees it. The API and the worker each reload the saved values
at most every RELOAD_SECONDS, so a change reaches every process within about half a minute;
the process that saved it applies it at once. Deleting a saved value brings back .env's.

Only plain numbers and switches that are safe to change at runtime are listed: no secrets,
addresses or anything that needs a restart.
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import log
from app.models.settings import AppSetting

RELOAD_SECONDS = 30.0


@dataclass(frozen=True)
class Spec:
    key: str  # the Settings field (and the .env name, upper-cased)
    group: str
    label: str
    help: str
    unit: str
    minimum: int
    maximum: int


GROUPS = {
    "email": "Email",
    "news": "News",
    "checks": "Weather and travel",
    "assistant": "Assistant and AI model",
    "safety": "Approvals, sign-in and alerts",
    "retention": "Keeping data",
}

SPECS: list[Spec] = [
    Spec("gmail_sync_interval_minutes", "email", "Check mailboxes every",
         "How often Gmail and Outlook are checked for new mail, and how often an open Email "
         "page reloads.", "minutes", 1, 1440),
    Spec("gmail_initial_sync_days", "email", "Days of mail, by default",
         "Days of inbox mail shown for people who haven't chosen their own. "
         "Mail is read live and not stored.",
         "days", 1, 30),
    Spec("news_refresh_minutes", "news", "Keep fetched news for",
         "News isn't stored: after a fetch, everyone shares it for this long.", "minutes", 1, 120),
    Spec("news_max_age_hours", "news", "Oldest story shown",
         "Stories older than this are left out.", "hours", 6, 168),
    Spec("news_llm_summaries_per_run", "news", "AI summaries per fetch",
         "At most this many stories get an AI summary after each fetch (0: none).",
         "stories", 0, 100),
    Spec("weather_check_minutes", "checks", "Check weather alerts every",
         "How often each saved place's forecast is checked for warnings.", "minutes", 5, 1440),
    Spec("travel_check_minutes", "checks", "Check trips every",
         "How often upcoming trips are checked for weather and reminders.", "minutes", 15, 1440),
    Spec("assistant_daily_messages", "assistant", "Assistant messages per person per day",
         "Each message may make several model calls.", "messages", 0, 5000),
    Spec("llm_timeout_seconds", "assistant", "AI model time limit",
         "How long summaries, drafts and plans may take before giving up.", "seconds", 5, 300),
    Spec("llm_chat_timeout_seconds", "assistant", "Assistant reply time limit",
         "How long a chat reply may take to start. Local models need longer.",
         "seconds", 10, 600),
    Spec("approval_ttl_hours", "safety", "Approvals expire after",
         "An action waiting for approval is dropped after this long.", "hours", 1, 720),
    Spec("trusted_device_days", "safety", "Trust a confirmed device for",
         "After confirming a sign-in by email, that browser or phone skips it for this long.",
         "days", 1, 365),
    Spec("mfa_required", "safety", "Require an authenticator code at sign-in",
         "1: everyone must set up an authenticator app and enter its code to sign in (except "
         "people an admin exempts). 0: optional; people can turn it on in Settings.",
         "0 = off, 1 = on", 0, 1),
    Spec("notification_max_attempts", "safety", "Alert delivery attempts",
         "Tries per channel before an alert is marked failed.", "attempts", 1, 20),
    Spec("assistant_retention_days", "retention", "Keep assistant chats for",
         "Conversations untouched for this long are deleted.", "days", 1, 3650),
    Spec("notification_retention_days", "retention", "Keep alert history for",
         "Old alerts (they quote emails, medicines and briefs) are deleted after this.",
         "days", 7, 3650),
    Spec("audit_retention_days", "retention", "Keep the audit log for",
         "Security and admin events older than this are deleted.", "days", 30, 3650),
]
BY_KEY = {s.key: s for s in SPECS}

# .env values of the settings currently replaced, to put back when a saved value goes.
_env_values: dict[str, Any] = {}
_saved: dict[str, tuple[Any, Any, Any]] = {}  # key -> (value, updated_at, updated_by)
_loaded_at = -RELOAD_SECONDS


class InvalidSetting(ValueError):
    pass


def check(key: str, value: Any) -> int:
    """The value as stored, or InvalidSetting saying why not."""
    spec = BY_KEY.get(key)
    if spec is None:
        raise InvalidSetting(f"{key} can't be changed here")
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidSetting(f"{spec.label}: a whole number is needed")
    if not spec.minimum <= value <= spec.maximum:
        raise InvalidSetting(f"{spec.label}: choose {spec.minimum} to {spec.maximum} {spec.unit}")
    return value


def env_value(key: str) -> Any:
    return _env_values.get(key, getattr(get_settings(), key))


def _apply(rows: dict[str, tuple[Any, Any, Any]]) -> None:
    global _saved  # noqa: PLW0603
    s = get_settings()
    good = {}
    for key, row in rows.items():
        try:
            check(key, row[0])
        except InvalidSetting:
            log.warning("app_setting_ignored", key=key)  # never let a bad row break the app
            continue
        good[key] = row
    for key in list(_env_values):
        if key not in good:
            setattr(s, key, _env_values.pop(key))
    for key, (value, _at, _by) in good.items():
        _env_values.setdefault(key, getattr(s, key))
        setattr(s, key, value)
    _saved = good


async def load(db: AsyncSession) -> None:
    global _loaded_at  # noqa: PLW0603
    rows = (await db.scalars(select(AppSetting))).all()
    _apply({r.key: (r.value, r.updated_at, r.updated_by) for r in rows})
    _loaded_at = time.monotonic()


async def reload_if_stale(db_or_factory: AsyncSession | Callable[[], Any]) -> None:
    """Pick up changes saved by another process. Never raises: .env values still work."""
    if time.monotonic() - _loaded_at < RELOAD_SECONDS:
        return
    try:
        if isinstance(db_or_factory, AsyncSession):
            await load(db_or_factory)
        else:
            async with db_or_factory() as db:
                await load(db)
    except Exception:  # noqa: BLE001
        log.exception("app_settings_reload_failed")


async def save(db: AsyncSession, values: dict[str, Any], by: uuid.UUID) -> dict[str, tuple]:
    """Check every value first (all or nothing), then save. Returns {key: (old, new)} for
    the ones that changed. The caller commits, then calls load() to apply."""
    checked = {key: check(key, value) for key, value in values.items()}
    changed = {}
    for key, value in checked.items():
        old = current(key)
        row = await db.get(AppSetting, key)
        if value == env_value(key):
            if row is None:
                continue  # already the .env value
            await db.delete(row)  # back to .env, so a later .env change applies again
        elif row is None:
            db.add(AppSetting(key=key, value=value, updated_by=by))
        elif row.value != value:
            row.value, row.updated_by = value, by
        else:
            continue
        changed[key] = (old, value)
    return changed


async def forget(db: AsyncSession, key: str) -> tuple[Any, Any] | None:
    """Remove a saved value (back to .env). Returns (old, new), or None if none was saved."""
    if key not in BY_KEY:
        raise InvalidSetting(f"{key} can't be changed here")
    row = await db.get(AppSetting, key)
    if row is None:
        return None
    old = row.value
    await db.delete(row)
    return old, env_value(key)


def current(key: str) -> Any:
    return getattr(get_settings(), key)


def listing() -> list[dict[str, Any]]:
    out = []
    for group, title in GROUPS.items():
        items = []
        for spec in (s for s in SPECS if s.group == group):
            saved = _saved.get(spec.key)
            items.append({
                "key": spec.key, "env_name": spec.key.upper(), "label": spec.label,
                "help": spec.help, "unit": spec.unit, "min": spec.minimum, "max": spec.maximum,
                "value": current(spec.key), "default": env_value(spec.key),
                "overridden": saved is not None,
                "updated_at": saved[1] if saved else None,
            })
        out.append({"key": group, "title": title, "settings": items})
    return out


def reset() -> None:
    """Back to .env values and nothing loaded (tests)."""
    global _loaded_at  # noqa: PLW0603
    _apply({})
    _loaded_at = -RELOAD_SECONDS
