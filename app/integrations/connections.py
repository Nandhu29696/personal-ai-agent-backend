"""Connecting, using and disconnecting Google and Microsoft services for a user."""

import json
import secrets
import time
import uuid
from datetime import datetime, timedelta
from types import ModuleType
from typing import Literal
from urllib.parse import urlencode, urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import crypto
from app.core.config import get_settings
from app.core.logging import log
from app.core.security import hash_token
from app.email_agent import cache as email_cache
from app.integrations import google, microsoft
from app.integrations.errors import ProviderError
from app.models import AuditLog, Connection, EmailSyncState, OAuthState
from app.models.base import utcnow

Service = Literal["calendar", "gmail", "outlook"]
Provider = Literal["google", "microsoft"]
STATE_TTL = timedelta(minutes=10)
CONFIRM_TTL = timedelta(minutes=5)  # from the provider's redirect to the app confirming
PROVIDER_OF: dict[str, Provider] = {"calendar": "google", "gmail": "google",
                                    "outlook": "microsoft"}
MAIL_SERVICES = ("gmail", "outlook")


class NotConfigured(Exception):
    """The provider's client credentials or the token encryption key are missing."""


class BadReturnUrl(ValueError):
    pass


def _aad(user_id: uuid.UUID, service: str) -> str:
    return f"{user_id}:{PROVIDER_OF[service]}:{service}"


def oauth(provider: str) -> ModuleType:
    """The provider's OAuth client: same functions in google.py and microsoft.py."""
    return microsoft if provider == "microsoft" else google


def is_configured(provider: str = "google") -> bool:
    s = get_settings()
    if provider == "microsoft":
        keys = bool(s.microsoft_client_id and s.microsoft_client_secret)
    else:
        keys = bool(s.google_web_client_id and s.google_web_client_secret)
    return keys and crypto.is_configured()


def _with_query(url: str, **params: str) -> str:
    return url + ("&" if "?" in url else "?") + urlencode(params)


async def get_connection(db: AsyncSession, user_id: uuid.UUID, service: str) -> Connection | None:
    return await db.scalar(select(Connection).where(
        Connection.owner_user_id == user_id, Connection.provider == PROVIDER_OF[service],
        Connection.service == service))


async def mail_connections(db: AsyncSession, user_id: uuid.UUID) -> list[Connection]:
    """The person's connected mailboxes (Gmail, Outlook), Gmail first."""
    rows = (await db.scalars(select(Connection).where(
        Connection.owner_user_id == user_id,
        Connection.service.in_(MAIL_SERVICES)))).all()
    return sorted(rows, key=lambda c: MAIL_SERVICES.index(c.service))


def return_allowed(url: str, prefix: str) -> bool:
    """Same scheme, host and port as an allowed prefix, and under its path. A plain string
    prefix would let https://app.example.com.evil.com or https://app.example.com@evil.com
    through when a prefix is configured without its trailing slash."""
    try:
        got, want = urlsplit(url), urlsplit(prefix)
        got_port, want_port = got.port, want.port
    except ValueError:
        return False
    if got.scheme.lower() != want.scheme.lower() or got.username or got.password:
        return False
    if want.scheme.lower() not in {"http", "https"}:
        # The app's own link scheme (personalaiagent://...): only the app can open it, so
        # anything under the prefix is fine.
        return url.startswith(prefix)
    if (got.hostname or "") != (want.hostname or "") or got_port != want_port:
        return False
    base = want.path.rstrip("/")
    return got.path == base or got.path.startswith(base + "/") or (not base and not got.path)


async def start_connect(db: AsyncSession, user_id: uuid.UUID, service: Service,
                        return_to: str) -> str:
    provider = PROVIDER_OF[service]
    if not is_configured(provider):
        raise NotConfigured
    if not any(return_allowed(return_to, p) for p in get_settings().allowed_return_prefixes):
        raise BadReturnUrl("return_to is not an allowed app link")
    state = secrets.token_urlsafe(32)
    verifier, challenge = google.new_pkce()
    db.add(OAuthState(state_hash=hash_token(state), user_id=user_id, provider=provider,
                      service=service, code_verifier=verifier, return_to=return_to,
                      expires_at=utcnow() + STATE_TTL))
    await db.commit()
    return oauth(provider).authorization_url(service, state, challenge)


async def finish_connect(db: AsyncSession, state: str, code: str | None,
                         error: str | None, provider: Provider = "google") -> str | None:
    """Handle the provider's redirect. Returns the app link to send the browser to, or None.

    Nothing is connected here. The browser could belong to someone other than the person who
    started (an attacker can send their own consent link to a victim), so the app, signed in,
    confirms with a one-time `finish` code; only the person who started can (see
    complete_connect).
    """
    now = utcnow()
    pending = await db.scalar(
        select(OAuthState).where(OAuthState.state_hash == hash_token(state)).with_for_update())
    if (pending is None or pending.used_at is not None or pending.expires_at <= now
            or pending.provider != provider):
        return None
    pending.used_at = now  # single use, whatever happens next
    back, service = pending.return_to, pending.service
    if error:
        log.info("connect_failed", service=service, reason=f"{provider}:{error}")
    if error == "access_denied":
        await db.commit()
        return _with_query(back, status="error", reason="access_denied", service=service)
    if error or not code:
        await db.commit()
        return _with_query(back, status="cancelled", service=service)
    finish = secrets.token_urlsafe(32)
    pending.state_hash = hash_token(finish)  # the state can't be used again; the code can
    pending.extra = {"stage": "confirm",
                     "code": crypto.encrypt(code, _aad(pending.user_id, service))}
    pending.expires_at = now + CONFIRM_TTL
    await db.commit()
    return _with_query(back, status="confirm", finish=finish, service=service)


class ConnectExpired(Exception):
    pass


class ConnectNotYours(Exception):
    pass


async def complete_connect(db: AsyncSession, user_id: uuid.UUID,
                           finish: str) -> tuple[str, str | None, str]:
    """The signed-in app confirms a connection. Returns (status, reason, service), status
    being "connected" or "error"."""
    now = utcnow()
    pending = await db.scalar(
        select(OAuthState).where(OAuthState.state_hash == hash_token(finish)).with_for_update())
    if (pending is None or (pending.extra or {}).get("stage") != "confirm"
            or pending.expires_at <= now):
        raise ConnectExpired
    if pending.user_id != user_id:
        # Started from another account: refuse and burn it, so it can't be finished at all.
        pending.extra = {"stage": "refused"}
        db.add(AuditLog(owner_user_id=pending.user_id, actor="system",
                        action="integration.connect_refused",
                        target=f"{pending.provider}:{pending.service}"))
        await db.commit()
        log.warning("connect_refused_other_user", service=pending.service)
        raise ConnectNotYours
    service, verifier = pending.service, pending.code_verifier
    code = crypto.decrypt(pending.extra["code"], _aad(user_id, service))
    pending.extra = {"stage": "done"}
    await db.commit()
    status, reason = await _exchange_and_save(db, user_id, service, code, verifier, now)
    return status, reason, service


async def _exchange_and_save(db: AsyncSession, user_id: uuid.UUID, service: str, code: str,
                             verifier: str, now: datetime) -> tuple[str, str | None]:
    provider = PROVIDER_OF[service]
    client = oauth(provider)
    try:
        tokens = await client.exchange_code(code, verifier, time.time())
    except (ProviderError, httpx.HTTPError) as exc:
        log.warning("connect_failed", service=service, reason="exchange_failed",
                    detail=str(exc)[:120])
        return "error", "exchange_failed"

    required = set(client.REQUIRED_SCOPES[service])
    if not required <= set(tokens.scopes):
        # The user unticked a permission on the consent screen.
        log.info("connect_failed", service=service, reason="permission_not_granted",
                 missing=sorted(required - set(tokens.scopes)))
        await _safe_revoke(provider, tokens.refresh_token or tokens.access_token)
        return "error", "permission_not_granted"
    if not tokens.refresh_token:
        log.info("connect_failed", service=service, reason="no_refresh_token")
        return "error", "no_refresh_token"
    try:
        connected_email = await client.account_email(tokens.access_token)
    except (ProviderError, httpx.HTTPError) as exc:
        log.warning("connect_failed", service=service,
                    reason="account_unavailable", detail=str(exc)[:120])
        await _safe_revoke(provider, tokens.refresh_token or tokens.access_token)
        return "error", "account_unavailable"

    blob = json.dumps({"access_token": tokens.access_token, "expires_at": tokens.expires_at,
                       "refresh_token": tokens.refresh_token})
    conn = await get_connection(db, user_id, service)
    if conn is None:
        conn = Connection(owner_user_id=user_id, provider=provider, service=service,
                          token_ciphertext="")
        db.add(conn)
    conn.token_ciphertext = crypto.encrypt(blob, _aad(user_id, service))
    conn.token_key_version = crypto.KEY_VERSION
    conn.granted_scopes = tokens.scopes
    conn.connected_email = connected_email
    conn.status = "active"
    conn.last_error = None
    conn.connected_at = now
    await db.flush()
    if service in MAIL_SERVICES:
        await _reset_mail_sync(db, conn.id)
    db.add(AuditLog(owner_user_id=user_id, actor="user", action="integration.connected",
                    target=f"{provider}:{service}"))
    await db.commit()
    return "connected", None


async def _reset_mail_sync(db: AsyncSession, connection_id: uuid.UUID) -> None:
    email_cache.forget_connection(connection_id)
    state = await db.get(EmailSyncState, connection_id)
    if state is None:
        db.add(EmailSyncState(connection_id=connection_id))
    else:
        state.last_sync_at = None  # the next look only sets the starting point


async def get_access_token(db: AsyncSession, conn: Connection, force_refresh: bool = False) -> str:
    aad = _aad(conn.owner_user_id, conn.service)
    blob = json.loads(crypto.decrypt(conn.token_ciphertext, aad))
    if not force_refresh and blob["expires_at"] > time.time():
        return blob["access_token"]
    try:
        tokens = await oauth(conn.provider).refresh(blob["refresh_token"], time.time())
    except ProviderError as exc:
        if exc.reauth:
            conn.status = "needs_reauth"
            conn.last_error = str(exc)
            await db.commit()
        raise
    blob.update(access_token=tokens.access_token, expires_at=tokens.expires_at,
                refresh_token=tokens.refresh_token)
    conn.token_ciphertext = crypto.encrypt(json.dumps(blob), aad)
    await db.commit()
    return tokens.access_token


CalendarStatus = Literal["not_configured", "not_connected", "connected", "needs_reauth", "error"]


async def todays_events(db: AsyncSession, user_id: uuid.UUID, start: datetime,
                        end: datetime) -> tuple[CalendarStatus, list[google.CalendarEvent]]:
    conn = await get_connection(db, user_id, "calendar")
    if conn is None:
        return ("not_connected" if is_configured() else "not_configured"), []
    if conn.status == "needs_reauth":
        return "needs_reauth", []
    try:
        try:
            events = await google.list_events(await get_access_token(db, conn), start, end)
        except google.GoogleError as exc:
            if not exc.stale_token:
                raise
            events = await google.list_events(await get_access_token(db, conn, True), start, end)
    except google.GoogleError as exc:
        if exc.reauth:
            conn.status = "needs_reauth"
            conn.last_error = str(exc)
            await db.commit()
            return "needs_reauth", []
        conn.last_error = str(exc)
        await db.commit()
        return "error", []
    except (httpx.HTTPError, crypto.CryptoError):
        return "error", []
    conn.last_used_at = utcnow()
    conn.last_error = None
    await db.commit()
    return "connected", events


async def _safe_revoke(provider: str, token: str | None) -> None:
    if not token:
        return
    try:
        await oauth(provider).revoke(token)
    except httpx.HTTPError:
        pass  # best effort; the token is deleted on our side either way


async def disconnect(db: AsyncSession, user_id: uuid.UUID, service: str) -> bool:
    conn = await get_connection(db, user_id, service)
    if conn is None:
        return False
    try:
        blob = json.loads(crypto.decrypt(conn.token_ciphertext, _aad(user_id, service)))
        await _safe_revoke(conn.provider, blob.get("refresh_token"))
    except crypto.CryptoError:
        pass
    email_cache.forget_connection(conn.id)  # mail read from it is dropped from memory too
    await db.delete(conn)
    db.add(AuditLog(owner_user_id=user_id, actor="user", action="integration.disconnected",
                    target=f"{conn.provider}:{service}"))
    await db.commit()
    return True
