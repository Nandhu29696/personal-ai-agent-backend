"""Refresh tokens for the web app live in an httpOnly cookie, never in page storage.

- The phone app keeps receiving the refresh token in the JSON body (it stores it in the
  Keychain / Keystore). A request counts as "web" only when it sends `X-Client: web`.
- For web requests the refresh token is set as a cookie that page scripts can't read
  (httpOnly), that only travels over HTTPS in production (Secure), that the browser never
  sends from another site (SameSite=Strict), and only to /api/v1/auth (Path).
- Reading the token from the cookie also requires the `X-Client: web` header. A custom
  header can't be added by a plain cross-site form or link, and CORS only lets the listed
  origins send it, which blocks cross-site request forgery even if SameSite were bypassed.
"""

from fastapi import Request, Response

from app.core.config import get_settings

HEADER = "x-client"
COOKIE_PATH = "/api/v1/auth"


def is_web(request: Request) -> bool:
    return request.headers.get(HEADER, "").lower() == "web"


def _secure() -> bool:
    s = get_settings()
    return s.app_env in {"staging", "production"} if s.refresh_cookie_secure is None \
        else s.refresh_cookie_secure


def set_refresh(response: Response, token: str) -> None:
    s = get_settings()
    response.set_cookie(
        key=s.refresh_cookie_name, value=token,
        max_age=s.refresh_token_ttl_days * 24 * 3600,
        path=COOKIE_PATH, domain=s.refresh_cookie_domain or None,
        secure=_secure(), httponly=True, samesite="strict",
    )


def clear_refresh(response: Response) -> None:
    s = get_settings()
    response.delete_cookie(key=s.refresh_cookie_name, path=COOKIE_PATH,
                           domain=s.refresh_cookie_domain or None,
                           secure=_secure(), httponly=True, samesite="strict")


def read_refresh(request: Request) -> str | None:
    if not is_web(request):
        return None
    return request.cookies.get(get_settings().refresh_cookie_name) or None


# A browser that finished an emailed sign-in confirmation keeps its trusted-device token in
# its own httpOnly cookie, beside the refresh token. It outlives sign-out on purpose.
DEVICE_COOKIE = "paa_device"


def set_device(response: Response, token: str) -> None:
    s = get_settings()
    response.set_cookie(
        key=DEVICE_COOKIE, value=token, max_age=s.trusted_device_days * 24 * 3600,
        path=COOKIE_PATH, domain=s.refresh_cookie_domain or None,
        secure=_secure(), httponly=True, samesite="strict",
    )


def read_device(request: Request) -> str | None:
    if not is_web(request):
        return None
    return request.cookies.get(DEVICE_COOKIE) or None
