import uuid
from datetime import timedelta

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    CurrentUser,
    get_current_user,
    get_current_user_optional,
    user_rate_limit,
)
from app.auth import (
    email_verify,
    google_oidc,
    login_confirm,
    passwords,
    roles,
    totp,
    web_cookie,
)
from app.auth.errors import AuthError
from app.auth.session_service import (
    IssuedTokens,
    revoke_all_sessions,
    revoke_by_refresh,
    revoke_session,
    rotate_session,
    start_session,
    upsert_user_for_identity,
)
from app.core.config import get_settings
from app.core.database import get_db
from app.core.ratelimit import rate_limit
from app.models import AuditLog, AuthSession, OAuthIdentity, TrustedDevice, User
from app.models.base import utcnow
from app.schemas.auth import (
    ChangePasswordRequest,
    DevLoginRequest,
    GoogleSignInRequest,
    LoginChallengeOut,
    LoginCodeRequest,
    LoginLinkOut,
    LoginLinkRequest,
    LoginRequest,
    LoginWaitRequest,
    MfaCodeRequest,
    MfaLoginRequest,
    MfaRequiredOut,
    MfaSetupOut,
    PublicResendRequest,
    PublicVerifyRequest,
    RefreshRequest,
    RegisteredOut,
    RegisterRequest,
    SendCodeOut,
    TokenPair,
    TrustedDeviceOut,
    UserOut,
    VerifyEmailRequest,
)

log = structlog.get_logger()
router = APIRouter(prefix="/auth", tags=["auth"])


async def _pair(db: AsyncSession, tokens: IssuedTokens, request: Request,
                response: Response) -> TokenPair:
    user = UserOut.model_validate(tokens.user)
    user.roles = await roles.names_for(db, tokens.user.id)
    web = web_cookie.is_web(request)
    if web:
        web_cookie.set_refresh(response, tokens.refresh_token)
    return TokenPair(
        access_token=tokens.access_token,
        refresh_token=None if web else tokens.refresh_token,
        expires_in=tokens.expires_in,
        user=user,
    )


async def _signed_in(db: AsyncSession, user: User, device_label: str | None,
                     request: Request, response: Response) -> TokenPair:
    try:
        return await _pair(db, await start_session(db, user, device_label), request, response)
    except AuthError as exc:  # disabled account
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc


def _unauthorized(exc: AuthError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))


MFA_MAX_FAILED = 5
MFA_LOCK_FOR = timedelta(minutes=15)


async def _second_step(db: AsyncSession, user: User,
                       device_label: str | None) -> JSONResponse | None:
    """202 asking for the authenticator code, when this person has set one up."""
    if not user.mfa_enabled:
        return None
    token = totp.make_mfa_token(user, device_label)
    await db.commit()  # keep what sign-in just recorded (last login, a new account)
    return JSONResponse(MfaRequiredOut(mfa_token=token).model_dump(mode="json"),
                        status_code=status.HTTP_202_ACCEPTED)


async def _spend_code(db: AsyncSession, user: User, code: str) -> None:
    """Check an authenticator code (once only). Too many wrong ones lock the account for a
    while, since a stolen mfa_token must not allow guessing all million codes."""
    now = utcnow()
    if user.locked_until and user.locked_until > now:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, passwords.LOCKED)
    if not totp.check_code(user, code):
        user.failed_mfa_attempts += 1
        if user.failed_mfa_attempts >= MFA_MAX_FAILED:
            user.locked_until = now + MFA_LOCK_FOR
            user.failed_mfa_attempts = 0
            db.add(AuditLog(owner_user_id=user.id, actor="system", action="auth.mfa_locked"))
        await db.commit()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That code isn't right. Try the new one "
                            "your authenticator app shows.")
    user.failed_mfa_attempts = 0


async def _password_user(db: AsyncSession, email: str) -> User | None:
    identity = await db.scalar(select(OAuthIdentity).where(
        OAuthIdentity.provider == "password",
        OAuthIdentity.provider_subject == email.strip().lower()))
    return await db.get(User, identity.user_id) if identity else None


@router.post("/google", response_model=TokenPair,
             dependencies=[Depends(rate_limit("google", 20, 60))])
async def sign_in_with_google(
    body: GoogleSignInRequest, request: Request, response: Response,
    db: AsyncSession = Depends(get_db),
) -> TokenPair | JSONResponse:
    """Exchange a Google ID token from the mobile app for a Personal AI Agent session."""
    try:
        identity = await google_oidc.verify_google_id_token(
            body.id_token, get_settings().google_web_client_id
        )
    except AuthError as exc:
        raise _unauthorized(exc) from exc
    user = await upsert_user_for_identity(
        db,
        provider="google",
        subject=identity.subject,
        email=identity.email,
        email_verified=identity.email_verified,
        display_name=identity.name,
        avatar_url=identity.picture,
    )
    if (asked := await _second_step(db, user, body.device_label)) is not None:
        return asked
    return await _signed_in(db, user, body.device_label, request, response)


@router.post("/register", response_model=RegisteredOut | TokenPair,
             status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(rate_limit("register", 5, 600))])
async def register(body: RegisterRequest, request: Request, response: Response,
                   db: AsyncSession = Depends(get_db)) -> RegisteredOut | TokenPair:
    """Create an email + password account. It can't sign in until the emailed code is entered
    (POST /auth/email/confirm), so nobody can use an address that isn't theirs."""
    try:
        user = await passwords.register(db, body.email, body.password, body.display_name)
    except passwords.PasswordPolicyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except AuthError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await db.commit()
    email = user.email
    if not get_settings().email_verification_required:
        pair = await _signed_in(db, user, body.device_label, request, response)
        try:  # best effort: the app can ask for the code later
            await email_verify.send_code(db, user)
        except Exception as exc:  # noqa: BLE001
            await db.rollback()
            log.warning("verify_code_on_register_failed", error=type(exc).__name__)
        return pair
    # A mail problem mustn't lose the account: the person can ask for the code again.
    try:
        sent = await email_verify.send_code(db, user)
    except Exception as exc:  # noqa: BLE001
        await db.rollback()
        log.warning("verify_code_on_register_failed", error=type(exc).__name__)
        return RegisteredOut(email=email, mail_sent=False)
    return RegisteredOut(email=email, retry_after=sent.retry_after,
                         mail_sent=sent.status == "sent")


@router.post("/email/confirm", dependencies=[Depends(rate_limit("email-confirm", 10, 600))])
async def confirm_email_public(body: PublicVerifyRequest,
                               db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    """Enter the emailed code, before signing in. Afterwards the account can sign in."""
    user = await _password_user(db, body.email)
    if user is None:
        await db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That code isn't right.")
    result = await email_verify.verify(db, user, body.code)
    if result.status == "wrong":
        tries = "1 try" if result.tries_left == 1 else f"{result.tries_left} tries"
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"That code isn't right. {tries} left.")
    if result.status == "locked":
        raise HTTPException(status.HTTP_410_GONE, "Too many wrong tries. Send a new code.")
    if result.status == "expired":
        raise HTTPException(status.HTTP_410_GONE, "That code has expired. Send a new one.")
    return {"status": "verified"}


@router.post("/email/new-code", response_model=SendCodeOut,
             dependencies=[Depends(rate_limit("email-resend", 10, 600))])
async def resend_email_public(body: PublicResendRequest,
                              db: AsyncSession = Depends(get_db)) -> SendCodeOut:
    """Send the code again, before signing in. Answers the same for unknown addresses."""
    user = await _password_user(db, body.email)
    if user is None or user.email_verified:
        return SendCodeOut(status="sent", retry_after=60)
    result = await email_verify.send_code(db, user)
    if result.status == "wait":
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "A code was sent recently. Try again shortly.",
                            headers={"Retry-After": str(result.retry_after)})
    if result.status == "locked":
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Too many wrong codes. This address can't be confirmed by code now.")
    if result.status == "failed":
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            "We couldn't send the email just now. Try again in a minute.")
    return SendCodeOut(status="sent", retry_after=result.retry_after)


@router.post("/login", response_model=TokenPair,
             responses={202: {"model": LoginChallengeOut,
                              "description": "New device: confirm from the email first"}},
             dependencies=[Depends(rate_limit("login", 10, 60))])
async def login(body: LoginRequest, request: Request, response: Response,
                db: AsyncSession = Depends(get_db)) -> TokenPair | JSONResponse:
    """Right password on a trusted device: signed in. On a new device: 202, and an email
    with a link and a code; the app then waits on /login/wait or sends /login/code."""
    try:
        user = await passwords.authenticate(db, body.email, body.password)
    except AuthError as exc:
        raise _unauthorized(exc) from exc
    if not user.email_verified and get_settings().email_verification_required:
        # Not signed in until the address is proven. Send a fresh code so they can finish now.
        sent = await email_verify.send_code(db, user)
        return JSONResponse(
            {"detail": "Confirm your email address first. We sent a code to it.",
             "code": "email_not_verified", "email": user.email,
             "retry_after": sent.retry_after, "mail_sent": sent.status == "sent"},
            status_code=status.HTTP_403_FORBIDDEN)
    if (asked := await _second_step(db, user, body.device_label)) is not None:
        return asked  # the authenticator code replaces the emailed new-device confirmation
    if get_settings().login_confirm_enabled:
        known = body.device_token or web_cookie.read_device(request)
        if not await login_confirm.is_trusted(db, user.id, known):
            started = await login_confirm.start(db, user, body.device_label)
            if started is None:
                raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                                    "Too many sign-in attempts. Try again in an hour.",
                                    headers={"Retry-After": "3600"})
            out = LoginChallengeOut(challenge_id=started.challenge_id,
                                    wait_token=started.wait_token,
                                    email_hint=started.email_hint,
                                    expires_in=started.expires_in,
                                    resend_after=started.resend_after)
            return JSONResponse(out.model_dump(mode="json"), status_code=status.HTTP_202_ACCEPTED)
    return await _signed_in(db, user, body.device_label, request, response)


_ENDED = {
    "expired": (status.HTTP_410_GONE, "This sign-in has expired. Sign in again."),
    "denied": (status.HTTP_403_FORBIDDEN,
               "This sign-in was stopped from the email. If that wasn't you, change your "
               "password."),
    "locked": (status.HTTP_410_GONE, "Too many wrong codes. Sign in again for a new one."),
}


def _ended(outcome: login_confirm.Outcome) -> HTTPException:
    code, detail = _ENDED.get(outcome.status, _ENDED["expired"])
    return HTTPException(code, detail)


async def _confirmed(db: AsyncSession, outcome: login_confirm.Outcome, request: Request,
                     response: Response) -> TokenPair:
    user = await db.get(User, outcome.user_id)
    if user is None:
        raise _ended(login_confirm.Outcome("expired"))
    device = await login_confirm.trust(db, user.id, outcome.device_label)
    pair = await _signed_in(db, user, outcome.device_label, request, response)  # commits
    if web_cookie.is_web(request):
        web_cookie.set_device(response, device)
    else:
        pair.device_token = device
    return pair


@router.post("/login/wait", response_model=TokenPair,
             responses={202: {"description": "Still waiting for the email to be used"}},
             dependencies=[Depends(rate_limit("login-wait", 120, 60))])
async def login_wait(body: LoginWaitRequest, request: Request, response: Response,
                     db: AsyncSession = Depends(get_db)) -> TokenPair | JSONResponse:
    """Asked every few seconds by the waiting app: signed in once the link is opened."""
    outcome = await login_confirm.poll(db, body.challenge_id, body.wait_token)
    if outcome.status == "waiting":
        return JSONResponse({"status": "waiting"}, status_code=status.HTTP_202_ACCEPTED)
    if outcome.status != "confirmed":
        raise _ended(outcome)
    return await _confirmed(db, outcome, request, response)


@router.post("/login/code", response_model=TokenPair,
             dependencies=[Depends(rate_limit("login-code", 20, 600))])
async def login_code(body: LoginCodeRequest, request: Request, response: Response,
                     db: AsyncSession = Depends(get_db)) -> TokenPair:
    """The 6-digit code from the email, for when it was read on another device."""
    outcome = await login_confirm.confirm_code(db, body.challenge_id, body.wait_token, body.code)
    if outcome.status == "wrong":
        tries = "1 try" if outcome.tries_left == 1 else f"{outcome.tries_left} tries"
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"That code isn't right. {tries} left.")
    if outcome.status != "confirmed":
        raise _ended(outcome)
    return await _confirmed(db, outcome, request, response)


@router.post("/login/new-email", response_model=SendCodeOut,
             dependencies=[Depends(rate_limit("login-new-email", 10, 600))])
async def login_resend(body: LoginWaitRequest,
                       db: AsyncSession = Depends(get_db)) -> SendCodeOut:
    """Email a new link and code; the earlier ones stop working."""
    outcome = await login_confirm.resend(db, body.challenge_id, body.wait_token)
    if outcome.status == "wait":
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "An email was sent recently. Try again shortly.",
                            headers={"Retry-After": str(outcome.retry_after)})
    if outcome.status == "busy":
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "We've sent several emails already. Sign in again later.")
    if outcome.status == "failed":
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            "We couldn't send the email just now. Try again in a minute.")
    if outcome.status != "waiting":
        raise _ended(outcome)
    return SendCodeOut(status="sent", retry_after=outcome.retry_after)


def _link_out(view: login_confirm.LinkView) -> LoginLinkOut:
    if view.status == "expired" or view.requested_at is None:
        raise HTTPException(status.HTTP_410_GONE,
                            "This link has expired or was already used. Sign in again for a "
                            "new one.")
    return LoginLinkOut(status=view.status, device_label=view.device_label,
                        requested_at=view.requested_at)


@router.post("/login/link", response_model=LoginLinkOut,
             dependencies=[Depends(rate_limit("login-link", 30, 60))])
async def login_link(body: LoginLinkRequest, db: AsyncSession = Depends(get_db)) -> LoginLinkOut:
    """What the emailed link is for. Only shows it: opening a link never confirms by itself
    (mail scanners open links)."""
    return _link_out(await login_confirm.preview(db, body.token))


@router.post("/login/link/confirm", response_model=LoginLinkOut,
             dependencies=[Depends(rate_limit("login-link-answer", 20, 60))])
async def login_link_confirm(body: LoginLinkRequest,
                             db: AsyncSession = Depends(get_db)) -> LoginLinkOut:
    return _link_out(await login_confirm.answer_link(db, body.token, approve=True))


@router.post("/login/link/deny", response_model=LoginLinkOut,
             dependencies=[Depends(rate_limit("login-link-answer", 20, 60))])
async def login_link_deny(body: LoginLinkRequest,
                          db: AsyncSession = Depends(get_db)) -> LoginLinkOut:
    return _link_out(await login_confirm.answer_link(db, body.token, approve=False))


@router.get("/devices", response_model=list[TrustedDeviceOut])
async def trusted_devices(request: Request, current: CurrentUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> list[TrustedDeviceOut]:
    """Browsers and phones that skip the emailed sign-in confirmation."""
    mine = await login_confirm.device_id_for(
        db, current.user.id,
        request.headers.get("x-device-token") or web_cookie.read_device(request))
    rows = (await db.scalars(
        select(TrustedDevice)
        .where(TrustedDevice.user_id == current.user.id, TrustedDevice.expires_at > utcnow())
        .order_by(TrustedDevice.last_used_at.desc())
        .limit(100)
    )).all()
    out = [TrustedDeviceOut.model_validate(r) for r in rows]
    for item in out:
        item.this_device = item.id == mine
    return out


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def forget_device(device_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> None:
    """That device must confirm by email at its next sign-in. Doesn't sign it out."""
    gone = await db.execute(delete(TrustedDevice).where(
        TrustedDevice.id == device_id, TrustedDevice.user_id == current.user.id))
    if not gone.rowcount:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Device not found")
    await db.commit()


@router.delete("/devices", status_code=status.HTTP_204_NO_CONTENT)
async def forget_devices(current: CurrentUser = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> None:
    await login_confirm.forget_all(db, current.user.id)
    await db.commit()


@router.post("/password", status_code=status.HTTP_204_NO_CONTENT,
             dependencies=[Depends(rate_limit("password", 5, 600))])
async def change_password(
    body: ChangePasswordRequest,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Change the password and sign out every other device."""
    try:
        await passwords.change_password(db, current.user, body.current_password,
                                        body.new_password)
    except passwords.PasswordPolicyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except AuthError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    await db.execute(
        update(AuthSession)
        .where(AuthSession.user_id == current.user.id,
               AuthSession.family_id != current.session.family_id,
               AuthSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    await login_confirm.forget_all(db, current.user.id)  # every device confirms by email again
    await db.commit()


@router.post("/dev-login", response_model=TokenPair, include_in_schema=False)
async def dev_login(body: DevLoginRequest, request: Request, response: Response,
                    db: AsyncSession = Depends(get_db)) -> TokenPair:
    """Local-only sign-in without Google, so the app runs in Expo Go. 404 everywhere else."""
    if not get_settings().dev_login_allowed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    user = await upsert_user_for_identity(
        db,
        provider="dev",
        subject=str(uuid.uuid5(uuid.NAMESPACE_URL, f"personal-ai-agent-dev:{body.email.lower()}")),
        email=body.email,
        email_verified=False,
        display_name=body.display_name,
        avatar_url=None,
    )
    return await _signed_in(db, user, body.device_label, request, response)


@router.post("/refresh", response_model=TokenPair,
             dependencies=[Depends(rate_limit("refresh", 30, 60))])
async def refresh(request: Request, response: Response, body: RefreshRequest | None = None,
                  db: AsyncSession = Depends(get_db)) -> TokenPair | JSONResponse:
    """Phone: refresh token in the body. Web: from the httpOnly cookie (needs X-Client: web)."""
    raw = (body.refresh_token if body else None) or web_cookie.read_refresh(request)
    if not raw:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in to continue")
    try:
        return await _pair(db, await rotate_session(db, raw), request, response)
    except AuthError as exc:
        if web_cookie.is_web(request):
            # A dead session: answer 401 and drop the cookie so the browser stops sending it.
            failed = JSONResponse({"detail": str(exc)}, status_code=status.HTTP_401_UNAUTHORIZED)
            web_cookie.clear_refresh(failed)
            return failed
        raise _unauthorized(exc) from exc


@router.post("/login/mfa", response_model=TokenPair,
             dependencies=[Depends(rate_limit("login-mfa", 10, 300))])
async def login_mfa(body: MfaLoginRequest, request: Request, response: Response,
                    db: AsyncSession = Depends(get_db)) -> TokenPair:
    """The authenticator-app code, after the password (or Google) was accepted."""
    read = totp.read_mfa_token(body.mfa_token)
    user = None
    if read is not None:
        try:
            user = await db.get(User, uuid.UUID(read[0]))
        except ValueError:
            user = None
    if read is None or user is None or user.status != "active" or not user.mfa_enabled:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            "This sign-in has expired. Sign in again.")
    await _spend_code(db, user, body.code)
    return await _signed_in(db, user, body.device_label or read[1], request, response)


@router.post("/mfa/setup", response_model=MfaSetupOut,
             dependencies=[Depends(rate_limit("mfa-setup", 10, 600))])
async def mfa_setup(current: CurrentUser = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)) -> MfaSetupOut:
    """Start setting up an authenticator app: a new secret to add to it. Not active until a
    code from the app is confirmed (POST /auth/mfa/enable)."""
    user = current.user
    if user.mfa_enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "Two-step sign-in is already on")
    if not totp.crypto.is_configured():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "Two-step sign-in isn't available on this server yet")
    secret = totp.new_secret()
    user.totp_secret_enc = totp.seal(user, secret)
    user.totp_enabled_at = None
    user.totp_last_step = None
    await db.commit()
    return MfaSetupOut(secret=secret, otpauth_uri=totp.uri(secret, user.email))


@router.post("/mfa/enable", response_model=UserOut,
             dependencies=[Depends(rate_limit("mfa-enable", 10, 600))])
async def mfa_enable(body: MfaCodeRequest, current: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> UserOut:
    user = current.user
    if user.mfa_enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "Two-step sign-in is already on")
    if not user.totp_secret_enc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Start the setup first")
    await _spend_code(db, user, body.code)
    user.totp_enabled_at = utcnow()
    db.add(AuditLog(owner_user_id=user.id, actor="user", action="auth.mfa_enabled"))
    await db.commit()
    out = UserOut.model_validate(user)
    out.roles = await roles.names_for(db, user.id)
    return out


@router.post("/mfa/disable", response_model=UserOut,
             dependencies=[Depends(rate_limit("mfa-disable", 10, 600))])
async def mfa_disable(body: MfaCodeRequest, current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> UserOut:
    """Turn it off with a current code. Not allowed while an admin (or the app-wide setting)
    requires it for this account."""
    user = current.user
    if not user.mfa_enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "Two-step sign-in is already off")
    if user.mfa_override is True or (user.mfa_override is None and get_settings().mfa_required):
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Two-step sign-in is required for your account")
    await _spend_code(db, user, body.code)
    user.totp_secret_enc = user.totp_enabled_at = user.totp_last_step = None
    db.add(AuditLog(owner_user_id=user.id, actor="user", action="auth.mfa_disabled"))
    await db.commit()
    out = UserOut.model_validate(user)
    out.roles = await roles.names_for(db, user.id)
    return out


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT,
             dependencies=[Depends(rate_limit("logout", 30, 60))])
async def logout(
    request: Request, response: Response, body: RefreshRequest | None = None,
    current: CurrentUser | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Sign this device out. Works even after the access token has expired (an idle tab on a
    shared computer): the refresh token, from the body or the web cookie, is enough. The
    cookie is always cleared, so the browser can't sign back in on its own."""
    raw = (body.refresh_token if body else None) or web_cookie.read_refresh(request)
    if current is not None:
        await revoke_session(db, current.session)
    elif raw:
        await revoke_by_refresh(db, raw)
    web_cookie.clear_refresh(response)


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_all(
    response: Response, current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    await login_confirm.forget_all(db, current.user.id)
    await revoke_all_sessions(db, current.user.id)  # commits
    web_cookie.clear_refresh(response)


@router.post("/email/code", response_model=SendCodeOut,
             dependencies=[Depends(user_rate_limit("email-code", 10, 3600))])
async def send_email_code(current: CurrentUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> SendCodeOut:
    """Email a 6-digit code to the account's address."""
    result = await email_verify.send_code(db, current.user)
    if result.status == "wait":
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "A code was sent recently. Try again shortly.",
                            headers={"Retry-After": str(result.retry_after)})
    if result.status == "locked":
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Too many wrong codes. This address can't be confirmed by code now.")
    if result.status == "failed":
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            "We couldn't send the email just now. Try again in a minute.")
    return SendCodeOut(status=result.status, retry_after=result.retry_after)


@router.post("/email/verify", response_model=UserOut,
             dependencies=[Depends(user_rate_limit("email-verify", 20, 3600))])
async def verify_email(body: VerifyEmailRequest,
                       current: CurrentUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> UserOut:
    """Check the emailed code. On success the account's address counts as proven."""
    result = await email_verify.verify(db, current.user, body.code)
    if result.status == "wrong":
        tries = "1 try" if result.tries_left == 1 else f"{result.tries_left} tries"
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"That code isn't right. {tries} left.")
    if result.status == "locked":
        raise HTTPException(status.HTTP_410_GONE, "Too many wrong tries. Send a new code.")
    if result.status == "expired":
        raise HTTPException(status.HTTP_410_GONE, "That code has expired. Send a new one.")
    out = UserOut.model_validate(current.user)  # verify() marked it confirmed
    out.roles = await roles.names_for(db, current.user.id)
    return out
