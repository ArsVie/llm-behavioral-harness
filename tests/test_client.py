"""Client tests (W-E1): FakeClient + OpenAICompatibleClient payload shape."""

import json

import httpx
import pytest

from harness.client import OpenAICompatibleClient
from tests.helpers.client import client_with


def test_openai_client_json_mode_flag():
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        payload = json.loads(body)
        assert payload["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"s": 1}'}}]})

    transport = httpx.MockTransport(handler)
    client = OpenAICompatibleClient(
        base_url="https://example.test/v1", api_key="k", model="m"
    )
    client._client = httpx.Client(transport=transport)
    assert client.chat([{"role": "user", "content": "q"}], json_mode=True) == '{"s": 1}'


def test_openai_client_requires_key(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    client = OpenAICompatibleClient(base_url="https://x.test", api_key=None, model="m")
    with pytest.raises(RuntimeError, match="LLM_API_KEY"):
        client.chat([{"role": "user", "content": "q"}])


# Generation integrity: empty/whitespace completions retry with bounded
# backoff; persistent empty raises. Null content, reasoning-only replies and
# truncation are pinned in test_serializer_null_hardening/test_client_retries.


def _empty_then_real_client(empties: int = 2, max_retries: int = 2):
    """OpenAICompatibleClient whose transport returns empty content `empties`
    times before a real reply."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= empties:
            return httpx.Response(
                200, json={"choices": [{"message": {"content": ""}}]}
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "real content"}}]}
        )

    transport = httpx.MockTransport(handler)
    client = OpenAICompatibleClient(
        base_url="https://example.test/v1", api_key="k", model="m",
        max_retries=max_retries,
    )
    client._client = httpx.Client(transport=transport)
    return client, calls


# -- WS3: tools, reasoning, ChatResult -------------------------------------- #


def test_openai_client_parses_tool_calls():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "decide_event",
                                        "arguments": '{"event": "gym", "initiate": true}',
                                    },
                                },
                                {
                                    "id": "call_2",
                                    "type": "function",
                                    "function": {"name": "decide_reply", "arguments": "{}"},
                                },
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        )

    client = client_with(handler, max_retries=2)
    result = client.chat_with_meta([{"role": "user", "content": "q"}])

    # Tool-call-only reply: no text, no raise, NO retry.
    assert result.content == ""
    assert result.finish_reason == "tool_calls"
    assert result.tool_calls == [
        {"id": "call_1", "name": "decide_event", "arguments_json": '{"event": "gym", "initiate": true}'},
        {"id": "call_2", "name": "decide_reply", "arguments_json": "{}"},
    ]
    assert calls["n"] == 1
    # chat() stays a thin wrapper: plain content string even for tool calls.
    assert client.chat([{"role": "user", "content": "q"}]) == ""


# Two-lane credentials: api_key/base_url resolve by lane; explicit args win.
