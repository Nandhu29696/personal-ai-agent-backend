import uuid
from datetime import UTC, datetime, time, timedelta

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user, user_rate_limit
from app.core.config import get_settings
from app.core.database import get_db
from app.models import Profile, User
from app.models.base import utcnow
from app.news import pdf
from app.news import service as news
from app.news.feeds import TOPICS
from app.news.text import Ranked
from app.services.timeutil import zone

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


def _story(story: news.Story, ranked: Ranked | None = None) -> StoryOut:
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
    """The latest stories, fetched live (shared by everyone for a few minutes)."""
    rows = await news.ranked(db, current.user.id, utcnow(), topic=topic, limit=60,
                             latest_first=True)
    await db.commit()
    return [_story(s, r) for s, r in rows]


@router.post("/refresh", dependencies=[Depends(user_rate_limit("news_refresh", 3, 600, 12))])
async def refresh(_: CurrentUser = Depends(get_current_user)) -> dict[str, int]:
    """Fetch the feeds again now, instead of waiting for the few-minute cache."""
    return {"updated_stories": len(await news.latest(utcnow(), force=True))}


# ---------- download as PDF ----------

DOWNLOAD_TTL = timedelta(minutes=5)
DOWNLOAD_STORIES = 25


class DownloadLinkIn(BaseModel):
    topic: str | None = None

    @field_validator("topic")
    @classmethod
    def _known(cls, value: str | None) -> str | None:
        if value is not None and value not in TOPICS:
            raise ValueError("Unknown topic")
        return value


class DownloadLinkOut(BaseModel):
    url: str  # a path on this API, e.g. /api/v1/news/download?token=…
    expires_at: datetime


@router.post("/download-link", response_model=DownloadLinkOut,
             dependencies=[Depends(user_rate_limit("news_download", 10, 600))])
async def download_link(body: DownloadLinkIn,
                        current: CurrentUser = Depends(get_current_user)) -> DownloadLinkOut:
    """A link that opens the PDF in a browser (phones can't attach a sign-in to a download).
    It works for 5 minutes, for this person only, and only for the PDF."""
    s = get_settings()
    expires = datetime.now(UTC) + DOWNLOAD_TTL
    token = jwt.encode({"sub": str(current.user.id), "typ": "news_pdf", "topic": body.topic,
                        "exp": expires, "iat": datetime.now(UTC)},
                       s.jwt_signing_key, algorithm=s.jwt_algorithm)
    return DownloadLinkOut(url=f"/api/v1/news/download?token={token}", expires_at=expires)


def _ago(published: datetime, now: datetime) -> str:
    minutes = int((now - published).total_seconds() // 60)
    if minutes < 60:
        return f"{max(minutes, 1)} min ago"
    hours = minutes // 60
    return f"{hours} hour{'s' if hours != 1 else ''} ago"


@router.get("/download", include_in_schema=False)
async def download(token: str = Query(..., max_length=1000),
                   db: AsyncSession = Depends(get_db)) -> Response:
    """The latest stories for the person, as a PDF. No bearer token: the short-lived link
    from /download-link says who it is for."""
    s = get_settings()
    try:
        claims = jwt.decode(token, s.jwt_signing_key, algorithms=[s.jwt_algorithm],
                            options={"require": ["sub", "exp", "typ"]})
        if claims.get("typ") != "news_pdf":
            raise jwt.InvalidTokenError("wrong kind of token")
        user_id = uuid.UUID(claims["sub"])
    except (jwt.PyJWTError, ValueError) as exc:
        raise HTTPException(status.HTTP_410_GONE,
                            "This download link has expired. Download again from News.") from exc
    user = await db.get(User, user_id)
    if user is None or user.status != "active":
        raise HTTPException(status.HTTP_410_GONE, "This download link has expired.")
    topic = claims.get("topic") if claims.get("topic") in TOPICS else None
    now = utcnow()
    rows = await news.ranked(db, user_id, now, topic=topic, limit=DOWNLOAD_STORIES,
                             latest_first=True)
    profile = await db.get(Profile, user_id)
    local = now.astimezone(zone(profile.timezone if profile else None))
    await db.commit()
    entries = [pdf.Entry(
        title=story.title,
        meta=" · ".join(filter(None, [
            ", ".join(dict.fromkeys(src["name"] for src in story.sources)),
            _ago(story.published_at, now), r.reason])),
        summary=story.summary,
        links=[(src["name"], src["url"]) for src in story.sources[:3]],
    ) for story, r in rows]
    heading = f"News: {TOPICS[topic]}" if topic else "Your news"
    body = pdf.news_pdf(heading, f"{local:%A} {local.day} {local:%B %Y, %H:%M}",
                        entries, "Personal AI Agent · links open the original articles")
    filename = f"news-{local:%Y-%m-%d-%H%M}.pdf"
    return Response(body, media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="{filename}"',
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer"})
