import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user
from app.core.database import get_db
from app.integrations import calendar_sync
from app.integrations import connections as svc

router = APIRouter(prefix="/integrations", tags=["integrations"])

SERVICES: tuple[svc.Service, ...] = ("calendar", "gmail", "outlook")
GoogleService = Literal["calendar", "gmail"]
MicrosoftService = Literal["outlook"]
NAMES = {"google": "Google", "microsoft": "Microsoft"}


class IntegrationOut(BaseModel):
    provider: Literal["google", "microsoft"] = "google"
    service: str
    status: Literal["not_configured", "not_connected", "active", "needs_reauth"]
    granted_scopes: list[str] = []
    connected_at: datetime | None = None
    last_used_at: datetime | None = None
    last_error: str | None = None
    connected_email: str | None = None


class ConnectRequest(BaseModel):
    return_to: str = Field(default="personalaiagent://integrations", max_length=500)


class ConnectOut(BaseModel):
    authorization_url: str


@router.get("", response_model=list[IntegrationOut])
async def list_integrations(
    current: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> list[IntegrationOut]:
    out = []
    for service in SERVICES:
        provider = svc.PROVIDER_OF[service]
        conn = await svc.get_connection(db, current.user.id, service)
        if conn is None:
            out.append(IntegrationOut(
                provider=provider, service=service,
                status="not_connected" if svc.is_configured(provider) else "not_configured"))
        else:
            out.append(IntegrationOut(provider=provider, service=service,
                                      status=conn.status,  # type: ignore[arg-type]
                                      granted_scopes=conn.granted_scopes,
                                      connected_at=conn.connected_at,
                                      last_used_at=conn.last_used_at,
                                      last_error=conn.last_error,
                                      connected_email=conn.connected_email))
    return out


async def _connect(db: AsyncSession, user_id: uuid.UUID, service: svc.Service,
                   return_to: str) -> ConnectOut:
    try:
        url = await svc.start_connect(db, user_id, service, return_to)
    except svc.NotConfigured as exc:
        name = NAMES[svc.PROVIDER_OF[service]]
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            f"{name} connections aren't set up on this server yet") from exc
    except svc.BadReturnUrl as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return ConnectOut(authorization_url=url)


@router.post("/google/{service}/connect", response_model=ConnectOut)
async def connect(
    service: GoogleService,
    body: ConnectRequest,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConnectOut:
    return await _connect(db, current.user.id, service, body.return_to)


@router.post("/microsoft/{service}/connect", response_model=ConnectOut)
async def connect_microsoft(
    service: MicrosoftService,
    body: ConnectRequest,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ConnectOut:
    return await _connect(db, current.user.id, service, body.return_to)


async def _callback(db: AsyncSession, provider: svc.Provider, state: str, code: str | None,
                    error: str | None) -> RedirectResponse | HTMLResponse:
    back = await svc.finish_connect(db, state, code, error, provider)
    if back is None:
        return HTMLResponse(
            "<h1>This link has expired</h1>"
            "<p>Go back to Personal AI Agent and try connecting again.</p>",
            status_code=400,
        )
    return RedirectResponse(back, status_code=status.HTTP_302_FOUND)


@router.get("/google/callback", include_in_schema=False, response_model=None)
async def google_callback(
    state: str = Query(..., max_length=200),
    code: str | None = Query(None, max_length=2000),
    error: str | None = Query(None, max_length=200),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse | HTMLResponse:
    """Google sends the browser here. No bearer token: the one-time state identifies the user."""
    return await _callback(db, "google", state, code, error)


@router.get("/microsoft/callback", include_in_schema=False, response_model=None)
async def microsoft_callback(
    state: str = Query(..., max_length=200),
    code: str | None = Query(None, max_length=4000),  # Microsoft's codes are long
    error: str | None = Query(None, max_length=200),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse | HTMLResponse:
    """Microsoft sends the browser here, like Google's callback."""
    return await _callback(db, "microsoft", state, code, error)


class FinishRequest(BaseModel):
    finish: str = Field(min_length=10, max_length=200)


class FinishOut(BaseModel):
    status: Literal["connected", "error"]
    reason: str | None = None
    service: str


@router.post("/google/finish", response_model=FinishOut)
@router.post("/microsoft/finish", response_model=FinishOut)
async def finish(
    body: FinishRequest,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FinishOut:
    """The app confirms a connection after Google or Microsoft sent the browser back with
    `finish`. The one-time code knows which service it is for."""
    try:
        result, reason, service = await svc.complete_connect(db, current.user.id, body.finish)
    except svc.ConnectExpired as exc:
        raise HTTPException(status.HTTP_410_GONE,
                            "This connection link has expired. Try connecting again.") from exc
    except svc.ConnectNotYours as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "This connection was started from a different account, so "
                            "it wasn't connected. If you didn't start it, you can ignore "
                            "this.") from exc
    return FinishOut(status=result, reason=reason, service=service)


async def _disconnect(db: AsyncSession, user_id: uuid.UUID, service: svc.Service) -> None:
    if not await svc.disconnect(db, user_id, service):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not connected")
    if service == "calendar":
        await calendar_sync.remove_open_copies(db, user_id)
        await db.commit()


@router.post("/google/{service}/disconnect", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(
    service: GoogleService,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    await _disconnect(db, current.user.id, service)


@router.post("/microsoft/{service}/disconnect", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_microsoft(
    service: MicrosoftService,
    current: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Deletes the stored tokens. Microsoft has no per-app revoke: the person can also remove
    the app at their Microsoft account's app permissions page."""
    await _disconnect(db, current.user.id, service)
