import time
from dataclasses import dataclass

import structlog
from fastapi.concurrency import run_in_threadpool
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from app.auth.errors import AuthError
from app.services import usage

log = structlog.get_logger()

# A PC clock a little off from Google's makes a fresh token look "used too early".
CLOCK_SKEW_SECONDS = 30


@dataclass(frozen=True)
class GoogleIdentity:
    subject: str
    email: str
    email_verified: bool
    name: str | None
    picture: str | None


def _verify_sync(raw: str, audience: str) -> dict:
    # Checks the signature against Google's keys plus iss, aud and exp.
    return id_token.verify_oauth2_token(raw, google_requests.Request(), audience,
                                        clock_skew_in_seconds=CLOCK_SKEW_SECONDS)


async def verify_google_id_token(raw: str, audience: str) -> GoogleIdentity:
    if not audience:
        raise AuthError("Google sign-in is not configured on the server")
    started = time.monotonic()
    reached = False
    try:
        claims = await run_in_threadpool(_verify_sync, raw, audience)
        reached = True
    except ValueError as exc:
        reached = True  # Google answered; the token itself was bad
        log.warning("google_token_rejected", reason=str(exc)[:200])
        raise AuthError("Google token is invalid or expired") from exc
    finally:
        await usage.record("google_account", ok=reached, operation="verify_id_token",
                           latency_ms=int((time.monotonic() - started) * 1000))
    if not claims.get("email_verified"):
        raise AuthError("Google account email is not verified")
    return GoogleIdentity(
        subject=claims["sub"],
        email=claims["email"],
        email_verified=True,
        name=claims.get("name"),
        picture=claims.get("picture"),
    )
