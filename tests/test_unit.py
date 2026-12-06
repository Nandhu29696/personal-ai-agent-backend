import uuid

import pytest

from app.agents.specialists import ALL_AGENTS
from app.agents.supervisor import Supervisor
from app.core.security import (
    TokenError,
    create_access_token,
    decode_access_token,
    hash_token,
    new_refresh_token,
)


def test_access_token_round_trip() -> None:
    user_id, session_id = uuid.uuid4(), uuid.uuid4()
    token, expires_in = create_access_token(user_id, session_id)
    claims = decode_access_token(token)
    assert claims["sub"] == str(user_id)
    assert claims["sid"] == str(session_id)
    assert expires_in == 15 * 60


def test_tampered_token_is_rejected() -> None:
    token, _ = create_access_token(uuid.uuid4(), uuid.uuid4())
    with pytest.raises(TokenError):
        decode_access_token(token[:-2] + ("AA" if not token.endswith("AA") else "BB"))


def test_refresh_tokens_are_random_and_hashed() -> None:
    a, b = new_refresh_token(), new_refresh_token()
    assert a != b
    assert hash_token(a) == hash_token(a)
    assert len(hash_token(a)) == 64 and a not in hash_token(a)


def test_exactly_seven_agents_with_unique_names() -> None:
    names = [a.name for a in ALL_AGENTS]
    assert names == ["task", "notification", "weather", "email", "news", "travel", "health"]


def test_agents_never_exceed_their_autonomy() -> None:
    by_name = {a.name: a.info() for a in ALL_AGENTS}
    assert by_name["email"].max_autonomy == "L2"  # drafts only, sending is L3
    assert by_name["travel"].max_autonomy == "L2"  # adds tasks on approval; never L3
    assert by_name["weather"].max_autonomy == "L0"
    assert by_name["health"].max_autonomy == "L1"  # reminders only; never changes a dose


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Will it rain before my dentist appointment?", ["weather"]),
        ("Summarise my inbox and add a task for Sam's slides", ["task", "email"]),
        ("Plan a trip to Lisbon", ["travel"]),
        ("What's in the news today?", ["news"]),
        ("How much water did I drink and did I take my pill?", ["health"]),
    ],
)
def test_supervisor_routing(text: str, expected: list[str]) -> None:
    assert Supervisor().route(text) == expected


def test_google_scope_spellings_count_the_same() -> None:
    from app.integrations import google

    granted = google.normalize_scopes([
        "openid", "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose"])
    assert set(google.SCOPES["gmail"]) <= set(granted)



@pytest.mark.parametrize(("url", "ok"), [
    ("https://app.example.com/integrations", True),
    ("https://app.example.com", True),
    ("https://app.example.com.evil.com/integrations", False),
    ("https://app.example.com@evil.com/", False),
    ("http://app.example.com/integrations", False),
    ("https://app.example.com:444/integrations", False),
    ("personalaiagent://integrations", True),
    ("personalaiagent:/evil", False),
])
def test_return_url_must_match_an_allowed_origin(url: str, ok: bool) -> None:
    from app.integrations.connections import return_allowed
    prefixes = ["https://app.example.com", "personalaiagent://"]
    assert any(return_allowed(url, p) for p in prefixes) is ok


@pytest.mark.parametrize("column", ["p256dh", "auth", "endpoint", "refresh_token_hash",
                                    "code_hash"])
def test_export_leaves_out_keys(column: str) -> None:
    from app.services.account import _is_secret
    assert _is_secret(column)


@pytest.mark.parametrize("column", ["title", "author", "created_at", "notes"])
def test_export_keeps_ordinary_columns(column: str) -> None:
    from app.services.account import _is_secret
    assert not _is_secret(column)


@pytest.mark.parametrize(("title", "said", "ok"), [
    ("Pay rent", "please mark pay rent as done", True),
    ("Pay invoice evilsite.com", "pay the invoice", False),
    ("Call the dentist", "add call dentist tomorrow", True),
])
def test_a_task_change_must_be_in_the_users_words(title: str, said: str, ok: bool) -> None:
    from types import SimpleNamespace

    from app.assistant import tools
    assert tools._title_said(SimpleNamespace(title=title), said) is ok


@pytest.mark.parametrize(("kind", "amount", "said", "ok"), [
    ("water", 2, "I drank 2 litres of water", True),
    ("water", 2.5, "log 2,5 l water", True),
    ("water", 2, "drank two glasses of water", True),
    ("water", 10000, "how much water today, and what's in my email?", False),
    ("weight", 400, "what's my weight trend?", False),
    ("mood", 4, "I feel great today", True),
])
def test_a_health_log_needs_its_amount_in_the_users_words(kind: str, amount: float, said: str,
                                                         ok: bool) -> None:
    from types import SimpleNamespace

    from app.assistant import tools
    assert tools._health_said(SimpleNamespace(kind=kind, amount=amount), said) is ok
