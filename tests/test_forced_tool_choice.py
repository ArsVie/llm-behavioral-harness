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


def test_only_the_field_goes(monkeypatch):
    """A fallback that also dropped tools or messages would lose the call."""
    client = _client(monkeypatch, [_refusal(), _ok()])
    client.chat_with_meta([{"role": "user", "content": "q"}], tools=TOOLS,
                          tool_choice="required", temperature=0.3)
    first, second = client.seen
    assert second["tools"] == first["tools"] == TOOLS
    assert second["temperature"] == first["temperature"] == 0.3
    assert second["messages"] == first["messages"]
