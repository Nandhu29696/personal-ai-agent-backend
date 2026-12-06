"""News Agent runtime: fetch feeds, merge duplicate stories, summarise, rank and digest.

Feeds are fetched once for everyone (public data). Ranking and digests are per user.
Feed text is untrusted: it is cleaned to plain text, shown as-is, and only reaches the
model inside <article> tags. Every story keeps links to all of its sources.
"""

import asyncio
import hashlib
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import feedparser
import httpx
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import log
from app.models import JobRun, NewsDigest, NewsPreference, NewsStory, Profile, SavedPlace
from app.news.feeds import DEFAULT_TOPICS, FEEDS, Feed
from app.news.text import SAME_STORY, Ranked, clean, rank, similarity, tokens
from app.notifications.service import notify
from app.services import llm, usage
from app.services.timeutil import zone

transport: httpx.AsyncBaseTransport | None = None  # tests swap in a MockTransport
# The row that stops two workers refreshing at once. Not "news_refresh": that's the
# worker's status row for this job, which it updates while the refresh holds this lock.
JOB = "news_refresh_lock"
SUMMARY_SECONDS = 60  # AI summaries stop after this, inside the worker's time limit
DIGEST_SIZE = 6


@dataclass
class Item:
    source: str
    title: str
    url: str
    snippet: str
    published_at: datetime
    image: str | None = None


def _image(entry: dict) -> str | None:
    """The feed's own thumbnail for an entry (https only), if it has one."""
    candidates = [m.get("url") for m in entry.get("media_thumbnail") or []]
    candidates += [m.get("url") for m in entry.get("media_content") or []
                   if str(m.get("medium", "image")) == "image"
                   or str(m.get("type", "")).startswith("image/")]
    candidates += [e.get("href") for e in entry.get("enclosures") or []
                   if str(e.get("type", "")).startswith("image/")]
    return next((u for u in candidates if isinstance(u, str) and u.startswith("https://")
                 and len(u) <= 600), None)


async def _fetch(client: httpx.AsyncClient, feed: Feed, now: datetime) -> list[Item]:
    try:
        res = await client.get(feed.url, follow_redirects=True)
        res.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("news_feed_failed", source=feed.source, error=type(exc).__name__)
        return []
    parsed = feedparser.parse(res.content)
    items = []
    for entry in parsed.entries[:40]:
        title, url = clean(entry.get("title", ""), 300), entry.get("link", "")
        if not title or not url.startswith(("https://", "http://")):
            continue
        stamp = entry.get("published_parsed") or entry.get("updated_parsed")
        published = datetime(*stamp[:6], tzinfo=UTC) if stamp else now
        items.append(Item(feed.source, title, url, clean(entry.get("summary", "")),
                          min(published, now), _image(entry)))
    return items


class StorySummary(BaseModel):
    summary: str = Field(min_length=1, max_length=400)


async def _summarise(story: NewsStory, budget: list[int]) -> None:
    snippets = [s for s in story.sources if s.get("snippet")]
    if budget[0] > 0 and llm.is_configured("fast") and snippets:
        budget[0] -= 1
        try:
            out = await llm.complete_json(
                "fast",
                "You write neutral news summaries for a personal assistant. Using only the "
                "article snippets, write at most two short sentences on what happened. Don't "
                "add facts, opinions or links. " + llm.untrusted_rule("article"),
                "\n\n".join(llm.untrusted("article", f"{s['name']}: {story.title}\n{s['snippet']}",
                                          800) for s in snippets[:4]),
                StorySummary,
            )
            story.summary, story.summarized_by = out.summary, "llm"
            story.summary_source_count = len(story.sources)
            return
        except (llm.LLMError, llm.LLMNotConfigured):
            pass
    if story.summarized_by != "llm":
        best = max((s.get("snippet", "") for s in story.sources), key=len, default="")
        story.summary = best[:280] + ("…" if len(best) > 280 else "")
        story.summary_source_count = len(story.sources)


async def refresh(db: AsyncSession, now: datetime, force: bool = False,
                  summaries: bool = True) -> int:
    """Fetch every feed, merge into stories. Returns stories created or updated.

    `summaries=False` (a page waiting on it): no AI summaries, only the quick fallback ones;
    the worker's next run adds the AI ones."""
    s = get_settings()
    job = await db.scalar(select(JobRun).where(JobRun.name == JOB)
                          .with_for_update(skip_locked=True))
    if job is None:
        if await db.get(JobRun, JOB) is not None:
            return 0  # another worker is refreshing right now
        job = JobRun(name=JOB)
        db.add(job)
        await db.flush()
    if not force and job.last_run_at and job.last_run_at > now - timedelta(
            minutes=s.news_refresh_minutes):
        return 0

    cutoff = now - timedelta(hours=s.news_max_age_hours)
    recent = list((await db.scalars(
        select(NewsStory).where(NewsStory.published_at >= cutoff))).all())
    index = [(story, tokens(story.title)) for story in recent]
    known_urls = {src["url"] for story in recent for src in story.sources}

    sem = asyncio.Semaphore(6)
    headers = {"User-Agent": "PersonalAIAgentNews/0.1 (+personal news digest)"}
    async with httpx.AsyncClient(timeout=15, transport=transport, headers=headers,
                                 event_hooks=usage.http_hooks("news_feeds")) as client:
        async def one(topic: str, feed: Feed) -> tuple[str, list[Item]]:
            async with sem:
                return topic, await _fetch(client, feed, now)
        results = await asyncio.gather(*(one(t, f) for t, feeds in FEEDS.items() for f in feeds))

    changed: dict[uuid.UUID | str, NewsStory] = {}
    for topic, items in results:
        for item in items:
            if item.published_at < cutoff or item.url in known_urls:
                continue
            known_urls.add(item.url)
            source = {"name": item.source, "url": item.url, "snippet": item.snippet,
                      "published_at": item.published_at.isoformat()}
            if item.image:
                source["image"] = item.image
            item_tokens = tokens(item.title)
            best, best_score = None, 0.0
            for story, story_tokens in index:
                score = similarity(item_tokens, story_tokens)
                if score > best_score:
                    best, best_score = story, score
            if best is not None and best_score >= SAME_STORY:
                if item.source not in {src["name"] for src in best.sources}:
                    best.sources = [*best.sources, source]
                    best.published_at = max(best.published_at, item.published_at)
                    changed[best.id or best.cluster_key] = best
                continue
            story = NewsStory(
                cluster_key=hashlib.sha256(item.url.encode()).hexdigest(),
                title=item.title, topic=topic, sources=[source],
                published_at=item.published_at, summary="", summarized_by="fallback")
            db.add(story)
            index.append((story, item_tokens))
            changed[story.cluster_key] = story

    # Save the stories first, with quick summaries: a slow AI model must not lose them (or
    # make every tick fetch every feed again).
    stale = [story for story in changed.values()
             if story.summarized_by != "llm" or story.summary_source_count < len(story.sources)]
    for story in stale:
        await _summarise(story, [0])
    await db.execute(delete(NewsStory).where(NewsStory.published_at < now - 2 * (now - cutoff)))
    job.last_run_at = now
    await db.commit()

    # Then AI summaries, each saved as it's written, until the budget or the time runs out.
    budget = [s.news_llm_summaries_per_run if summaries else 0]
    stop_at = time.monotonic() + SUMMARY_SECONDS
    for story in stale:
        if budget[0] <= 0 or time.monotonic() > stop_at:
            break
        await _summarise(story, budget)
        await db.commit()
    return len(changed)


async def refresh_job(db: AsyncSession, now: datetime) -> int:
    return await refresh(db, now)


async def refresh_if_stale(db: AsyncSession, now: datetime) -> None:
    """Fetch now if the worker hasn't for a while (e.g. it isn't running), so the feed
    is never days old. Never raises: a stale feed is better than an error."""
    job = await db.get(JobRun, JOB)
    if job and job.last_run_at and job.last_run_at > now - timedelta(
            minutes=get_settings().news_refresh_minutes):
        return
    try:
        await refresh(db, now, summaries=False)  # a page is waiting: no AI summaries here
    except Exception:  # noqa: BLE001
        await db.rollback()
        log.exception("news_refresh_on_read_failed")


# ---------- per user ----------

async def get_preferences(db: AsyncSession, user_id: uuid.UUID) -> NewsPreference:
    prefs = await db.get(NewsPreference, user_id)
    if prefs is None:
        prefs = NewsPreference(user_id=user_id, topics=list(DEFAULT_TOPICS), keywords=[], muted=[])
        db.add(prefs)
        await db.flush()
    return prefs


async def ranked(db: AsyncSession, user_id: uuid.UUID, now: datetime, topic: str | None = None,
                 limit: int = 30, max_age: timedelta | None = None, latest: bool = False
                 ) -> list[tuple[NewsStory, Ranked]]:
    """Stories for one user. By default the best first (digest, brief); with `latest`, the
    newest first, and "For you" keeps only the user's topics or keyword and place matches."""
    prefs = await get_preferences(db, user_id)
    places = [(p.label, p.name.split(",")[0].strip()) for p in (await db.scalars(
        select(SavedPlace).where(SavedPlace.owner_user_id == user_id))).all()]
    age = max_age or timedelta(hours=get_settings().news_max_age_hours)
    q = select(NewsStory).where(NewsStory.published_at >= now - age)
    if topic:
        q = q.where(NewsStory.topic == topic)
    out = []
    for story in (await db.scalars(q)).all():
        r = rank(title=story.title, summary=story.summary, topic=story.topic,
                 source_count=len(story.sources), published_at=story.published_at, now=now,
                 topics=prefs.topics or DEFAULT_TOPICS, keywords=prefs.keywords or [],
                 muted=prefs.muted or [], places=places)
        if r is None:
            continue
        mine = story.topic in (prefs.topics or DEFAULT_TOPICS) or r.reason
        if latest and not topic and not mine:
            continue
        out.append((story, r))
    if latest:
        out.sort(key=lambda sr: sr[0].published_at, reverse=True)
    else:
        out.sort(key=lambda sr: (sr[1].score, sr[0].published_at), reverse=True)
    return out[:limit]


def _digest_text(stories: list[NewsStory]) -> str:
    lines = []
    for story in stories:
        names = ", ".join(dict.fromkeys(s["name"] for s in story.sources))
        lines.append(f"• {story.title} ({names})\n  {story.sources[0]['url']}")
    return "\n".join(lines)[:1900]


async def build_digest(db: AsyncSession, user_id: uuid.UUID, local_day: date,
                       now: datetime) -> NewsDigest | None:
    top = [s for s, _ in await ranked(db, user_id, now, limit=DIGEST_SIZE,
                                      max_age=timedelta(hours=24))]
    if not top:
        return None
    digest = NewsDigest(user_id=user_id, digest_date=local_day,
                        story_ids=[str(s.id) for s in top])
    try:
        async with db.begin_nested():
            db.add(digest)
    except IntegrityError:
        return None  # already sent today
    await notify(db, user_id, "news", f"Your news digest: {len(top)} stories",
                 _digest_text(top), now)
    return digest


async def digests_due(db: AsyncSession, now: datetime) -> int:
    """Worker job: send each user's digest once a day, at their chosen local time."""
    rows = (await db.execute(
        select(NewsPreference, Profile.timezone)
        .outerjoin(Profile, Profile.user_id == NewsPreference.user_id)
        .where(NewsPreference.digest_enabled.is_(True)))).all()
    sent = 0
    for prefs, tz_name in rows:
        user_id, digest_time = prefs.user_id, prefs.digest_time  # plain values
        local = now.astimezone(zone(tz_name))
        if local.time() < digest_time:
            continue
        waiting = _nothing_until.get(user_id)
        if waiting and waiting > now:
            continue  # nothing to send a moment ago; new stories come at most every few minutes
        try:
            async with db.begin_nested():
                exists = await db.scalar(select(NewsDigest.id).where(
                    NewsDigest.user_id == user_id, NewsDigest.digest_date == local.date()))
                if exists is not None:
                    continue
                if await build_digest(db, user_id, local.date(), now):
                    sent += 1
                    _nothing_until.pop(user_id, None)
                else:
                    _nothing_until[user_id] = now + NOTHING_RETRY
        except Exception as exc:  # noqa: BLE001 - one user's digest mustn't stop the others
            log.warning("news_digest_failed", user_id=str(user_id), error=type(exc).__name__)
    await db.commit()
    return sent


# After finding no stories for someone, wait this long before ranking for them again.
NOTHING_RETRY = timedelta(minutes=30)
_nothing_until: dict[uuid.UUID, datetime] = {}


async def todays_digest(db: AsyncSession, user_id: uuid.UUID,
                        now: datetime) -> tuple[NewsDigest | None, list[NewsStory]]:
    tz = (await db.get(Profile, user_id))
    local_day = now.astimezone(zone(tz.timezone if tz else None)).date()
    digest = await db.scalar(select(NewsDigest).where(
        NewsDigest.user_id == user_id, NewsDigest.digest_date == local_day))
    if digest is None:
        return None, []
    ids = [uuid.UUID(i) for i in digest.story_ids]
    by_id = {s.id: s for s in (await db.scalars(
        select(NewsStory).where(NewsStory.id.in_(ids)))).all()}
    return digest, [by_id[i] for i in ids if i in by_id]
