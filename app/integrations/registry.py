"""Connectors: every outside app Personal AI Agent can link to, in one list.

Each entry says what the app is, which agent uses it, and in plain words what it may do.
Entries that aren't built yet are listed as "coming soon" with what a server admin would need
to set up, so the page shows the whole plan. Payment services are left out on purpose: the
agent doesn't spend money.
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

Status = Literal["not_configured", "not_connected", "active", "needs_reauth", "paused",
                 "coming_soon"]
Category = Literal["mail", "calendar", "messaging", "tasks", "files", "media", "food", "maps",
                   "alerts"]


@dataclass(frozen=True)
class Connector:
    key: str
    name: str
    category: Category
    agent: str
    can: tuple[str, ...]
    actions: tuple[str, ...] = ()
    provider: str = "google"
    # An Ionicons name for the app's logo, or a plain icon when there is no logo.
    icon: str = "apps-outline"
    # False: listed so people can see what's coming; nothing connects yet.
    live: bool = True
    # What a server admin has to set up for it, in plain words (setting names, no values).
    setup: tuple[str, ...] = ()
    cost: str = ""
    docs: str = ""


def _soon(key: str, name: str, category: Category, agent: str, icon: str, can: tuple[str, ...],
          setup: tuple[str, ...], cost: str, docs: str) -> Connector:
    return Connector(key, name, category, agent, can, (), key, icon, False, setup, cost, docs)


CONNECTORS: tuple[Connector, ...] = (
    Connector("gmail", "Gmail", "mail", "email",
              ("Read and sort your inbox", "Summarise threads",
               "Save reply drafts once you approve"), ("email.draft.save",), "google",
              "logo-google", setup=("Google OAuth client (GOOGLE_WEB_CLIENT_ID and secret)",
                                    "TOKEN_ENCRYPTION_KEY"), cost="Free"),
    Connector("outlook", "Outlook", "mail", "email",
              ("Read and sort your inbox", "Summarise threads",
               "Save reply drafts once you approve"), ("email.draft.save",), "microsoft",
              "logo-microsoft", setup=("Microsoft Entra app (MICROSOFT_CLIENT_ID and secret)",
                                       "TOKEN_ENCRYPTION_KEY"), cost="Free"),
    Connector("calendar", "Google Calendar", "calendar", "task",
              ("Show your events", "Copy events into Tasks"), (), "google", "logo-google",
              setup=("Google OAuth client (same as Gmail)",), cost="Free"),
    Connector("whatsapp", "WhatsApp", "messaging", "notification",
              ("Send your alerts to a number you verified",
               "Reply STOP or START to turn alerts off or on"), (), "meta", "logo-whatsapp",
              setup=("WhatsApp Cloud API number and token (WHATSAPP_PHONE_NUMBER_ID, "
                     "WHATSAPP_ACCESS_TOKEN)", "Two approved message templates",
                     "For replies: WHATSAPP_APP_SECRET and WHATSAPP_VERIFY_TOKEN"),
              cost="Free test number; alerts are charged per message"),
    # --- Coming soon: shown with what each needs; none of them connects yet ----------------
    _soon("telegram", "Telegram", "messaging", "assistant", "paper-plane-outline",
          ("Chat with the assistant from Telegram", "Approve actions with buttons"),
          ("A bot token from @BotFather", "A webhook URL on this server"), "Free",
          "https://core.telegram.org/bots/api"),
    _soon("discord", "Discord", "messaging", "notification", "logo-discord",
          ("Send your alerts as direct messages",),
          ("A Discord application with a bot token",), "Free",
          "https://discord.com/developers/docs"),
    _soon("ntfy", "ntfy", "alerts", "notification", "notifications-outline",
          ("Push alerts without Google or Apple",),
          ("An ntfy server URL (ntfy.sh or your own)",), "Free, open source",
          "https://docs.ntfy.sh"),
    _soon("google_tasks", "Google Tasks", "tasks", "task", "logo-google",
          ("Keep your tasks in step with Google Tasks",),
          ("The Google OAuth client, with the Tasks scope added",), "Free",
          "https://developers.google.com/tasks"),
    _soon("microsoft_todo", "Microsoft To Do", "tasks", "task", "logo-microsoft",
          ("Keep your tasks in step with Microsoft To Do",),
          ("The Microsoft Entra app, with the Tasks.ReadWrite permission",), "Free",
          "https://learn.microsoft.com/graph/todo-concept-overview"),
    _soon("todoist", "Todoist", "tasks", "task", "checkbox-outline",
          ("Bring in your Todoist tasks",), ("A Todoist OAuth app (client ID and secret)",),
          "Free", "https://developer.todoist.com"),
    _soon("notion", "Notion", "tasks", "assistant", "document-text-outline",
          ("Search your Notion pages", "Add notes to a page you choose"),
          ("A Notion public integration (client ID and secret)",), "Free",
          "https://developers.notion.com"),
    _soon("trello", "Trello", "tasks", "task", "albums-outline",
          ("Show cards due soon",), ("A Trello Power-Up API key",), "Free",
          "https://developer.atlassian.com/cloud/trello"),
    _soon("asana", "Asana", "tasks", "task", "checkmark-done-outline",
          ("Show tasks assigned to you",), ("An Asana OAuth app (client ID and secret)",),
          "Free", "https://developers.asana.com"),
    _soon("google_drive", "Google Drive", "files", "assistant", "logo-google",
          ("Search files you pick from Drive",),
          ("The Google OAuth client, with the Drive file scope",), "Free",
          "https://developers.google.com/drive"),
    _soon("dropbox", "Dropbox", "files", "assistant", "logo-dropbox",
          ("Search files you pick from Dropbox",), ("A Dropbox app (app key and secret)",),
          "Free", "https://www.dropbox.com/developers"),
    _soon("nextcloud", "Nextcloud", "files", "assistant", "cloud-outline",
          ("Files and calendars on your own server (WebDAV and CalDAV)",),
          ("Your Nextcloud address and an app password",), "Free, open source",
          "https://nextcloud.com"),
    _soon("youtube", "YouTube", "media", "news", "logo-youtube",
          ("New videos from channels you follow",),
          ("The Google OAuth client, with the YouTube read-only scope",),
          "Free, with a daily quota", "https://developers.google.com/youtube/v3"),
    _soon("spotify", "Spotify", "media", "assistant", "musical-notes-outline",
          ("See what's playing", "Suggest a playlist"),
          ("A Spotify app (client ID and secret)",
           "Extended quota from Spotify for more than 5 users"), "Free for up to 5 users",
          "https://developer.spotify.com/documentation/web-api"),
    _soon("swiggy", "Swiggy", "food", "assistant", "fast-food-outline",
          ("Find food, Instamart groceries and Dineout tables",
           "Prepare an order for you to approve (no payments yet)"),
          ("Access to Swiggy's MCP server (invite only for production)",),
          "Free to build; production by invite", "https://mcp.swiggy.com/builders/docs/"),
    _soon("zomato", "Zomato", "food", "assistant", "restaurant-outline",
          ("Find restaurants and dishes near you",),
          ("Access to Zomato's MCP server",), "Terms for outside developers not confirmed",
          "https://github.com/Zomato/mcp-server-manifest"),
    _soon("ola_maps", "Ola Maps", "maps", "travel", "navigate-outline",
          ("Travel times and places for your plans",), ("An Ola Maps API key",),
          "100,000 free requests a month", "https://maps.olakrutrim.com"),
    _soon("google_maps", "Google Maps", "maps", "travel", "map-outline",
          ("Travel times and places for your plans",),
          ("A Google Maps Platform API key with billing set up",),
          "Free monthly allowance per API", "https://developers.google.com/maps"),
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
        if not c.live:
            out.append(ConnectorState(c, "coming_soon"))
            continue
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
