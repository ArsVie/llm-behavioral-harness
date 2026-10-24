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
