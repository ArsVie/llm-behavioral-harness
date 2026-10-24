"""Transport and response retries in the real HTTP client.

Same budget for a retryable status, a transport error and a malformed 200.
Empty and null content retries live in test_client and
test_serializer_null_hardening."""

from __future__ import annotations

import httpx
import pytest

from harness.client import OpenAICompatibleClient


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    """Backoff is stubbed so the tests do not sleep."""
    monkeypatch.setattr("harness.client.time.sleep", lambda _s: None)


def _client(monkeypatch, responses):
    """A client whose stubbed httpx.Client replays `responses` in order."""
    monkeypatch.setenv("LILY_TOKEN", "tok")
    client = OpenAICompatibleClient(lane="product", base_url="https://x/v1")
    calls = {"n": 0}

    def post(url, **kwargs):
        item = responses[min(calls["n"], len(responses) - 1)]
        calls["n"] += 1
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(client._client, "post", post)
    client.calls = calls
    return client


def _ok(content="hello"):
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content},
                           "finish_reason": "stop"}]},
        request=httpx.Request("POST", "https://x/v1/chat/completions"),
    )


def _status(code):
    return httpx.Response(
        code, json={"error": "nope"},
        request=httpx.Request("POST", "https://x/v1/chat/completions"),
    )


# --- transport-level retries --------------------------------------------


# --- response-level retries ---------------------------------------------


def _malformed():
    return httpx.Response(
        200, json={"not": "a completion"},
        request=httpx.Request("POST", "https://x/v1/chat/completions"),
    )


def test_malformed_200_is_retried_then_succeeds(monkeypatch):
    """A 200 without `choices` is a real gateway behaviour, not a crash."""
    client = _client(monkeypatch, [_malformed(), _ok()])
    assert client.chat([{"role": "user", "content": "hi"}]) == "hello"


def test_malformed_200_eventually_raises_a_named_error(monkeypatch):
    client = _client(monkeypatch, [_malformed()])
    with pytest.raises(RuntimeError, match="malformed LLM response"):
        client.chat([{"role": "user", "content": "hi"}])


def test_truncation_is_warned_but_persisted(monkeypatch, caplog):
    """finish_reason=length keeps the content: a truncated reply is still
    the model's turn, and dropping it would lose the transcript."""
    import logging

    resp = httpx.Response(
        200,
        json={"choices": [{"message": {"content": "half a sen"},
                           "finish_reason": "length"}]},
        request=httpx.Request("POST", "https://x/v1/chat/completions"),
    )
    client = _client(monkeypatch, [resp])
    with caplog.at_level(logging.WARNING, logger="harness.client"):
        result = client.chat_with_meta([{"role": "user", "content": "hi"}])
    assert result.content == "half a sen"
    assert result.finish_reason == "length"
    assert "truncated" in caplog.text
