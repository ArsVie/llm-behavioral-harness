"""A 400 demanding the thinking-mode reasoning echo is re-asked thinking-off.

Measured 2026-10-18 on the go lane: from ~21:00 CST the endpoint refused every
decide leg whose context ends on her last reply with HTTP 400 "The
``reasoning_content`` in the thinking mode must be passed back to the API" — the
harness never stores a reasoning echo for her turns. Replayed ablations of the
same body: ``medium``/``low``/``minimal`` and an OMITTED field all refused (the
endpoint is thinking-by-default), while an explicit ``"none"`` was accepted with
its tool call intact. The client therefore neutralizes the field and re-asks, so
the leg survives; the forced ``tool_choice`` stays on the request, and a 400 for
anything else keeps the retry budget ``test_forced_tool_choice`` pins.
"""

from __future__ import annotations

import json

import httpx
import pytest

from harness.client import OpenAICompatibleClient

ECHO_REFUSAL = {
    "error": {
        "param": None,
        "type": "invalid_request_error",
        "code": "invalid_request_error",
        "message": "Upstream request failed: [invalid_request_error] The "
                   "`reasoning_content` in the thinking mode must be passed "
                   "back to the API. (request_id: c9fd5d44)",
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
        # A deep copy: ``_post`` mutates its payload in place (it neutralizes
        # the effort), so holding the reference would show every request as the
        # last one.
        seen.append(json.loads(json.dumps(kwargs.get("json") or {})))
        item = responses[min(len(seen) - 1, len(responses) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(client._client, "post", post)
    client.seen = seen
    return client


def _refusal():
    return httpx.Response(400, json=ECHO_REFUSAL,
                          request=httpx.Request("POST", "https://x/v1/chat/completions"))


def _bad_request(message):
    return httpx.Response(400, json={"error": {"message": message}},
                          request=httpx.Request("POST", "https://x/v1/chat/completions"))


def _ok(content="hello"):
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
        request=httpx.Request("POST", "https://x/v1/chat/completions"),
    )


def test_echo_refusal_is_reasked_thinking_off(monkeypatch):
    client = _client(monkeypatch, [_refusal(), _ok("done")])
    reply = client.chat_with_meta(
        [{"role": "user", "content": "q"}], tools=TOOLS,
        tool_choice="required", reasoning_effort="medium",
    )
    assert reply.content == "done", "the leg survives the refusal"
    assert len(client.seen) == 2, "the refusal must cost exactly one extra request"
    assert client.seen[0]["reasoning_effort"] == "medium"
    assert client.seen[1]["reasoning_effort"] == "none", "the re-ask drops thinking"
    assert client.seen[1]["tool_choice"] == "required", (
        "the forced call is the ruling (FORCED_DECISION_TOOL_CHOICE) and this "
        "refusal is not about it"
    )


def test_only_the_effort_goes(monkeypatch):
    """A fallback that also dropped tools or messages would lose the call."""
    client = _client(monkeypatch, [_refusal(), _ok()])
    client.chat_with_meta([{"role": "user", "content": "q"}], tools=TOOLS,
                          tool_choice="required", reasoning_effort="medium",
                          temperature=0.3)
    first, second = client.seen
    assert second["tools"] == first["tools"] == TOOLS
    assert second["temperature"] == first["temperature"] == 0.3
    assert second["messages"] == first["messages"]


def test_the_effort_is_taken_down_exactly_once(monkeypatch):
    """Even a backend that refuses everything is only re-asked thinking-off once."""
    client = _client(monkeypatch, [_refusal()])
    with pytest.raises(httpx.HTTPStatusError):
        client.chat_with_meta([{"role": "user", "content": "q"}], tools=TOOLS,
                              tool_choice="required", reasoning_effort="medium")
    efforts = [p.get("reasoning_effort") for p in client.seen]
    assert efforts[0] == "medium"
    assert all(e == "none" for e in efforts[1:]), (
        "the field is neutralized after the first refusal and never returns"
    )
    assert len(client.seen) == 7, "the pinned budget: 1 + max_retries(6)"


def test_no_effort_configured_still_heals(monkeypatch):
    """The endpoint thinks by default: an omitted field is refused the same way."""
    client = _client(monkeypatch, [_refusal(), _ok("done")])
    reply = client.chat_with_meta([{"role": "user", "content": "q"}], tools=TOOLS)
    assert reply.content == "done"
    assert "reasoning_effort" not in client.seen[0]
    assert client.seen[1]["reasoning_effort"] == "none"


def test_an_unrelated_400_is_untouched(monkeypatch):
    """Only the measured sentence triggers the fallback."""
    client = _client(monkeypatch, [_bad_request("reasoning_content is not a field")])
    with pytest.raises(httpx.HTTPStatusError):
        client.chat_with_meta([{"role": "user", "content": "q"}], tools=TOOLS,
                              reasoning_effort="medium")
    assert all(p.get("reasoning_effort") == "medium" for p in client.seen), (
        "a 400 that does not name thinking mode must not silently drop the effort"
    )
