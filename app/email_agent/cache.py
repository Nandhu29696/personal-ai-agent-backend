"""Mail shown in the app is fetched from Gmail or Outlook and kept here, in this process's
memory, for a few minutes. Nothing about the messages is written to the database.

Memory only: a restart empties it, and the next page load fetches again. Disconnecting a
mailbox purges it at once.
"""

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

MAX_BOXES = 500  # mailboxes held at once; the oldest fetch goes first
MAX_INSIGHTS = 2000
INSIGHT_TTL = 3600.0  # seconds a thread summary is reused


@dataclass
class Item:
    """One message as listed: headers and a snippet, never the body. Same field names the
    API and the assistant tools have always used."""

    gmail_id: str  # the provider's message id (Gmail or Outlook)
    thread_id: str
    from_name: str | None
    from_addr: str | None
    subject: str
    snippet: str
    received_at: datetime
    label_ids: list[str]
    category: str
    is_unread: bool
    connection_id: uuid.UUID
    source: str  # gmail | outlook


@dataclass
class Box:
    items: list[Item]
    days: int
    fetched_at: datetime
    taken: float = field(default_factory=time.monotonic)


@dataclass
class Insight:
    """A thread summary from the AI model. Derived from the thread, so also memory only."""

    thread_id: str
    message_count: int
    summary: list[str]
    action_items: list[dict[str, Any]]
    needs_reply: bool
    generated_by: str
    connection_id: uuid.UUID
    taken: float = field(default_factory=time.monotonic)


_boxes: dict[uuid.UUID, Box] = {}
_errors: dict[uuid.UUID, str] = {}
_insights: dict[tuple[uuid.UUID, str], Insight] = {}


def box(connection_id: uuid.UUID, days: int, max_age: float) -> Box | None:
    """The cached mailbox, if fetched within `max_age` seconds for this many days."""
    held = _boxes.get(connection_id)
    if held is None or held.days != days or time.monotonic() - held.taken > max_age:
        return None
    return held


def stale(connection_id: uuid.UUID) -> Box | None:
    """Whatever was fetched last, however old: shown when the provider can't be reached."""
    return _boxes.get(connection_id)


def put(connection_id: uuid.UUID, items: list[Item], days: int, fetched_at: datetime) -> Box:
    if len(_boxes) >= MAX_BOXES and connection_id not in _boxes:
        oldest = min(_boxes, key=lambda k: _boxes[k].taken)
        del _boxes[oldest]
    _boxes[connection_id] = held = Box(items, days, fetched_at)
    _errors.pop(connection_id, None)
    return held


def error(connection_id: uuid.UUID) -> str | None:
    return _errors.get(connection_id)


def set_error(connection_id: uuid.UUID, message: str) -> None:
    _errors[connection_id] = message


def thread_in_cache(connection_id: uuid.UUID, thread_id: str) -> bool:
    held = _boxes.get(connection_id)
    return bool(held and any(i.thread_id == thread_id for i in held.items))


def insight(user_id: uuid.UUID, thread_id: str) -> Insight | None:
    held = _insights.get((user_id, thread_id))
    if held is None:
        return None
    if time.monotonic() - held.taken > INSIGHT_TTL:
        del _insights[(user_id, thread_id)]
        return None
    return held


def put_insight(user_id: uuid.UUID, value: Insight) -> Insight:
    if len(_insights) >= MAX_INSIGHTS:
        oldest = min(_insights, key=lambda k: _insights[k].taken)
        del _insights[oldest]
    _insights[(user_id, value.thread_id)] = value
    return value


def forget_connection(connection_id: uuid.UUID) -> None:
    """A mailbox was disconnected or reconnected: drop everything fetched from it."""
    _boxes.pop(connection_id, None)
    _errors.pop(connection_id, None)
    for key in [k for k, v in _insights.items() if v.connection_id == connection_id]:
        del _insights[key]


def forget_user(user_id: uuid.UUID) -> None:
    for key in [k for k in _insights if k[0] == user_id]:
        del _insights[key]


def clear() -> None:
    _boxes.clear()
    _errors.clear()
    _insights.clear()
