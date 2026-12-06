"""Climate watch: at most one heads-up a day about major climate news.

It reads the News Agent's latest stories (the same short-lived cache, no model calls) and
picks the most relevant climate story from the last day: a heatwave, flood, wildfire,
record temperatures, a global-warming report. A story that names the user's own place or
country comes first and is marked "Near you". Turned on by default for anyone with a saved
weather place; it can be switched off on the Weather page.
"""

import re
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import Row, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import log
from app.models import ClimateWatch, SavedPlace
from app.news import service as news_service
from app.news.service import Story
from app.notifications.service import notify
from app.services.timeutil import user_zone

WINDOW = timedelta(hours=24)
WATCH_PAGE = 200  # watches locked and handled per commit
# Strong words name an event or a finding; weak ones only count in the climate topic.
STRONG = re.compile(
    r"\b(heat ?waves?|wildfires?|bushfires?|forest fires?|floods?|flooding|flash floods?|"
    r"droughts?|cyclones?|hurricanes?|typhoons?|cloudbursts?|landslides?|monsoon|"
    r"hottest|record (?:heat|temperatures?|high|low|rainfall)|global warming|climate (?:crisis|"
    r"change|emergency)|el ni[nñ]o|la ni[nñ]a|sea[- ]level|glaciers?|ice sheets?|"
    r"coral bleaching|smog|air pollution|extreme weather|cold wave|blizzards?)\b", re.I)
WEAK = re.compile(r"\b(climate|emissions?|carbon|warming|weather|environment\w*)\b", re.I)
TOPICS = ("climate", "science", "world", "top")


def _place_words(place: SavedPlace) -> list[str]:
    """City, region and country from "Leeds, England, United Kingdom"."""
    return [p.strip() for p in place.name.split(",") if len(p.strip()) >= 3][:3]


def score(story: Story, words: list[str]) -> tuple[int, bool]:
    """How relevant a story is (0 = not a climate story), and whether it names the place."""
    text = f"{story.title} {story.summary or ''}"
    strong = len(STRONG.findall(text))
    if not strong and not (story.topic == "climate" and WEAK.search(story.title)):
        return 0, False
    near = any(re.search(rf"\b{re.escape(w)}\b", text, re.I) for w in words)
    points = strong * 3 + (2 if story.topic == "climate" else 0) + len(story.sources)
    return points + (10 if near else 0), near


async def pick(db: AsyncSession, place: SavedPlace, now: datetime,
               skip: uuid.UUID | None = None) -> tuple[Story, bool] | None:
    del db  # stories come from the news cache, not the database
    stories = [s for s in await news_service.latest(now, summaries=False)
               if s.published_at >= now - WINDOW and s.topic in TOPICS]
    words = _place_words(place)
    best: tuple[int, Story, bool] | None = None
    for story in stories:
        if story.id == skip:
            continue
        points, near = score(story, words)
        if points and (best is None or points > best[0]):
            best = (points, story, near)
    return (best[1], best[2]) if best else None


async def get_watch(db: AsyncSession, user_id: uuid.UUID) -> ClimateWatch:
    watch = await db.get(ClimateWatch, user_id)
    if watch is None:
        watch = ClimateWatch(user_id=user_id, enabled=True)
        db.add(watch)
        await db.flush()
    return watch


async def watch_due(db: AsyncSession, now: datetime) -> int:
    """Worker job: one climate heads-up a day for each user with a saved place.

    Every such user gets a ClimateWatch row first, so the rows can be claimed (FOR UPDATE
    SKIP LOCKED: two workers never send the same one) and taken least-recently-sent first
    (nobody is starved: every row is looked at, a page at a time).
    """
    missing = (await db.scalars(
        select(SavedPlace.owner_user_id).where(SavedPlace.is_primary.is_(True))
        .outerjoin(ClimateWatch, ClimateWatch.user_id == SavedPlace.owner_user_id)
        .where(ClimateWatch.user_id.is_(None)).limit(500))).all()
    if missing:
        await db.execute(pg_insert(ClimateWatch)
                         .values([{"user_id": u, "enabled": True} for u in set(missing)])
                         .on_conflict_do_nothing())
        await db.commit()
    sent = 0
    after: uuid.UUID | None = None
    # Every enabled watch, a page at a time. Taking only the first 200 (oldest sent first)
    # let rows that weren't due yet (before 8am there) hold the front, starving the rest.
    while True:
        page = (select(ClimateWatch, SavedPlace)
                .join(SavedPlace, (SavedPlace.owner_user_id == ClimateWatch.user_id)
                      & SavedPlace.is_primary.is_(True))
                .where(ClimateWatch.enabled.is_(True),
                       ClimateWatch.last_sent_on.is_(None)
                       | (ClimateWatch.last_sent_on < (now + timedelta(days=1)).date())))
        if after is not None:
            page = page.where(ClimateWatch.user_id > after)
        rows = (await db.execute(page.order_by(ClimateWatch.user_id).limit(WATCH_PAGE)
                                 .with_for_update(of=ClimateWatch, skip_locked=True))).all()
        if not rows:
            break
        after = rows[-1][0].user_id
        sent += await _send_page(db, rows, now)
        await db.commit()
    return sent


async def _send_page(db: AsyncSession, rows: Sequence[Row[tuple[ClimateWatch, SavedPlace]]],
                     now: datetime) -> int:
    sent = 0
    for watch, place in rows:
        try:
            async with db.begin_nested():  # one user's failure leaves the others' sends
                tz = await user_zone(db, place.owner_user_id)
                local = now.astimezone(tz)
                # Once a day, and not before 8am so it doesn't land overnight.
                if watch.last_sent_on == local.date() or local.hour < 8:
                    continue
                found = await pick(db, place, now, skip=watch.last_story_id)
                if found is None:
                    continue
                story, near = found
                title = ("Near you: " if near else "Climate watch: ") + story.title
                body = (story.summary or "")[:240] or "Tap to read the story."
                # Tapping it opens the article itself; News is the fallback.
                source = (story.sources or [{}])[0].get("url") or ""
                link = source if source.startswith("https://") else "/news"
                await notify(db, place.owner_user_id, "weather", title[:200], body, now,
                             link=link)
                watch.last_sent_on, watch.last_story_id = local.date(), story.id
                sent += 1
        except Exception:  # noqa: BLE001 - one user must not stop the others
            log.exception("climate_watch_failed")
    return sent
