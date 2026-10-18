"""A forced ``tool_choice`` that a backend refuses is re-asked unforced.

Measured 2026-10-17: ``required`` was accepted on 42 of 45 replayed pop-up
calls and refused on 3 with HTTP 400 "Thinking mode does not support this
tool_choice" — the same three bodies accepted minutes earlier, so the refusal
belongs to the backend that took the request, not to the request itself. The
client drops the field and re-asks, so the leg survives; a 400 for anything
else keeps the behaviour ``test_client_retries`` pins (retried the full budget,
then raised).
"""

from __future__ import annotations

import json

import httpx
import pytest

from harness.client import OpenAICompatibleClient

REFUSAL = {
    "error": {
        "param": None,
        "type": "invalid_request_error",
        "code": "invalid_request_error",
        "message": "Upstream request failed: [invalid_request_error] Thinking "
                   "mode does not support this tool_choice (request id 1234)",
    }
}

TOOLS = [{"type": "function", "function": {"name": "t", "parameters": {}}}]


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    """Backoff is stubbed so the tests do not sleep."""
    monkeypatch.setattr("harness.client.time.sleep", lambda _s: None)


def _client(monkeypatch, responses):
    monkeypatch.setenv("LILY_TOKEN", "tok")
    client = OpenAICompatibleClient(lane="product", base_url="https://x/v1")
    seen: list[dict] = []

    def post(url, **kwargs):
        # A deep copy: ``_post`` mutates its payload in place (it drops a
        # refused ``tool_choice``), so holding the reference would show every
        # request as the last one.
        seen.append(json.loads(json.dumps(kwargs.get("json") or {})))
        item = responses[min(len(seen) - 1, len(responses) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(client._client, "post", post)
    client.seen = seen
    return client


def _refusal():
    return httpx.Response(400, json=REFUSAL,
                          request=httpx.Request("POST", "https://x/v1/chat/completions"))


def _bad_request(message="bad messages"):
    return httpx.Response(400, json={"error": {"message": message}},
                          request=httpx.Request("POST", "https://x/v1/chat/completions"))


def _ok(content="hello"):
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
        request=httpx.Request("POST", "https://x/v1/chat/completions"),
    )


def test_refused_forced_choice_is_reasked_without_the_field(monkeypatch):
    client = _client(monkeypatch, [_refusal(), _ok("done")])
    reply = client.chat_with_meta(
        [{"role": "user", "content": "q"}], tools=TOOLS, tool_choice="required",
    )
    assert reply.content == "done", "the leg survives the refusal"
    assert len(client.seen) == 2, "the refusal must cost exactly one extra request"
    assert client.seen[0]["tool_choice"] == "required"
    assert "tool_choice" not in client.seen[1], "the re-ask drops the forced choice"


def test_only_the_field_goes(monkeypatch):
    """A fallback that also dropped tools or messages would lose the call."""
    client = _client(monkeypatch, [_refusal(), _ok()])
    client.chat_with_meta([{"role": "user", "content": "q"}], tools=TOOLS,
                          tool_choice="required", temperature=0.3)
    first, second = client.seen
    assert second["tools"] == first["tools"] == TOOLS
    assert second["temperature"] == first["temperature"] == 0.3
    assert second["messages"] == first["messages"]


def test_the_forced_choice_is_taken_off_exactly_once(monkeypatch):
    """Even a backend that refuses everything is only re-asked unforced once."""
    client = _client(monkeypatch, [_refusal()])
    with pytest.raises(httpx.HTTPStatusError):
        client.chat_with_meta([{"role": "user", "content": "q"}], tools=TOOLS,
                              tool_choice="required")
    chosen = [("tool_choice" in p) for p in client.seen]
    assert chosen[0] is True and not any(chosen[1:]), (
        "the field comes off after the first refusal and never returns; the "
        "remaining attempts are the budget test_client_retries already pins"
    )


def test_a_refusal_without_the_field_is_not_a_fallback_case(monkeypatch):
    """Nothing was forced, so the refusal is just a 400."""
    client = _client(monkeypatch, [_refusal()])
    with pytest.raises(httpx.HTTPStatusError):
        client.chat_with_meta([{"role": "user", "content": "q"}], tools=TOOLS)
    assert len(client.seen) == 7, "the pinned budget: 1 + max_retries(6)"
    assert all("tool_choice" not in p for p in client.seen)


def test_an_unrelated_400_is_untouched(monkeypatch):
    """A 400 that is not about the forced choice must not silently drop it."""
    client = _client(monkeypatch, [_bad_request()])
    with pytest.raises(httpx.HTTPStatusError):
        client.chat_with_meta([{"role": "user", "content": "q"}], tools=TOOLS,
                              tool_choice="required")
    assert all(p.get("tool_choice") == "required" for p in client.seen), (
        "only the refusal sentence triggers the fallback"
    )
