import uuid
from datetime import datetime, time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user, user_rate_limit
from app.assistant import brief as brief_service
from app.assistant import rules as rule_service
from app.core.database import get_db
from app.core.ratelimit import rate_limit
from app.models import DailyBrief, Profile, StandingRule
from app.models.base import utcnow
from app.models.phase7 import BRIEF_SECTIONS
from app.services.timeutil import zone

router = APIRouter(prefix="/assistant", tags=["assistant"])


# ---------- morning brief ----------

class SectionOut(BaseModel):
    key: str
    agent: str
    title: str
    lines: list[str]


class BriefOut(BaseModel):
    date: str
    headline: str
    sections: list[SectionOut]
    sent: bool  # False: a live preview, not yet sent today


class BriefSettings(BaseModel):
    brief_enabled: bool
    brief_time: time
    brief_sections: list[str]


class BriefSettingsIn(BaseModel):
    brief_enabled: bool | None = None
    brief_time: time | None = None
    brief_sections: list[str] | None = None

    @field_validator("brief_sections")
    @classmethod
    def _known(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and not set(value) <= set(BRIEF_SECTIONS):
            raise ValueError(f"Unknown section. Choose from: {', '.join(BRIEF_SECTIONS)}")
        return value


def _settings_out(row) -> BriefSettings:  # type: ignore[no-untyped-def]
    return BriefSettings(brief_enabled=row.brief_enabled, brief_time=row.brief_time,
                         brief_sections=row.brief_sections)


@router.get("/brief", response_model=BriefOut)
async def read_brief(current: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> BriefOut:
    """Today's brief if it went out, otherwise a live preview of what it would say."""
    now = utcnow()
    profile = await db.get(Profile, current.user.id)
    today = now.astimezone(zone(profile.timezone if profile else None)).date()
    row = await db.scalar(select(DailyBrief).where(DailyBrief.user_id == current.user.id,
                                                   DailyBrief.brief_date == today))
    if row is not None and row.headline:
        return BriefOut(date=row.brief_date.isoformat(), headline=row.headline,
                        sections=[SectionOut(**s) for s in row.sections], sent=True)
    built = await brief_service.build(db, current.user.id, now)
    await db.commit()  # may have created the default settings row
    return BriefOut(**{k: v for k, v in built.as_dict().items() if k != "sections"},
                    sections=[SectionOut(**vars(s)) for s in built.sections], sent=False)


@router.post("/brief/now", response_model=BriefOut,
             dependencies=[Depends(rate_limit("brief_send", 5, 3600)),
                           Depends(user_rate_limit("brief_send_user", 5, 3600)),
                           Depends(user_rate_limit("brief_send_day", 10, 86400))])
async def send_brief(current: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> BriefOut:
    """Build and send the brief now, on the channels chosen for "Morning brief"."""
    built = await brief_service.send(db, current.user.id, utcnow(), requested=True)
    await db.commit()
    return BriefOut(date=built.date, headline=built.headline,
                    sections=[SectionOut(**vars(s)) for s in built.sections], sent=True)


@router.get("/brief/settings", response_model=BriefSettings)
async def read_brief_settings(current: CurrentUser = Depends(get_current_user),
                              db: AsyncSession = Depends(get_db)) -> BriefSettings:
    row = await brief_service.get_settings_row(db, current.user.id)
    await db.commit()
    return _settings_out(row)


@router.put("/brief/settings", response_model=BriefSettings)
async def update_brief_settings(body: BriefSettingsIn,
                                current: CurrentUser = Depends(get_current_user),
                                db: AsyncSession = Depends(get_db)) -> BriefSettings:
    row = await brief_service.get_settings_row(db, current.user.id)
    for field, value in body.model_dump(exclude_unset=True).items():
        if value is not None:
            setattr(row, field, value)
    await db.commit()
    return _settings_out(row)


# ---------- standing rules ----------

class RuleIn(BaseModel):
    kind: rule_service.Kind
    params: dict[str, Any]
    label: str | None = Field(default=None, max_length=120)
    enabled: bool = True


class RuleUpdate(BaseModel):
    params: dict[str, Any] | None = None
    label: str | None = Field(default=None, min_length=1, max_length=120)
    enabled: bool | None = None


class RuleOut(BaseModel):
    id: uuid.UUID
    kind: str
    label: str
    summary: str
    params: dict[str, Any]
    enabled: bool
    created_at: datetime


class ParseIn(BaseModel):
    text: str = Field(min_length=3, max_length=300)


class DraftOut(BaseModel):
    kind: str
    params: dict[str, Any]
    summary: str


def _rule_out(rule: StandingRule) -> RuleOut:
    return RuleOut(id=rule.id, kind=rule.kind, label=rule.label, params=rule.params,
                   summary=rule_service.summary(rule.kind, rule.params), enabled=rule.enabled,
                   created_at=rule.created_at)


def _validated(kind: str, params: dict[str, Any]) -> dict[str, Any]:
    try:
        return rule_service.validate(kind, params)
    except rule_service.RuleError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


async def _rule_or_404(db: AsyncSession, user_id: uuid.UUID, rule_id: uuid.UUID) -> StandingRule:
    rule = await db.get(StandingRule, rule_id)
    if rule is None or rule.owner_user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rule not found")
    return rule


@router.get("/rules", response_model=list[RuleOut])
async def list_rules(current: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> list[RuleOut]:
    rows = (await db.scalars(select(StandingRule)
                             .where(StandingRule.owner_user_id == current.user.id)
                             .order_by(StandingRule.created_at))).all()
    return [_rule_out(r) for r in rows]


@router.post("/rules/parse", response_model=DraftOut,
             dependencies=[Depends(rate_limit("rule_parse", 30, 3600)),
                           Depends(user_rate_limit("rule_parse_user", 30, 3600))])
async def parse_rule(body: ParseIn, _: CurrentUser = Depends(get_current_user)) -> DraftOut:
    """Plain English to a draft rule. Nothing is saved: the app shows it for confirmation."""
    try:
        kind, params = await rule_service.parse(body.text)
    except rule_service.RuleError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return DraftOut(kind=kind, params=params, summary=rule_service.summary(kind, params))


@router.post("/rules", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
async def create_rule(body: RuleIn, current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> RuleOut:
    count = await db.scalar(select(func.count()).select_from(StandingRule)
                            .where(StandingRule.owner_user_id == current.user.id))
    if (count or 0) >= rule_service.MAX_RULES:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"You can have up to {rule_service.MAX_RULES} rules.")
    params = _validated(body.kind, body.params)
    label = (body.label or rule_service.summary(body.kind, params))[:120]
    rule = StandingRule(owner_user_id=current.user.id, kind=body.kind, label=label,
                        params=params, enabled=body.enabled, state={})
    db.add(rule)
    await db.commit()
    return _rule_out(rule)


@router.patch("/rules/{rule_id}", response_model=RuleOut)
async def update_rule(rule_id: uuid.UUID, body: RuleUpdate,
                      current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> RuleOut:
    rule = await _rule_or_404(db, current.user.id, rule_id)
    if body.params is not None:
        rule.params = _validated(rule.kind, body.params)
        rule.last_fired_key = None
    if body.label is not None:
        rule.label = body.label
    if body.enabled is not None:
        rule.enabled = body.enabled
    await db.commit()
    return _rule_out(rule)


@router.delete("/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_rule(rule_id: uuid.UUID, current: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> None:
    await db.delete(await _rule_or_404(db, current.user.id, rule_id))
    await db.commit()
