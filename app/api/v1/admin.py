"""Admin area: users, roles and account status. Every route requires the admin role."""

import uuid
from datetime import date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import and_, delete, distinct, func, not_, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, require_role
from app.auth import roles
from app.core.config import get_settings
from app.core.database import get_db
from app.models import (
    ApiUsage,
    Approval,
    AuditLog,
    AuthSession,
    JobExecution,
    JobRun,
    Notification,
    OAuthIdentity,
    RequestLog,
    Role,
    Task,
    User,
    UserRole,
    WorkerHeartbeat,
)
from app.models.base import utcnow

router = APIRouter(prefix="/admin", tags=["admin"])
admin_only = require_role(roles.ADMIN)


class AdminUser(BaseModel):
    id: uuid.UUID
    email: str
    display_name: str | None
    status: str
    roles: list[str]
    sign_in_methods: list[str]
    created_at: datetime
    last_login_at: datetime | None
    email_verified: bool = False
    mfa_enabled: bool = False  # has an authenticator app
    mfa_override: bool | None = None  # True: required, False: exempt, None: app-wide setting
    mfa_required: bool = False  # in effect now


class UserPage(BaseModel):
    total: int
    users: list[AdminUser]


class RoleOut(BaseModel):
    name: str
    description: str
    users: int


class Stats(BaseModel):
    users: int
    active_last_7_days: int
    disabled: int
    admins: int


class DayCount(BaseModel):
    day: date
    users: int


class AgentUsage(BaseModel):
    agent: str
    count: int


class HealthItem(BaseModel):
    name: str
    state: Literal["ok", "warn", "down", "off"]
    detail: str


class Overview(BaseModel):
    users: int
    new_users_7d: int
    active_7d: int
    admins: int
    disabled: int
    approvals_pending: int
    approvals_decided_7d: int
    approvals_approved_7d: int
    alerts_7d: int
    alerts_delivered_7d: int
    errors_24h: int
    signins: list[DayCount]
    agent_usage: list[AgentUsage]
    health: list[HealthItem]


AGENTS = ("task", "notification", "weather", "email", "news", "travel", "health")


class RoleChange(BaseModel):
    role: str
    grant: bool


class MfaChange(BaseModel):
    # True: this person must use an authenticator app. False: exempt. None: follow the app-wide
    # setting. reset=True also removes their authenticator (a lost phone).
    override: bool | None = None
    reset: bool = False


class StatusChange(BaseModel):
    status: Literal["active", "disabled"]


class JobStatusOut(BaseModel):
    name: str
    last_run_at: datetime | None
    last_started_at: datetime | None
    last_completed_at: datetime | None
    last_duration_ms: int | None
    last_status: str | None
    last_result_count: int | None
    last_error_type: str | None


class JobExecutionOut(BaseModel):
    id: uuid.UUID
    job_name: str
    started_at: datetime
    completed_at: datetime
    duration_ms: int
    status: str
    result_count: int
    error_type: str | None


class WorkerStatusOut(BaseModel):
    worker_id: str
    started_at: datetime
    last_seen_at: datetime
    poll_seconds: int
    status: str
    online: bool


class OperationsOut(BaseModel):
    jobs: list[JobStatusOut]
    recent_runs: list[JobExecutionOut]
    workers: list[WorkerStatusOut]


class AuditEventOut(BaseModel):
    id: uuid.UUID
    owner_user_id: uuid.UUID | None
    owner_email: str | None
    actor: str
    action: str
    target: str | None
    created_at: datetime


class RequestLogOut(BaseModel):
    id: uuid.UUID
    request_id: str
    method: str
    path: str
    status_code: int
    duration_ms: int
    occurred_at: datetime


TOTAL = "X-Total-Count"


async def _count(db: AsyncSession, query) -> int:  # type: ignore[no-untyped-def]
    return await db.scalar(select(func.count()).select_from(query.subquery())) or 0


async def _row(db: AsyncSession, user: User) -> AdminUser:
    methods = (await db.scalars(select(OAuthIdentity.provider)
                                .where(OAuthIdentity.user_id == user.id))).all()
    return AdminUser(id=user.id, email=user.email, display_name=user.display_name,
                     status=user.status, roles=await roles.names_for(db, user.id),
                     sign_in_methods=sorted(set(methods)), created_at=user.created_at,
                     last_login_at=user.last_login_at, email_verified=user.email_verified,
                     mfa_enabled=user.mfa_enabled, mfa_override=user.mfa_override,
                     mfa_required=user.mfa_required)


async def _user_or_404(db: AsyncSession, user_id: uuid.UUID) -> User:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return user


@router.get("/stats", response_model=Stats)
async def stats(_: CurrentUser = Depends(admin_only),
                db: AsyncSession = Depends(get_db)) -> Stats:
    week_ago = utcnow() - timedelta(days=7)
    count = select(func.count()).select_from(User)
    return Stats(
        users=await db.scalar(count) or 0,
        active_last_7_days=await db.scalar(count.where(User.last_login_at >= week_ago)) or 0,
        disabled=await db.scalar(count.where(User.status != "active")) or 0,
        admins=await roles.admin_count(db),
    )


async def _channel_failures(db: AsyncSession, channel: str, since: datetime) -> int:
    return await db.scalar(
        select(func.count()).select_from(Notification).where(
            Notification.created_at >= since,
            Notification.results[channel]["ok"].astext == "false",
        )) or 0


SLOW_MODEL_MS = 30_000  # a model answer slower than this on average is worth a look
STUCK_APPROVAL = timedelta(minutes=5)  # "executing" this long means it was cut off


async def _model_health(db: AsyncSession, since: datetime) -> HealthItem:
    """The AI model server, from what the last day of calls to it did (nothing is sent to it)."""
    if not get_settings().llm_base_url:
        return HealthItem(name="AI model", state="off", detail="Not set up")
    calls, failed, avg_ms = (await db.execute(
        select(func.count(), func.count().filter(ApiUsage.ok.is_(False)),
               func.avg(ApiUsage.latency_ms))
        .where(ApiUsage.service == "llm", ApiUsage.occurred_at >= since))).one()
    if not calls:
        return HealthItem(name="AI model", state="ok", detail="No calls today")
    avg_s = round((avg_ms or 0) / 1000)
    problems = []
    if failed:
        problems.append(f"{failed} of {calls} calls failed")
    if (avg_ms or 0) >= SLOW_MODEL_MS:
        problems.append(f"slow, {avg_s} s on average")
    if problems:
        return HealthItem(name="AI model", state="warn", detail=", ".join(problems) + " today")
    return HealthItem(name="AI model", state="ok",
                      detail=f"{calls} calls today, {avg_s} s on average")


async def _approvals_health(db: AsyncSession, now: datetime, since: datetime) -> HealthItem:
    """Actions waiting for an OK, ones cut off mid-way, and ones that failed today."""
    waiting = await db.scalar(select(func.count()).select_from(Approval)
                              .where(Approval.status == "proposed")) or 0
    stuck = await db.scalar(select(func.count()).select_from(Approval).where(
        Approval.status == "executing", Approval.decided_at < now - STUCK_APPROVAL)) or 0
    failed = await db.scalar(select(func.count()).select_from(Approval).where(
        Approval.status == "failed", Approval.decided_at >= since)) or 0
    if stuck or failed:
        parts = ([f"{stuck} stuck"] if stuck else []) + (
            [f"{failed} failed today"] if failed else [])
        return HealthItem(name="Approvals", state="warn", detail=", ".join(parts))
    return HealthItem(name="Approvals", state="ok", detail=f"{waiting} waiting for an OK")


async def _health(db: AsyncSession, now: datetime) -> list[HealthItem]:
    items = [HealthItem(name="API", state="ok", detail="Responding")]
    version = None
    if (await db.execute(text("SELECT to_regclass('alembic_version')"))).scalar():
        version = (await db.execute(text("SELECT version_num FROM alembic_version"))).scalar()
    items.append(HealthItem(name="Database", state="ok",
                            detail=f"Migration {version}" if version else "Connected"))

    beat = await db.scalar(select(WorkerHeartbeat)
                           .order_by(WorkerHeartbeat.last_seen_at.desc()).limit(1))
    if beat is None:
        items.append(HealthItem(name="Worker", state="down", detail="No heartbeat yet"))
    else:
        age = int((now - beat.last_seen_at).total_seconds())
        online = beat.status == "running" and age <= max(60, beat.poll_seconds * 3)
        ago = f"{age} s ago" if age < 120 else f"{age // 60} min ago"
        items.append(HealthItem(name="Worker", state="ok" if online else "down",
                                detail=f"Last seen {ago}"))

    failing = await db.scalar(select(func.count()).select_from(JobRun)
                              .where(JobRun.last_status == "failed")) or 0
    items.append(HealthItem(name="Background jobs", state="warn" if failing else "ok",
                            detail=f"{failing} failing" if failing else "All passing"))

    day_ago = now - timedelta(days=1)
    for channel, label in (("push", "Push"), ("email", "Email delivery")):
        failed = await _channel_failures(db, channel, day_ago)
        items.append(HealthItem(name=label, state="warn" if failed else "ok",
                                detail=f"{failed} failed today" if failed else "OK"))

    items.append(await _model_health(db, day_ago))
    items.append(await _approvals_health(db, now, day_ago))

    settings = get_settings()
    if settings.whatsapp_access_token and settings.whatsapp_phone_number_id:
        failed = await _channel_failures(db, "whatsapp", day_ago)
        items.append(HealthItem(name="WhatsApp", state="warn" if failed else "ok",
                                detail=f"{failed} failed today" if failed else "OK"))
    else:
        items.append(HealthItem(name="WhatsApp", state="off", detail="Not set up"))
    return items


@router.get("/overview", response_model=Overview)
async def overview(_: CurrentUser = Depends(admin_only),
                   db: AsyncSession = Depends(get_db)) -> Overview:
    """Everything the admin overview screen shows, in one request."""
    now = utcnow()
    week_ago, day_ago = now - timedelta(days=7), now - timedelta(days=1)
    count_users = select(func.count()).select_from(User)

    def count(model, *where):  # type: ignore[no-untyped-def]
        return db.scalar(select(func.count()).select_from(model).where(*where))

    # Distinct people signing in per day, from the audit log, for the last 14 days.
    first_day = (now - timedelta(days=13)).date()
    day = func.date(func.timezone("UTC", AuditLog.created_at))  # UTC days, whatever the DB zone is
    rows = (await db.execute(
        select(day, func.count(distinct(AuditLog.owner_user_id)))
        .where(AuditLog.action == "auth.sign_in", day >= first_day)
        .group_by(day))).all()
    by_day = {d: n for d, n in rows}
    signins = [DayCount(day=first_day + timedelta(days=i),
                        users=by_day.get(first_day + timedelta(days=i), 0)) for i in range(14)]

    # Agent activity this week: tasks created, approvals proposed and alerts raised by each agent.
    usage = dict.fromkeys(AGENTS, 0)
    for column, model in ((Task.source_agent, Task), (Approval.agent, Approval),
                          (Notification.source_agent, Notification)):
        for agent, n in (await db.execute(
                select(column, func.count()).where(model.created_at >= week_ago)
                .group_by(column))).all():
            if agent in usage:
                usage[agent] += n

    decided = Approval.decided_at >= week_ago
    return Overview(
        users=await db.scalar(count_users) or 0,
        new_users_7d=await db.scalar(count_users.where(User.created_at >= week_ago)) or 0,
        active_7d=await db.scalar(count_users.where(User.last_login_at >= week_ago)) or 0,
        admins=await roles.admin_count(db),
        disabled=await db.scalar(count_users.where(User.status != "active")) or 0,
        approvals_pending=await count(Approval, Approval.status == "proposed") or 0,
        approvals_decided_7d=await count(Approval, decided) or 0,
        approvals_approved_7d=await count(
            Approval, decided, Approval.status.in_(("approved", "executed"))) or 0,
        alerts_7d=await count(Notification, Notification.created_at >= week_ago) or 0,
        alerts_delivered_7d=await count(
            Notification, Notification.created_at >= week_ago,
            Notification.status.in_(("sent", "partial"))) or 0,
        errors_24h=await count(RequestLog, RequestLog.occurred_at >= day_ago,
                               RequestLog.status_code >= 500) or 0,
        signins=signins,
        agent_usage=sorted((AgentUsage(agent=a, count=n) for a, n in usage.items()),
                           key=lambda u: -u.count),
        health=await _health(db, now),
    )


@router.get("/operations", response_model=OperationsOut)
async def operations(_: CurrentUser = Depends(admin_only),
                     db: AsyncSession = Depends(get_db)) -> OperationsOut:
    jobs = (await db.scalars(select(JobRun).order_by(JobRun.name))).all()
    recent_runs = (await db.scalars(
        select(JobExecution).order_by(JobExecution.started_at.desc()).limit(50)
    )).all()
    now = utcnow()
    heartbeats = (await db.scalars(
        select(WorkerHeartbeat).order_by(WorkerHeartbeat.last_seen_at.desc()).limit(50)
    )).all()
    workers = [
        WorkerStatusOut(
            worker_id=row.worker_id,
            started_at=row.started_at,
            last_seen_at=row.last_seen_at,
            poll_seconds=row.poll_seconds,
            status=row.status,
            online=(
                row.status == "running"
                and row.last_seen_at >= now - timedelta(seconds=max(60, row.poll_seconds * 3))
            ),
        )
        for row in heartbeats
    ]
    return OperationsOut(
        jobs=[
            JobStatusOut(
                name=row.name,
                last_run_at=row.last_run_at,
                last_started_at=row.last_started_at,
                last_completed_at=row.last_completed_at,
                last_duration_ms=row.last_duration_ms,
                last_status=row.last_status,
                last_result_count=row.last_result_count,
                last_error_type=row.last_error_type,
            )
            for row in jobs
        ],
        recent_runs=[
            JobExecutionOut(
                id=row.id,
                job_name=row.job_name,
                started_at=row.started_at,
                completed_at=row.completed_at,
                duration_ms=row.duration_ms,
                status=row.status,
                result_count=row.result_count,
                error_type=row.error_type,
            )
            for row in recent_runs
        ],
        workers=workers,
    )


@router.get("/audit", response_model=list[AuditEventOut])
async def audit_events(
    response: Response,
    q: str | None = Query(None, max_length=100),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _: CurrentUser = Depends(admin_only),
    db: AsyncSession = Depends(get_db),
) -> list[AuditEventOut]:
    """Newest first. X-Total-Count gives the number of matching events, for paging."""
    query = select(AuditLog, User.email).outerjoin(User, User.id == AuditLog.owner_user_id)
    if q and q.strip():
        like = f"%{q.strip()}%"
        query = query.where(or_(
            User.email.ilike(like),
            AuditLog.actor.ilike(like),
            AuditLog.action.ilike(like),
            AuditLog.target.ilike(like),
        ))
    response.headers[TOTAL] = str(await _count(db, query))
    rows = (await db.execute(
        query.order_by(AuditLog.created_at.desc()).limit(limit).offset(offset)
    )).all()
    return [
        AuditEventOut(
            id=event.id,
            owner_user_id=event.owner_user_id,
            owner_email=email,
            actor=event.actor,
            action=event.action,
            target=event.target,
            created_at=event.created_at,
        )
        for event, email in rows
    ]


@router.get("/request-logs", response_model=list[RequestLogOut])
async def request_logs(
    response: Response,
    q: str | None = Query(None, max_length=100),
    method: str | None = Query(None, max_length=10),
    status_code: int | None = Query(None, ge=100, le=599),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _: CurrentUser = Depends(admin_only),
    db: AsyncSession = Depends(get_db),
) -> list[RequestLogOut]:
    retention_cutoff = utcnow() - timedelta(days=30)
    await db.execute(delete(RequestLog).where(RequestLog.occurred_at < retention_cutoff))
    await db.commit()
    query = select(RequestLog).where(RequestLog.occurred_at >= retention_cutoff)
    if q and q.strip():
        like = f"%{q.strip()}%"
        query = query.where(or_(
            RequestLog.path.ilike(like),
            RequestLog.request_id.ilike(like),
        ))
    if method:
        query = query.where(RequestLog.method == method.upper())
    if status_code is not None:
        query = query.where(RequestLog.status_code == status_code)
    response.headers[TOTAL] = str(await _count(db, query))
    rows = (await db.scalars(
        query.order_by(RequestLog.occurred_at.desc()).limit(limit).offset(offset)
    )).all()
    return [
        RequestLogOut(
            id=row.id,
            request_id=row.request_id,
            method=row.method,
            path=row.path,
            status_code=row.status_code,
            duration_ms=row.duration_ms,
            occurred_at=row.occurred_at,
        )
        for row in rows
    ]


@router.get("/users", response_model=UserPage)
async def list_users(q: str | None = Query(None, max_length=100),
                     role: str | None = Query(None, max_length=32),
                     mfa: Literal["on", "off"] | None = None,
                     limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0),
                     sort: Literal["created_at", "name", "last_login_at"] = "created_at",
                     order: Literal["asc", "desc"] = "desc",
                     _: CurrentUser = Depends(admin_only),
                     db: AsyncSession = Depends(get_db)) -> UserPage:
    query = select(User)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(User.email.ilike(like), User.display_name.ilike(like)))
    if role:
        query = query.where(User.id.in_(
            select(UserRole.user_id).join(Role, Role.id == UserRole.role_id)
            .where(Role.name == role)))
    if mfa:  # "on": an authenticator app is set up; "off": not yet
        enrolled = and_(User.totp_enabled_at.is_not(None), User.totp_secret_enc.is_not(None))
        query = query.where(enrolled if mfa == "on" else not_(enrolled))
    total = await db.scalar(select(func.count()).select_from(query.subquery())) or 0
    column = (func.lower(func.coalesce(User.display_name, User.email)) if sort == "name"
              else getattr(User, sort))
    ordered = column.asc() if order == "asc" else column.desc()
    if sort == "last_login_at":  # never signed in goes last either way
        ordered = ordered.nulls_last()
    users = (await db.scalars(query.order_by(ordered, User.id)
                              .limit(limit).offset(offset))).all()
    return UserPage(total=total, users=[await _row(db, u) for u in users])


@router.get("/roles", response_model=list[RoleOut])
async def list_roles(_: CurrentUser = Depends(admin_only),
                     db: AsyncSession = Depends(get_db)) -> list[RoleOut]:
    rows = (await db.execute(
        select(Role, func.count(UserRole.user_id))
        .outerjoin(UserRole, UserRole.role_id == Role.id)
        .group_by(Role.id).order_by(Role.id))).all()
    return [RoleOut(name=r.name, description=r.description, users=n) for r, n in rows]


@router.post("/users/{user_id}/roles", response_model=AdminUser)
async def change_role(user_id: uuid.UUID, body: RoleChange,
                      current: CurrentUser = Depends(admin_only),
                      db: AsyncSession = Depends(get_db)) -> AdminUser:
    user = await _user_or_404(db, user_id)
    try:
        if body.grant:
            await roles.grant(db, user, body.role, current.user.id)
        else:
            await roles.revoke(db, user, body.role, current.user.id)
    except roles.RoleError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await db.commit()
    return await _row(db, user)


@router.post("/users/{user_id}/status", response_model=AdminUser)
async def change_status(user_id: uuid.UUID, body: StatusChange,
                        current: CurrentUser = Depends(admin_only),
                        db: AsyncSession = Depends(get_db)) -> AdminUser:
    user = await _user_or_404(db, user_id)
    if body.status == "disabled":
        if user.id == current.user.id:
            raise HTTPException(status.HTTP_409_CONFLICT, "You can't disable your own account")
        if await roles.has_role(db, user.id, roles.ADMIN) and await roles.admin_count(db) <= 1:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "There must always be at least one active admin")
        # Sign them out everywhere now, not only when their access token expires.
        await db.execute(update(AuthSession)
                         .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
                         .values(revoked_at=utcnow()))
    if user.status != body.status:
        user.status = body.status
        db.add(AuditLog(owner_user_id=user.id, actor=f"user:{current.user.id}",
                        action=f"account.{body.status}"))
    await db.commit()
    return await _row(db, user)


@router.post("/users/{user_id}/mfa", response_model=AdminUser)
async def change_mfa(user_id: uuid.UUID, body: MfaChange,
                     current: CurrentUser = Depends(admin_only),
                     db: AsyncSession = Depends(get_db)) -> AdminUser:
    """Require, exempt or follow-the-default for one person's two-step sign-in, and remove
    their authenticator if they lost it (they set a new one up at next sign-in if required)."""
    user = await _user_or_404(db, user_id)
    user.mfa_override = body.override
    db.add(AuditLog(owner_user_id=user.id, actor=f"user:{current.user.id}",
                    action="account.mfa_override",
                    details={"override": body.override}))
    if body.reset and (user.mfa_enabled or user.totp_secret_enc):
        user.totp_secret_enc = user.totp_enabled_at = user.totp_last_step = None
        user.failed_mfa_attempts = 0
        # Sign them out everywhere, so the lost device can't keep a session.
        await db.execute(update(AuthSession)
                         .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
                         .values(revoked_at=utcnow()))
        db.add(AuditLog(owner_user_id=user.id, actor=f"user:{current.user.id}",
                        action="account.mfa_reset"))
    await db.commit()
    return await _row(db, user)
