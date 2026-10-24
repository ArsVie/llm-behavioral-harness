"""Streaming surface tests: chat_stream on both clients.

SSE parsing on the real client, FakeClient chunking, and calls-log parity.
"""

import json

import httpx

from harness.client import FakeClient
from tests.helpers.client import client_with


# --- SSE body helpers ----------------------------------------------------- #


def _sse_event(payload: dict) -> str:
    """One ``data:`` line carrying a JSON chunk, per the SSE framing."""
    return f"data: {json.dumps(payload)}"


def _content_event(piece: str) -> str:
    """A stream chunk with a text content delta (and null finish reason)."""
    return _sse_event(
        {
            "choices": [
                {"delta": {"content": piece}, "finish_reason": None}
            ]
        }
    )


def _role_event() -> str:
    """The opening chunk announcing the assistant role (no content)."""
    return _sse_event(
        {"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]}
    )


_DONE = "data: [DONE]"


def _sse_body(*events: str) -> str:
    """The full SSE body: each event line followed by a blank line."""
    return "".join(f"{event}\n\n" for event in events)


def _request_payload(request: httpx.Request) -> dict:
    return json.loads(request.content.decode())


# --- OpenAICompatibleClient: SSE parsing ---------------------------------- #


def test_openai_chat_stream_no_extra_request_when_finish_reason_present():
    # finish_reason=stop on a normal completion body: stream=true was ignored;
    # no deltas -> exactly ONE non-streaming fallback request, yielded once.
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = _request_payload(request)
        requests.append(payload)
        if payload.get("stream"):
            return httpx.Response(
                200,
                content=(
                    'data: {"choices":[{"message":{"content":"full reply"},'
                    '"finish_reason":"stop"}]}\n\n'
                ).encode(),
                headers={"Content-Type": "application/json"},
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "full reply"},
                               "finish_reason": "stop"}]},
        )

    client = client_with(handler)
    pieces = list(client.chat_stream([{"role": "user", "content": "q"}]))

    assert pieces == ["full reply"]
    # The fallback request dropped stream: true.
    assert len(requests) == 2
    assert requests[0]["stream"] is True
    assert "stream" not in requests[1]


def test_openai_chat_stream_fallback_after_retryable_status(monkeypatch):
    # A streamed 503 exhausts the retry budget (max_retries=1 -> 2 attempts),
    # then ONE non-streaming fallback call returns the full reply.
    calls = {"n": 0}
    sleeps: list[float] = []
    monkeypatch.setattr("harness.client.time.sleep", sleeps.append)

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        payload = _request_payload(request)
        if payload.get("stream"):
            return httpx.Response(503, json={"error": "nope"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "degraded reply"}}]},
        )

    client = client_with(handler, max_retries=1)
    pieces = list(client.chat_stream([{"role": "user", "content": "q"}]))

    assert pieces == ["degraded reply"]
    assert calls["n"] == 3  # two stream attempts + one fallback
    assert sleeps == [2.0]  # bounded exponential backoff


def test_openai_chat_stream_non_streaming_client_error_is_retried(
    monkeypatch,
):
    # 400 is not a retryable status: _post retries it the full budget as
    # transport-level HTTPStatusError, then the fallback fires.
    calls = {"n": 0}
    sleeps: list[float] = []
    monkeypatch.setattr("harness.client.time.sleep", sleeps.append)

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        payload = _request_payload(request)
        if payload.get("stream"):
            return httpx.Response(400, json={"error": "nope"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "recovered"}}]},
        )

    client = client_with(handler, max_retries=1)
    pieces = list(client.chat_stream([{"role": "user", "content": "q"}]))

    assert pieces == ["recovered"]
    assert calls["n"] == 3  # 2 stream attempts + 1 fallback
    assert sleeps == [2.0]


def test_openai_chat_stream_system_prepend_and_full_params_passthrough():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(_request_payload(request))
        return httpx.Response(
            200,
            content=_sse_body(_content_event("ok"), _DONE).encode(),
            headers={"Content-Type": "text/event-stream"},
        )

    client = client_with(handler)
    tools = [{"type": "function", "function": {"name": "f"}}]
    pieces = list(
        client.chat_stream(
            [{"role": "user", "content": "q"}],
            system="SYS", temperature=0.0, max_tokens=7, tools=tools,
            tool_choice="auto", reasoning_effort="low",
        )
    )

    assert pieces == ["ok"]
    assert seen[0]["stream"] is True
    assert seen[0]["messages"][0] == {"role": "system", "content": "SYS"}
    assert seen[0]["temperature"] == 0.0
    assert seen[0]["max_tokens"] == 7
    assert seen[0]["tools"] == tools
    assert seen[0]["tool_choice"] == "auto"
    assert seen[0]["reasoning_effort"] == "low"


# --- FakeClient: chunked slicing ------------------------------------------ #


def test_fake_client_chat_stream_empty_content_yields_nothing():
    client = FakeClient(responses=["", "second"])
    assert list(client.chat_stream([{"role": "user", "content": "q"}])) == []
    assert list(
        client.chat_stream([{"role": "user", "content": "q"}], chunk_size=2)
    ) == ["se", "co", "nd"]


# --- FakeClient: calls-log parity ----------------------------------------- #


def test_fake_client_chat_stream_system_only_payload_on_empty_transcript():
    client = FakeClient(responses=["r"])
    list(client.chat_stream([], system="SYS"))
    assert client.calls[0]["messages"] == [
        {"role": "system", "content": "SYS"}
    ]


def test_a_rejected_extra_field_is_left_off_later_streams():
    """A provider that 400s the call lane's ``thinking`` field is retried
    without it once; later streams of the same client never send it again,
    so a voice turn does not pay a failed request every time."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = _request_payload(request)
        seen.append(body)
        if "thinking" in body:
            return httpx.Response(400, json={"error": "unknown field"})
        return httpx.Response(
            200, content=_sse_body(_content_event("Hi."), _DONE).encode(),
            headers={"Content-Type": "text/event-stream"},
        )

    client = client_with(handler)
    extra = {"thinking": {"type": "disabled"}}
    for _ in range(2):
        pieces = list(client.chat_stream([{"role": "user", "content": "q"}],
                                         extra=extra, meta={}))
        assert pieces == ["Hi."]
    assert ["thinking" in body for body in seen] == [True, False, False]
