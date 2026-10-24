"""WS-E serializer null-hardening tests (reasoning-only turns).

Content on the wire is always a string — ``""`` for reasoning-only turns,
never ``null`` — on the request side (payload construction) and the response
side (ChatResult round-trip). No network: ``httpx.MockTransport`` + fakes.
"""

from __future__ import annotations

import json

import httpx

from tests.helpers.client import client_with


def _assert_no_content_null(payload: dict) -> None:
    """Every message content in a payload is a string — never None (WS-E)."""
    for msg in payload["messages"]:
        assert isinstance(msg.get("content"), str), (
            f"message content serialized as {msg.get('content')!r}: "
            f"would 400 on a DeepSeek-compatible gateway"
        )


# --- request side: payload construction ---


def test_reasoning_only_turn_serializes_as_empty_content():
    """A reasoning-only assistant turn (content None / reasoning_content set)
    must reach the wire as content:"" — never content:null."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        seen.append(payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = client_with(handler)
    client.chat(
        [
            {"role": "user", "content": "deep question"},
# v4-flash quirk: answered entirely in the reasoning channel.
            {"role": "assistant", "content": None, "reasoning_content": "hidden"},
        ],
        system="SYS",
    )

    _assert_no_content_null(seen[0])
    assistant = seen[0]["messages"][-1]
    assert assistant["content"] == ""
    assert assistant["reasoning_content"] == "hidden"  # extraction path intact


# --- response side: ChatResult round-trip ---


def test_reasoning_only_turn_serializes_cleanly_on_next_request():
    """Full round trip: a reasoning-only response becomes the next request's
    assistant turn and serializes with content:"" — never content:null."""
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        payloads.append(payload)
# First call: reasoning-only reply. Second call: a normal reply.
        if len(payloads) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "reasoning_content": "deep reasoning",
                            },
                            "finish_reason": "stop",
                        }
                    ]
                },
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "answered"}}]}
        )

    client = client_with(handler, max_retries=2)
    first = client.chat_with_meta([{"role": "user", "content": "q"}])
    assert first.content == "" and first.reasoning == "deep reasoning"

# The reasoning-only turn feeds back as the assistant turn of the next request; it serializes as "".
    client.chat(
        [
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": first.content,
                "reasoning_content": first.reasoning,
            },
        ]
    )

    _assert_no_content_null(payloads[0])
    _assert_no_content_null(payloads[1])
    assert payloads[1]["messages"][-1]["content"] == ""
    assert payloads[1]["messages"][-1]["reasoning_content"] == "deep reasoning"


# --- the narrowed exemptions stay narrow ---
