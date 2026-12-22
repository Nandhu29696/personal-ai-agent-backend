"""A failed model call says why, in words a user can act on."""
import httpx
import pytest

from app.services import llm


def _status_error(code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://example.test/chat/completions")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))


@pytest.mark.parametrize(("exc", "reason"), [
    (_status_error(429), "rate_limit"),
    (_status_error(503), "busy"),
    (_status_error(500), "busy"),
    (_status_error(401), "key"),
    (_status_error(403), "key"),
    (_status_error(400), "request"),
    (_status_error(404), "request"),
    (httpx.ReadTimeout("slow"), "timeout"),
    (httpx.ConnectError("no route"), "network"),
    (ValueError("bad json"), "format"),
])
def test_failures_are_told_apart(exc: Exception, reason: str) -> None:
    err = llm._failure(exc, None)
    assert err.reason == reason
    assert err.friendly != llm._FRIENDLY["failed"]
    assert "Model request failed" in str(err)


def test_the_status_is_kept_and_shown_to_admins_not_users() -> None:
    err = llm._failure(_status_error(429), None)
    assert err.status == 429
    assert "429" in str(err)
    assert "429" not in err.friendly


def test_an_unknown_failure_gets_the_general_message() -> None:
    assert llm._failure(RuntimeError("?"), None).friendly == llm._FRIENDLY["failed"]
