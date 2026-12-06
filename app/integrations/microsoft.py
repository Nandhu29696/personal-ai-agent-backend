"""Minimal Microsoft identity platform (OAuth 2.0) client for Outlook mail. No Microsoft SDK.

The 'common' tenant takes personal accounts (Outlook.com, Hotmail) and work or school
Microsoft 365 accounts. `transport` can be replaced in tests with an httpx.MockTransport.
"""

from urllib.parse import urlencode

import httpx

from app.core.config import get_settings
from app.integrations.errors import ProviderError
from app.integrations.google import TokenSet, new_pkce
from app.services import usage

GRAPH = "https://graph.microsoft.com/v1.0"
ME_URL = f"{GRAPH}/me"
_GRAPH_SCOPE = "https://graph.microsoft.com/"

SCOPES = {
    # Read mail and create drafts. Mail.Send is never asked for: Personal AI Agent can't send.
    "outlook": ["offline_access", "User.Read", "Mail.ReadWrite"],
}
# offline_access isn't always echoed back in the token response; the refresh token shows it.
REQUIRED_SCOPES = {"outlook": ["User.Read", "Mail.ReadWrite"]}

transport: httpx.AsyncBaseTransport | None = None

__all__ = ["SCOPES", "MicrosoftError", "TokenSet", "new_pkce"]


class MicrosoftError(ProviderError):
    pass


def _base() -> str:
    tenant = get_settings().microsoft_tenant or "common"
    return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0"


def auth_url() -> str:
    return f"{_base()}/authorize"


def token_url() -> str:
    return f"{_base()}/token"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15, transport=transport,
                             event_hooks=usage.http_hooks(usage.microsoft_service))


def normalize_scopes(scopes: list[str]) -> list[str]:
    """Microsoft reports Graph scopes by their full URL; keep the short names."""
    return [s.removeprefix(_GRAPH_SCOPE) for s in scopes]


def authorization_url(service: str, state: str, code_challenge: str) -> str:
    s = get_settings()
    params = {
        "client_id": s.microsoft_client_id,
        "redirect_uri": s.microsoft_integration_redirect_uri,
        "response_type": "code",
        "response_mode": "query",
        "scope": " ".join(SCOPES[service]),
        "prompt": "select_account",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{auth_url()}?{urlencode(params)}"


def _token_set(data: dict, now: float, refresh_token: str | None = None) -> TokenSet:
    return TokenSet(
        access_token=data["access_token"],
        expires_at=now + int(data.get("expires_in", 3600)) - 60,  # refresh a minute early
        refresh_token=data.get("refresh_token") or refresh_token,  # Microsoft rotates them
        scopes=normalize_scopes(str(data.get("scope", "")).split()),
    )


def _error_code(res: httpx.Response) -> str:
    try:
        return str(res.json().get("error", ""))
    except (ValueError, AttributeError):
        return ""


async def exchange_code(code: str, code_verifier: str, now: float) -> TokenSet:
    s = get_settings()
    async with _client() as client:
        res = await client.post(token_url(), data={
            "client_id": s.microsoft_client_id,
            "client_secret": s.microsoft_client_secret,
            "code": code,
            "redirect_uri": s.microsoft_integration_redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": code_verifier,
            "scope": " ".join(SCOPES["outlook"]),
        })
    if res.status_code != 200:
        reason = _error_code(res)
        raise MicrosoftError(f"Microsoft refused the sign-in code ({res.status_code} {reason})"
                             .strip())
    return _token_set(res.json(), now)


async def refresh(refresh_token: str, now: float) -> TokenSet:
    s = get_settings()
    async with _client() as client:
        res = await client.post(token_url(), data={
            "client_id": s.microsoft_client_id,
            "client_secret": s.microsoft_client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
            "scope": " ".join(SCOPES["outlook"]),
        })
    if res.status_code != 200 and _error_code(res) in {"invalid_grant", "interaction_required"}:
        # Revoked, expired, password changed, or the organisation withdrew consent.
        raise MicrosoftError("Microsoft access was revoked or expired", reauth=True)
    if res.status_code != 200:
        raise MicrosoftError(f"Microsoft token refresh failed ({res.status_code})")
    return _token_set(res.json(), now, refresh_token)


async def revoke(token: str) -> None:
    """Microsoft has no endpoint that withdraws one app's token. Disconnecting deletes the
    stored tokens; the person can remove the app's access in their Microsoft account."""
    del token


async def account_email(access_token: str) -> str:
    async with _client() as client:
        res = await client.get(ME_URL, params={"$select": "mail,userPrincipalName"},
                               headers={"Authorization": f"Bearer {access_token}"})
    if res.status_code != 200:
        raise MicrosoftError(f"Microsoft account lookup failed ({res.status_code})")
    try:
        profile = res.json()
    except ValueError as exc:
        raise MicrosoftError("Microsoft returned an invalid account profile") from exc
    # Personal accounts often have no `mail`; their sign-in name is the address.
    email = profile.get("mail") or profile.get("userPrincipalName")
    if not isinstance(email, str) or "@" not in email:
        raise MicrosoftError("Microsoft did not provide an account email")
    return email.strip().lower()
