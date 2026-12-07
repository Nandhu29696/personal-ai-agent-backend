import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class GoogleSignInRequest(BaseModel):
    id_token: str = Field(min_length=20)
    device_label: str | None = Field(default=None, max_length=100)


class DevLoginRequest(BaseModel):
    email: EmailStr = "alex@example.com"
    display_name: str = Field(default="Alex", max_length=200)
    device_label: str | None = Field(default="dev", max_length=100)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=200)
    device_label: str | None = Field(default=None, max_length=100)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)
    device_label: str | None = Field(default=None, max_length=100)
    # Phone app: the token from an earlier confirmed sign-in on this device (web: a cookie).
    device_token: str | None = Field(default=None, max_length=100)


class LoginChallengeOut(BaseModel):
    """The password was right, but this device must be confirmed from the emailed link."""
    status: str = "confirm_email"
    challenge_id: uuid.UUID
    wait_token: str
    email_hint: str
    expires_in: int
    resend_after: int


class LoginWaitRequest(BaseModel):
    challenge_id: uuid.UUID
    wait_token: str = Field(min_length=10, max_length=100)


class LoginCodeRequest(LoginWaitRequest):
    code: str = Field(min_length=6, max_length=12)


class LoginLinkRequest(BaseModel):
    token: str = Field(min_length=10, max_length=100)


class LoginLinkOut(BaseModel):
    status: str  # waiting | confirmed | denied
    device_label: str | None
    requested_at: datetime


class TrustedDeviceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    label: str | None
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime
    this_device: bool = False


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class RefreshRequest(BaseModel):
    # Phone app: sent in the body. Web app: omitted; read from the httpOnly cookie instead.
    refresh_token: str | None = Field(default=None, min_length=20)


class ProfileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    timezone: str
    language: str
    phone: str | None = None


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    email_verified: bool
    display_name: str | None
    avatar_url: str | None
    profile: ProfileOut | None = None
    roles: list[str] = []
    mfa_enabled: bool = False  # has an authenticator app set up
    mfa_required: bool = False  # must have one (own choice, admin's switch or app-wide setting)


class TokenPair(BaseModel):
    access_token: str
    # Phone app only. For web requests (X-Client: web) it is set as an httpOnly cookie instead.
    refresh_token: str | None
    token_type: str = "bearer"  # noqa: S105 - OAuth token type, not a secret
    expires_in: int
    user: UserOut
    # Phone app, after an emailed sign-in confirmation: keep it to skip the next one.
    device_token: str | None = None


class SendCodeOut(BaseModel):
    status: str  # sent | already
    retry_after: int = 0  # seconds until another code can be sent


class VerifyEmailRequest(BaseModel):
    code: str = Field(pattern=r"^\s*\d{6}\s*$")


class RegisteredOut(BaseModel):
    """Account made, but not signed in: the emailed code must be entered first."""
    status: str = "verify_email"
    email: str
    retry_after: int = 0
    mail_sent: bool = True


class PublicVerifyRequest(VerifyEmailRequest):
    email: EmailStr


class PublicResendRequest(BaseModel):
    email: EmailStr


class MfaRequiredOut(BaseModel):
    """The password (or Google) was right; now the authenticator-app code."""
    status: str = "mfa_required"
    mfa_token: str


class MfaLoginRequest(BaseModel):
    mfa_token: str = Field(min_length=20, max_length=2000)
    code: str = Field(min_length=6, max_length=12)
    device_label: str | None = Field(default=None, max_length=100)


class MfaSetupOut(BaseModel):
    secret: str
    otpauth_uri: str


class MfaCodeRequest(BaseModel):
    code: str = Field(min_length=6, max_length=12)
