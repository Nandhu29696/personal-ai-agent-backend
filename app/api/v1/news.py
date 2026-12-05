import uuid
from datetime import datetime, time

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user, user_rate_limit
from app.core.database import get_db
from app.models import NewsStory
from app.models.base import utcnow
from app.news import service as news
from app.news.feeds import TOPICS
from app.news.text import Ranked

router = APIRouter(prefix="/news", tags=["news"])


class Source(BaseModel):
    name: str
    url: str


class StoryOut(BaseModel):
    id: uuid.UUID
    title: str
    summary: str
    summarized_by: str
    topic: str
    published_at: datetime
    sources: list[Source]
    reason: str | None = None
    image_url: str | None = None


class PrefsIn(BaseModel):
    topics: list[str] | None = None
    keywords: list[str] | None = Field(default=None, max_length=20)
    muted: list[str] | None = Field(default=None, max_length=20)
    digest_enabled: bool | None = None
    digest_time: time | None = None

    @field_validator("topics")
    @classmethod
    def _known_topics(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and not set(value) <= set(TOPICS):
            raise ValueError(f"Unknown topic. Choose from: {', '.join(TOPICS)}")
        return value

    @field_validator("keywords", "muted")
    @classmethod
    def _clean_words(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return list(dict.fromkeys(w.strip()[:40] for w in value if w.strip()))


class PrefsOut(BaseModel):
    topics: list[str]
    keywords: list[str]
    muted: list[str]
    digest_enabled: bool
    digest_time: time


class DigestOut(BaseModel):
    date: str | None
    stories: list[StoryOut]


def _story(story: NewsStory, ranked: Ranked | None = None) -> StoryOut:
    return StoryOut(
        id=story.id, title=story.title, summary=story.summary,
        summarized_by=story.summarized_by, topic=story.topic,
        published_at=story.published_at,
        sources=[Source(name=s["name"], url=s["url"]) for s in story.sources],
        reason=ranked.reason if ranked else None,
        image_url=next((s["image"] for s in story.sources if s.get("image")), None),
    )


def _prefs(p) -> PrefsOut:  # type: ignore[no-untyped-def]
    return PrefsOut(topics=p.topics, keywords=p.keywords, muted=p.muted,
                    digest_enabled=p.digest_enabled, digest_time=p.digest_time)


@router.get("/topics")
async def topics(_: CurrentUser = Depends(get_current_user)) -> list[dict[str, str]]:
    return [{"key": k, "label": v} for k, v in TOPICS.items()]


@router.get("/preferences", response_model=PrefsOut)
async def read_prefs(current: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> PrefsOut:
    prefs = await news.get_preferences(db, current.user.id)
    await db.commit()
    return _prefs(prefs)


@router.put("/preferences", response_model=PrefsOut)
async def update_prefs(body: PrefsIn, current: CurrentUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> PrefsOut:
    prefs = await news.get_preferences(db, current.user.id)
    for field, value in body.model_dump(exclude_unset=True).items():
        if value is not None:
            setattr(prefs, field, value)
    await db.commit()
    return _prefs(prefs)


@router.get("/feed", response_model=list[StoryOut])
async def feed(topic: str | None = Query(None), current: CurrentUser = Depends(get_current_user),
               db: AsyncSession = Depends(get_db)) -> list[StoryOut]:
    if topic is not None and topic not in TOPICS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown topic")
    now = utcnow()
    uid = current.user.id  # a failed refresh rolls back, which expires `current.user`
    await news.refresh_if_stale(db, now)
    rows = await news.ranked(db, uid, now, topic=topic, limit=60, latest=True)
    await db.commit()
    return [_story(s, r) for s, r in rows]


@router.get("/digest", response_model=DigestOut)
async def digest(current: CurrentUser = Depends(get_current_user),
                 db: AsyncSession = Depends(get_db)) -> DigestOut:
    found, stories = await news.todays_digest(db, current.user.id, utcnow())
    return DigestOut(date=found.digest_date.isoformat() if found else None,
                     stories=[_story(s) for s in stories])


@router.post("/refresh", dependencies=[Depends(user_rate_limit("news_refresh", 3, 600, 12))])
async def refresh(current: CurrentUser = Depends(get_current_user),
                  db: AsyncSession = Depends(get_db)) -> dict[str, int]:
    """Fetch feeds now, bypassing the scheduled refresh interval."""
    now = utcnow()
    updated = await news.refresh(db, now, force=True)
    return {"updated_stories": updated}
