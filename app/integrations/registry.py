"""Connectors: every outside app Personal AI Agent can link to, in one list.

Each entry says what the app is, which agent uses it, and in plain words what it may do.
Status comes from the user's records: an OAuth connection (Google, Microsoft) or, for
WhatsApp, a verified number. New connectors are added here; `actions` names the approval
actions a connector's tools may propose, so a reader can see that nothing a connector does
skips Approvals.
"""

import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations import connections
from app.notifications import whatsapp
from app.notifications.service import get_preferences

Status = Literal["not_configured", "not_connected", "active", "needs_reauth", "paused"]


@dataclass(frozen=True)
class Connector:
    key: str
    name: str
    category: Literal["mail", "calendar", "messaging"]
    agent: str
    can: tuple[str, ...]
    actions: tuple[str, ...] = ()
    provider: Literal["google", "microsoft", "meta"] = "google"


CONNECTORS: tuple[Connector, ...] = (
    Connector("gmail", "Gmail", "mail", "email",
              ("Read and sort your inbox", "Summarise threads",
               "Save reply drafts once you approve"), ("email.draft.save",)),
    Connector("outlook", "Outlook", "mail", "email",
              ("Read and sort your inbox", "Summarise threads",
               "Save reply drafts once you approve"), ("email.draft.save",), "microsoft"),
    Connector("calendar", "Google Calendar", "calendar", "task",
              ("Show your events", "Copy events into Tasks")),
    Connector("whatsapp", "WhatsApp", "messaging", "notification",
              ("Send your alerts to a number you verified",
               "Reply STOP or START to turn alerts off or on"), (), "meta"),
)
BY_KEY = {c.key: c for c in CONNECTORS}


@dataclass(frozen=True)
class ConnectorState:
    connector: Connector
    status: Status
    account: str | None = None


async def states(db: AsyncSession, user_id: uuid.UUID) -> list[ConnectorState]:
    out: list[ConnectorState] = []
    for c in CONNECTORS:
        if c.key == "whatsapp":
            out.append(await _whatsapp_state(db, user_id, c))
            continue
        conn = await connections.get_connection(db, user_id, c.key)
        if conn is None:
            status: Status = ("not_connected" if connections.is_configured(c.provider)
                              else "not_configured")
            out.append(ConnectorState(c, status))
        else:
            out.append(ConnectorState(c, "needs_reauth" if conn.status == "needs_reauth"
                                      else "active", conn.connected_email))
    return out


async def _whatsapp_state(db: AsyncSession, user_id: uuid.UUID, c: Connector) -> ConnectorState:
    if not whatsapp.is_configured():
        return ConnectorState(c, "not_configured")
    prefs = await get_preferences(db, user_id)
    if prefs.whatsapp_verified_at is None:
        return ConnectorState(c, "not_connected")
    return ConnectorState(c, "active" if prefs.whatsapp_enabled else "paused",
                          whatsapp.mask(prefs.whatsapp_phone))
