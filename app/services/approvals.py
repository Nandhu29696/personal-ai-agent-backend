"""Policy and approval engine (plan §4).

Rules enforced here, in code, never in prompts:
- The minimum autonomy level of every action type is fixed by POLICY, not by the agent.
- Unknown and blocked action types are refused.
- An approval is bound to the payload hash and version shown to the user; any edit
  creates a new version, so an old approval can't run a changed action.
- Each approval executes at most once (idempotency key) and expires after a TTL.
"""

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import AutonomyLevel, ProposedAction
from app.core.config import get_settings
from app.core.logging import log
from app.models import ActionExecution, Approval, AuditLog, Reminder, Task
from app.models.base import utcnow
from app.services import usage

_LEVEL_ORDER = [AutonomyLevel.L0_READ, AutonomyLevel.L1_DRAFT, AutonomyLevel.L2_ACT,
                AutonomyLevel.L3_COMMIT]

# Minimum level per action type. Anything not listed is refused.
POLICY: dict[str, AutonomyLevel] = {
    "reminder.create": AutonomyLevel.L2_ACT,
    "task.create": AutonomyLevel.L2_ACT,
    # Asked for in the assistant chat: the user's own records, done straight away.
    "task.complete": AutonomyLevel.L2_ACT,
    "health.log": AutonomyLevel.L2_ACT,
    "weather.settings": AutonomyLevel.L2_ACT,
}
# Never allowed, whatever an agent proposes. Sending email is not something Personal AI Agent does.
BLOCKED: set[str] = {"money.transfer", "payment.create", "email.send", "email.forward"}


class ApprovalError(Exception):
    """The decision can't be applied. The message is safe to show to the user."""


class ApprovalNotFound(Exception):
    pass


def hash_payload(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


# ---------- executors: one per action type, validated payloads ----------

class ReminderPayload(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    remind_at: AwareDatetime
    task_id: uuid.UUID | None = None


class TaskPayload(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    due_at: AwareDatetime | None = None
    priority: str = Field(default="normal", pattern="^(high|normal|low)$")
    source_agent: str = "user"


Executor = Callable[[AsyncSession, uuid.UUID, uuid.UUID, dict[str, Any]], Awaitable[dict]]


async def _create_reminder(
    db: AsyncSession, user_id: uuid.UUID, approval_id: uuid.UUID, raw: dict[str, Any]
) -> dict:
    payload = ReminderPayload.model_validate(raw)
    if payload.task_id is not None:
        task = await db.get(Task, payload.task_id)
        if task is None or task.owner_user_id != user_id:
            raise ApprovalError("The task for this reminder no longer exists")
    reminder = Reminder(
        owner_user_id=user_id,
        task_id=payload.task_id,
        approval_id=approval_id,
        title=payload.title,
        remind_at=payload.remind_at,
    )
    db.add(reminder)
    await db.flush()
    return {"reminder_id": str(reminder.id), "remind_at": payload.remind_at.isoformat()}


async def _create_task(
    db: AsyncSession, user_id: uuid.UUID, approval_id: uuid.UUID, raw: dict[str, Any]
) -> dict:
    payload = TaskPayload.model_validate(raw)
    task = Task(owner_user_id=user_id, title=payload.title, due_at=payload.due_at,
                priority=payload.priority, source_agent=payload.source_agent)
    db.add(task)
    await db.flush()
    return {"task_id": str(task.id)}


EXECUTORS: dict[str, Executor] = {
    "reminder.create": _create_reminder,
    "task.create": _create_task,
}
PAYLOAD_MODELS: dict[str, type[BaseModel]] = {
    "reminder.create": ReminderPayload,
    "task.create": TaskPayload,
}


def register(action_type: str, minimum: AutonomyLevel, payload_model: type[BaseModel],
             executor: Executor) -> None:
    """Agents add their action types here; the policy level is fixed at registration."""
    if action_type in BLOCKED:
        raise ValueError(f"{action_type} is blocked by policy")
    POLICY[action_type] = minimum
    PAYLOAD_MODELS[action_type] = payload_model
    EXECUTORS[action_type] = executor


def _normalise(action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return PAYLOAD_MODELS[action_type].model_validate(payload).model_dump(mode="json")
    except ValidationError as exc:
        raise ApprovalError(f"Invalid details for {action_type}") from exc


# ---------- lifecycle ----------

async def create_proposal(
    db: AsyncSession, user_id: uuid.UUID, agent: str, action: ProposedAction
) -> Approval:
    if action.action_type in BLOCKED:
        raise ApprovalError("Personal AI Agent is not allowed to do that")
    minimum = POLICY.get(action.action_type)
    if minimum is None:
        raise ApprovalError(f"Unknown action: {action.action_type}")
    # Never trust the level an agent asks for: take the stricter of the two.
    level = max(action.level, minimum, key=_LEVEL_ORDER.index)
    payload = _normalise(action.action_type, action.payload)
    approval = Approval(
        owner_user_id=user_id,
        agent=agent,
        action_type=action.action_type,
        level=level.value,
        summary=action.summary,
        payload=payload,
        payload_hash=hash_payload(payload),
        expires_at=utcnow() + timedelta(hours=get_settings().approval_ttl_hours),
    )
    db.add(approval)
    db.add(AuditLog(owner_user_id=user_id, actor=f"agent:{agent}", action="approval.proposed",
                    target=action.action_type))
    await db.commit()
    return approval


async def _load_for_decision(db: AsyncSession, user_id: uuid.UUID, approval_id: uuid.UUID,
                             now: datetime) -> Approval:
    approval = await db.scalar(
        select(Approval)
        .where(Approval.id == approval_id, Approval.owner_user_id == user_id)
        .with_for_update()
    )
    if approval is None:
        raise ApprovalNotFound
    if approval.status != "proposed":
        raise ApprovalError(f"This action was already {approval.status}")
    if approval.expires_at <= now:
        approval.status = "expired"
        await db.commit()
        raise ApprovalError("This request expired. Ask Personal AI Agent to propose it again.")
    return approval


async def approve(
    db: AsyncSession, user_id: uuid.UUID, approval_id: uuid.UUID, payload_hash: str
) -> tuple[Approval, ActionExecution]:
    now = utcnow()
    approval = await _load_for_decision(db, user_id, approval_id, now)
    if payload_hash != approval.payload_hash:
        raise ApprovalError("This action changed after you saw it. Review it again.")

    key = f"approval:{approval.id}:v{approval.version}"
    existing = await db.scalar(
        select(ActionExecution).where(ActionExecution.idempotency_key == key)
    )
    if existing is not None:
        return approval, existing

    # Claim it before doing anything: an action may commit part-way (a Google token refresh
    # does), which would release the row lock, and a second tap must then see it's taken
    # rather than run it again.
    approval.decided_at = now
    approval.status = "executing"
    aid, agent, action_type, payload = (approval.id, approval.agent, approval.action_type,
                                        approval.payload)
    await db.commit()
    try:
        # Count any outside calls the action makes against the agent that proposed it.
        with usage.acting_as(agent):
            result = await EXECUTORS[action_type](db, user_id, aid, payload)
        status, outcome = "executed", ("succeeded", result)
    except (ApprovalError, ValidationError) as exc:
        await db.rollback()  # nothing half-done is kept
        status, outcome = "failed", ("failed", {"error": str(exc)})
    except Exception:
        await db.rollback()
        log.exception("approval_action_failed", action=action_type)
        status, outcome = "failed", ("failed", {"error": "Something went wrong doing this."})
    approval = await db.get_one(Approval, aid)
    approval.status = status
    execution = ActionExecution(approval_id=aid, idempotency_key=key, status=outcome[0],
                                result=outcome[1])
    db.add(execution)
    db.add(AuditLog(owner_user_id=user_id, actor="user", action=f"approval.{approval.status}",
                    target=approval.action_type, details={"approval_id": str(approval.id)}))
    await db.commit()
    return approval, execution


async def reject(db: AsyncSession, user_id: uuid.UUID, approval_id: uuid.UUID) -> Approval:
    now = utcnow()
    approval = await _load_for_decision(db, user_id, approval_id, now)
    approval.status = "rejected"
    approval.decided_at = now
    db.add(AuditLog(owner_user_id=user_id, actor="user", action="approval.rejected",
                    target=approval.action_type))
    await db.commit()
    return approval


async def edit(
    db: AsyncSession, user_id: uuid.UUID, approval_id: uuid.UUID, changes: dict[str, Any]
) -> Approval:
    """The user changes the details. New hash + version: earlier approvals of it are void."""
    approval = await _load_for_decision(db, user_id, approval_id, utcnow())
    payload = _normalise(approval.action_type, {**approval.payload, **changes})
    approval.payload = payload
    approval.payload_hash = hash_payload(payload)
    approval.version += 1
    await db.commit()
    return approval


STUCK_AFTER = timedelta(minutes=15)


async def fail_stuck(db: AsyncSession, now: datetime) -> int:
    """Worker job: an approval left "executing" (the server restarted mid-action) would refuse
    every later tap. After a while, record it as failed so the user can ask again."""
    stuck = list((await db.scalars(
        select(Approval)
        .where(Approval.status == "executing", Approval.decided_at < now - STUCK_AFTER)
        .limit(100)
        .with_for_update(skip_locked=True)
    )).all())
    for approval in stuck:
        key = f"approval:{approval.id}:v{approval.version}"
        done = await db.scalar(select(ActionExecution.id)
                               .where(ActionExecution.idempotency_key == key))
        approval.status = "failed"
        if done is None:
            db.add(ActionExecution(
                approval_id=approval.id, idempotency_key=key, status="failed",
                result={"error": "This was interrupted before it finished. Ask again."}))
        db.add(AuditLog(owner_user_id=approval.owner_user_id, actor="system",
                        action="approval.failed", target=approval.action_type,
                        details={"approval_id": str(approval.id), "reason": "interrupted"}))
    await db.commit()
    return len(stuck)
