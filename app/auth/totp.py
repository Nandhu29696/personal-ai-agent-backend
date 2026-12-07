"""Authenticator-app codes (TOTP, RFC 6238) and the rules for when a second step is needed.

Standard 6-digit, 30-second, SHA-1 codes, so Google Authenticator, Microsoft Authenticator,
Authy and 1Password all work. The secret is stored encrypted (AES-GCM, bound to the user).
A code can be used once: the time step of the last accepted code is kept, so a code that
was seen (shoulder-surfed, replayed) can't sign in again.

Whether a user needs the second step:
    their own choice (they enrolled)            -> always
    admin's per-user switch (mfa_override)      -> True forces it, False exempts them
    the app-wide switch (settings.mfa_required) -> applies to everyone with no override
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

import jwt

from app.core import crypto
from app.core.config import get_settings
from app.models import User

STEP = 30
DIGITS = 6
WINDOW = 1  # accept one step either side, for clocks a little out
ISSUER = "Personal AI Agent"
MFA_TOKEN_TTL = 300  # seconds to type the code after the password was right


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _code(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 10**DIGITS:0{DIGITS}d}"


def match(secret: str, code: str, *, after_step: int = 0, now: float | None = None) -> int | None:
    """The time step the code belongs to, or None if it's wrong or already used."""
    code = "".join(code.split())
    if len(code) != DIGITS or not code.isdigit():
        return None
    current = int((now if now is not None else time.time()) // STEP)
    found = None
    for step in range(current - WINDOW, current + WINDOW + 1):
        # compare every candidate so timing doesn't say which one matched
        if hmac.compare_digest(_code(secret, step), code) and step > after_step:
            found = step
    return found


def uri(secret: str, email: str) -> str:
    label = quote(f"{ISSUER}:{email}")
    return (f"otpauth://totp/{label}?secret={secret}&issuer={quote(ISSUER)}"
            f"&algorithm=SHA1&digits={DIGITS}&period={STEP}")


def _aad(user: User) -> str:
    return f"totp:{user.id}"


def seal(user: User, secret: str) -> str:
    return crypto.encrypt(secret, _aad(user))


def secret_of(user: User) -> str | None:
    if not user.totp_secret_enc:
        return None
    try:
        return crypto.decrypt(user.totp_secret_enc, _aad(user))
    except crypto.CryptoError:
        return None


def is_enrolled(user: User) -> bool:
    return user.mfa_enabled


def required_for(user: User) -> bool:
    """Must this person have a second step (whether or not they've set it up yet)?"""
    return user.mfa_required


def check_code(user: User, code: str) -> bool:
    """Verify a code for a signed-up user and burn it. The caller commits."""
    secret = secret_of(user)
    if secret is None:
        return False
    step = match(secret, code, after_step=user.totp_last_step or 0)
    if step is None:
        return False
    user.totp_last_step = step
    return True


# The short-lived proof that the password was right, held by the app while it asks for the code.
def make_mfa_token(user: User, device_label: str | None) -> str:
    s = get_settings()
    claims = {"sub": str(user.id), "typ": "mfa", "dl": device_label,
              "exp": int(time.time()) + MFA_TOKEN_TTL, "iat": int(time.time())}
    return jwt.encode(claims, s.jwt_signing_key, algorithm=s.jwt_algorithm)


def read_mfa_token(token: str) -> tuple[str, str | None] | None:
    s = get_settings()
    try:
        claims = jwt.decode(token, s.jwt_signing_key, algorithms=[s.jwt_algorithm],
                            options={"require": ["sub", "exp"]})
    except jwt.PyJWTError:
        return None
    if claims.get("typ") != "mfa":
        return None
    return claims["sub"], claims.get("dl")
