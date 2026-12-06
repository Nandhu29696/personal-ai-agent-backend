"""News Agent runtime: fetch feeds live, merge duplicate stories, summarise, rank and digest.

News isn't stored. The feeds are fetched when someone asks (the News page, the assistant,
the morning brief, the daily digest) and kept in memory for a few minutes, so everyone
reading at the same time shares one fetch. Ranking is per user. Feed text is untrusted: it
is cleaned to plain text, shown as-is, and only reaches the model inside <article> tags.
Every story keeps links to all of its sources.
"""

import asyncio
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import feedparser
import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import log
from app.models import NewsDigest, NewsPreference, Profile, SavedPlace
from app.news.feeds import DEFAULT_TOPICS, FEEDS, Feed
from app.news.text import SAME_STORY, Ranked, clean, rank, similarity, tokens
from app.notifications.service import notify
from app.services import llm, usage
from app.services.timeutil import zone

transport: httpx.AsyncBaseTransport | None = None  # tests swap in a MockTransport
DIGEST_SIZE = 6
FAILED_RETRY = 60.0  # seconds before trying again after every feed failed
SUMMARY_SECONDS = 60  # a round of AI summaries stops after this
MAX_REMEMBERED_SUMMARIES = 500


@dataclass
class Item:
    source: str
    title: str
    url: str
    snippet: str
    published_at: datetime
    image: str | None = None


@dataclass
class Story:
    """One story, possibly reported by several outlets. Lives only in memory."""

    id: uuid.UUID  # the same story keeps its id across fetches (from its first link)
    title: str
    topic: str
    # [{"name": "BBC News", "url": "...", "snippet": "...", "published_at": "...", "image"?}]
    sources: list[dict[str, Any]]
    published_at: datetime
    summary: str = ""
    summarized_by: str = "fallback"  # llm | fallback
    summary_source_count: int = 0
    _tokens: set[str] = field(default_factory=set, repr=False)


def story_id(url: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, url)


# ---------- the shared, short-lived cache ----------

_stories: list[Story] = []
_fresh_until = 0.0  # time.monotonic()
_lock = asyncio.Lock()
# AI summaries outlive a cache round, so a story isn't summarised again every few minutes:
# id -> (number of sources summarised, summary).
_summaries: OrderedDict[uuid.UUID, tuple[int, str]] = OrderedDict()
_background: set[asyncio.Task[None]] = set()


def reset() -> None:
    """Forget everything (tests, and nothing else)."""
    global _stories, _fresh_until  # noqa: PLW0603
    _stories, _fresh_until = [], 0.0
    _summaries.clear()


def seed(stories: list[Story]) -> None:
    """Add stories to the cache as if just fetched (tests)."""
    global _stories, _fresh_until  # noqa: PLW0603
    _stories = [*_stories, *stories]
    _fresh_until = time.monotonic() + get_settings().news_refresh_minutes * 60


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


async def _fetch(client: httpx.AsyncClient, feed: Feed, now: datetime) -> list[Item] | None:
    """A feed's items, or None if it couldn't be read."""
    try:
        res = await client.get(feed.url, follow_redirects=True)
        res.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("news_feed_failed", source=feed.source, error=type(exc).__name__)
        return None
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


def _quick_summary(story: Story) -> None:
    """The model's summary if one was written for these sources, else the best snippet."""
    known = _summaries.get(story.id)
    if known and known[0] >= len(story.sources):
        story.summary, story.summarized_by = known[1], "llm"
        story.summary_source_count = known[0]
        return
    best = max((s.get("snippet", "") for s in story.sources), key=len, default="")
    story.summary = best[:280] + ("…" if len(best) > 280 else "")
    story.summarized_by, story.summary_source_count = "fallback", len(story.sources)


def _merge(results: list[tuple[str, list[Item]]], cutoff: datetime) -> list[Story]:
    stories: list[Story] = []
    seen_urls: set[str] = set()
    for topic, items in results:
        for item in items:
            if item.published_at < cutoff or item.url in seen_urls:
                continue
            seen_urls.add(item.url)
            source: dict[str, Any] = {"name": item.source, "url": item.url,
                                      "snippet": item.snippet,
                                      "published_at": item.published_at.isoformat()}
            if item.image:
                source["image"] = item.image
            item_tokens = tokens(item.title)
            best, best_score = None, 0.0
            for story in stories:
                score = similarity(item_tokens, story._tokens)
                if score > best_score:
                    best, best_score = story, score
            if best is not None and best_score >= SAME_STORY:
                if item.source not in {src["name"] for src in best.sources}:
                    best.sources.append(source)
                    best.published_at = max(best.published_at, item.published_at)
                continue
            stories.append(Story(id=story_id(item.url), title=item.title, topic=topic,
                                 sources=[source], published_at=item.published_at,
                                 _tokens=item_tokens))
    for story in stories:
        _quick_summary(story)
    return stories


async def _fetch_all(now: datetime) -> tuple[list[Story], bool]:
    """Every feed, merged into stories, and whether any feed answered."""
    cutoff = now - timedelta(hours=get_settings().news_max_age_hours)
    sem = asyncio.Semaphore(6)
    headers = {"User-Agent": "PersonalAIAgentNews/0.1 (+personal news digest)"}
    async with httpx.AsyncClient(timeout=15, transport=transport, headers=headers,
                                 event_hooks=usage.http_hooks("news_feeds")) as client:
        async def one(topic: str, feed: Feed) -> tuple[str, list[Item] | None]:
            async with sem:
                return topic, await _fetch(client, feed, now)
        results = await asyncio.gather(*(one(t, f) for t, feeds in FEEDS.items() for f in feeds))
    answered = [(topic, items) for topic, items in results if items is not None]
    return _merge(answered, cutoff), bool(answered)


async def latest(now: datetime, force: bool = False, summaries: bool = True) -> list[Story]:
    """The current stories: from the cache while it's fresh, else fetched now. If every
    feed fails, the last stories stay (a stale list beats an empty page) and the next try
    comes a minute later.

    `summaries`: afterwards, write AI summaries in the background for the next reader."""
    global _stories, _fresh_until  # noqa: PLW0603
    if not force and time.monotonic() < _fresh_until:
        return _stories
    async with _lock:
        if not force and time.monotonic() < _fresh_until:
            return _stories  # someone else fetched while this one waited
        stories, answered = await _fetch_all(now)
        if answered:
            _stories = stories
            _fresh_until = time.monotonic() + get_settings().news_refresh_minutes * 60
        else:
            _fresh_until = time.monotonic() + FAILED_RETRY
        if answered and summaries:
            _summarise_later(stories)
    return _stories


class StorySummary(BaseModel):
    summary: str = Field(min_length=1, max_length=400)


async def summarise(story: Story) -> bool:
    """Ask the model for a short neutral summary. False if it couldn't."""
    snippets = [s for s in story.sources if s.get("snippet")]
    if not snippets or not llm.is_configured("fast"):
        return False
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
    except (llm.LLMError, llm.LLMNotConfigured):
        return False
    story.summary, story.summarized_by = out.summary, "llm"
    story.summary_source_count = len(story.sources)
    _summaries[story.id] = (len(story.sources), out.summary)
    _summaries.move_to_end(story.id)
    while len(_summaries) > MAX_REMEMBERED_SUMMARIES:
        _summaries.popitem(last=False)
    return True


async def summarise_some(stories: list[Story]) -> int:
    """AI summaries for the newest stories that lack one, within a budget and a time limit."""
    budget = get_settings().news_llm_summaries_per_run
    stop_at = time.monotonic() + SUMMARY_SECONDS
    todo = sorted((s for s in stories if s.summarized_by != "llm"
                   or s.summary_source_count < len(s.sources)),
                  key=lambda s: s.published_at, reverse=True)
    done = 0
    for story in todo[:budget]:
        if time.monotonic() > stop_at:
            break
        try:
            done += await asyncio.wait_for(summarise(story), max(1.0, stop_at - time.monotonic()))
        except TimeoutError:
            break
    return done


def _summarise_later(stories: list[Story]) -> None:
    if not llm.is_configured("fast"):
        return

    async def run() -> None:
        try:
            await summarise_some(stories)
        except Exception:  # noqa: BLE001 - summaries are a nice-to-have
            log.exception("news_summaries_failed")

    task = asyncio.get_running_loop().create_task(run())
    _background.add(task)
    task.add_done_callback(_background.discard)


# ---------- per user ----------

async def get_preferences(db: AsyncSession, user_id: uuid.UUID) -> NewsPreference:
    prefs = await db.get(NewsPreference, user_id)
    if prefs is None:
        prefs = NewsPreference(user_id=user_id, topics=list(DEFAULT_TOPICS), keywords=[], muted=[])
        db.add(prefs)
        await db.flush()
    return prefs


async def ranked(db: AsyncSession, user_id: uuid.UUID, now: datetime, topic: str | None = None,
                 limit: int = 30, max_age: timedelta | None = None, latest_first: bool = False,
                 summaries: bool = True) -> list[tuple[Story, Ranked]]:
    """Stories for one user. By default the best first (digest, brief); with `latest_first`,
    the newest first, and "For you" keeps only the user's topics or keyword and place
    matches."""
    prefs = await get_preferences(db, user_id)
    places = [(p.label, p.name.split(",")[0].strip()) for p in (await db.scalars(
        select(SavedPlace).where(SavedPlace.owner_user_id == user_id))).all()]
    age = max_age or timedelta(hours=get_settings().news_max_age_hours)
    out = []
    for story in await latest(now, summaries=summaries):
        if story.published_at < now - age or (topic and story.topic != topic):
            continue
        r = rank(title=story.title, summary=story.summary, topic=story.topic,
                 source_count=len(story.sources), published_at=story.published_at, now=now,
                 topics=prefs.topics or DEFAULT_TOPICS, keywords=prefs.keywords or [],
                 muted=prefs.muted or [], places=places)
        if r is None:
            continue
        mine = story.topic in (prefs.topics or DEFAULT_TOPICS) or r.reason
        if latest_first and not topic and not mine:
            continue
        out.append((story, r))
    if latest_first:
        out.sort(key=lambda sr: sr[0].published_at, reverse=True)
    else:
        out.sort(key=lambda sr: (sr[1].score, sr[0].published_at), reverse=True)
    return out[:limit]


def _digest_text(stories: list[Story]) -> str:
    lines = []
    for story in stories:
        names = ", ".join(dict.fromkeys(s["name"] for s in story.sources))
        lines.append(f"• {story.title} ({names})\n  {story.sources[0]['url']}")
    return "\n".join(lines)[:1900]


async def build_digest(db: AsyncSession, user_id: uuid.UUID, local_day: date,
                       now: datetime) -> NewsDigest | None:
    top = [s for s, _ in await ranked(db, user_id, now, limit=DIGEST_SIZE,
                                      max_age=timedelta(hours=24), summaries=False)]
    if not top:
        return None
    # Only that it was sent today: the stories themselves go out in the alert, not stored.
    digest = NewsDigest(user_id=user_id, digest_date=local_day)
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
