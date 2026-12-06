"""Minimal Google OAuth 2.0 and Calendar client (read-only). No Google SDK needed.

`transport` can be replaced in tests with an httpx.MockTransport.
"""

import base64
import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

import httpx

from app.core.config import get_settings
from app.services import usage

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint, not a secret
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
CALENDAR_EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"

SCOPES = {
    # Narrowest read-only scope: event details only, no calendar settings, no writes.
    "calendar": ["openid", "email", "https://www.googleapis.com/auth/calendar.events.readonly"],
    # Read mail + create drafts. gmail.compose technically allows sending; Personal AI Agent has no
    # send code path, and the policy engine blocks any send action.
    "gmail": [
        "openid",
        "email",
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
    ],
}

transport: httpx.AsyncBaseTransport | None = None


class GoogleError(Exception):
    def __init__(self, message: str, *, reauth: bool = False, stale_token: bool = False) -> None:
        super().__init__(message)
        self.reauth = reauth  # the user must connect again
        self.stale_token = stale_token  # refresh the access token and retry once


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10, transport=transport,
                             event_hooks=usage.http_hooks(usage.google_service))


async def account_email(access_token: str) -> str:
    async with _client() as client:
        res = await client.get(USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"})
    if res.status_code != 200:
        raise GoogleError(f"Google account lookup failed ({res.status_code})")
    try:
        profile = res.json()
    except ValueError as exc:
        raise GoogleError("Google returned an invalid account profile") from exc
    email = profile.get("email")
    if not isinstance(email, str) or not profile.get("email_verified"):
        raise GoogleError("Google did not provide a verified account email")
    return email.strip().lower()


def _reasons(res: httpx.Response) -> set[str]:
    """The machine-readable reasons in a Google error body (old and new formats)."""
    try:
        error = res.json().get("error", {})
    except (ValueError, AttributeError):
        return set()
    if not isinstance(error, dict):
        return set()
    found = set()
    for key in ("errors", "details"):
        entries = error.get(key, [])
        if isinstance(entries, list):
            found |= {str(item["reason"]) for item in entries
                      if isinstance(item, dict) and item.get("reason")}
    if error.get("status") == "RESOURCE_EXHAUSTED":
        found.add("RESOURCE_EXHAUSTED")
    return found


def api_disabled(res: httpx.Response) -> bool:
    return bool(_reasons(res) & {"accessNotConfigured", "SERVICE_DISABLED"})


RATE_LIMIT_REASONS = {
    "rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "quotaExceeded",
    "RATE_LIMIT_EXCEEDED", "RESOURCE_EXHAUSTED",
}


def rate_limited(res: httpx.Response) -> bool:
    """A 403 that means "too many requests for now", not "permission withdrawn": the user
    mustn't be asked to reconnect because the project hit its quota."""
    return bool(_reasons(res) & RATE_LIMIT_REASONS)


def new_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.decode().rstrip("=")


def authorization_url(service: str, state: str, code_challenge: str) -> str:
    s = get_settings()
    params = {
        "client_id": s.google_web_client_id,
        "redirect_uri": s.google_integration_redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES[service]),
        "access_type": "offline",  # we need a refresh token for background reads
        "include_granted_scopes": "true",
        "prompt": "consent select_account",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTH_URL}?{urlencode(params)}"


@dataclass
class TokenSet:
    access_token: str
    expires_at: float  # unix seconds
    refresh_token: str | None
    scopes: list[str]


def _token_set(data: dict, now: float, refresh_token: str | None = None) -> TokenSet:
    return TokenSet(
        access_token=data["access_token"],
        expires_at=now + int(data.get("expires_in", 3600)) - 60,  # refresh a minute early
        refresh_token=data.get("refresh_token") or refresh_token,
        scopes=normalize_scopes(data.get("scope", "").split()),
    )


# Google may report the short OpenID scopes by their long names, and vice versa.
_SCOPE_ALIASES = {
    "https://www.googleapis.com/auth/userinfo.email": "email",
    "https://www.googleapis.com/auth/userinfo.profile": "profile",
}


def normalize_scopes(scopes: list[str]) -> list[str]:
    """Granted scopes with both spellings of email/profile, so either one counts."""
    out = list(scopes)
    for long, short in _SCOPE_ALIASES.items():
        if long in out and short not in out:
            out.append(short)
        if short in out and long not in out:
            out.append(long)
    return out


async def exchange_code(code: str, code_verifier: str, now: float) -> TokenSet:
    s = get_settings()
    async with _client() as client:
        res = await client.post(TOKEN_URL, data={
            "code": code,
            "client_id": s.google_web_client_id,
            "client_secret": s.google_web_client_secret,
            "redirect_uri": s.google_integration_redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": code_verifier,
        })
    if res.status_code != 200:
        try:
            reason = res.json().get("error", "")
        except ValueError:
            reason = ""
        raise GoogleError(f"Google refused the sign-in code ({res.status_code} {reason})".strip())
    return _token_set(res.json(), now)


async def refresh(refresh_token: str, now: float) -> TokenSet:
    s = get_settings()
    async with _client() as client:
        res = await client.post(TOKEN_URL, data={
            "client_id": s.google_web_client_id,
            "client_secret": s.google_web_client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        })
    try:
        error = res.json().get("error") if res.status_code != 200 else None
    except ValueError:
        error = None
    if error == "invalid_grant":
        # Revoked by the user, expired (7 days in Testing mode), or password changed.
        raise GoogleError("Google access was revoked or expired", reauth=True)
    if res.status_code != 200:
        raise GoogleError(f"Google token refresh failed ({res.status_code})")
    return _token_set(res.json(), now, refresh_token)


async def revoke(token: str) -> None:
    async with _client() as client:
        await client.post(REVOKE_URL, data={"token": token})


@dataclass
class CalendarEvent:
    id: str
    title: str
    start: str  # ISO date-time, or a date for all-day events
    end: str
    all_day: bool
    location: str | None


class EventList(list[CalendarEvent]):
    """Events, plus whether the page limit cut the window short (more events came after)."""

    truncated: bool = False


async def list_events(
    access_token: str, time_min: datetime, time_max: datetime, max_pages: int = 4
) -> EventList:
    """Events in the window, oldest first. Repeating events come as single occurrences.
    Past max_pages the list stops early and says so (`truncated`)."""
    params = {
        "timeMin": time_min.isoformat(),
        "timeMax": time_max.isoformat(),
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": "250",
        "fields": "nextPageToken,items(id,summary,start,end,location,status)",
    }
    events = EventList()
    async with _client() as client:
        for page in range(max_pages):
            res = await client.get(CALENDAR_EVENTS_URL, params=params,
                                   headers={"Authorization": f"Bearer {access_token}"})
            if res.status_code == 401:
                raise GoogleError("Calendar access token rejected", stale_token=True)
            if res.status_code == 403:
                if api_disabled(res):
                    raise GoogleError("Google Calendar API is disabled in Google Cloud. "
                                      "Enable the Google Calendar API.")
                if rate_limited(res):
                    raise GoogleError("Google Calendar is busy (rate limit). Try again later.")
                raise GoogleError("Calendar permission missing", reauth=True)
            if res.status_code != 200:
                raise GoogleError(f"Calendar request failed ({res.status_code})")
            body = res.json()
            for item in body.get("items", []):
                if item.get("status") == "cancelled":
                    continue
                start, end = item.get("start", {}), item.get("end", {})
                events.append(CalendarEvent(
                    id=item["id"],
                    title=item.get("summary") or "(No title)",
                    start=start.get("dateTime") or start.get("date", ""),
                    end=end.get("dateTime") or end.get("date", ""),
                    all_day="date" in start and "dateTime" not in start,
                    location=item.get("location"),
                ))
            if not body.get("nextPageToken"):
                break
            if page == max_pages - 1:
                events.truncated = True
                break
            params["pageToken"] = body["nextPageToken"]
    return events
