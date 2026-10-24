"""Debounce (HARNESS_DEBOUNCE) for the Telegram channel — Wave 1, W-channel.

All timing is virtual (see test_telegram_helpers): the injectable sleeper parks
on a GateSleeper and time is a ManualClock the test advances explicitly, so no
test sleeps for real and every flush instant is deterministic. The windows are
env-configurable (HARNESS_DEBOUNCE_TRAILING_S / HARNESS_DEBOUNCE_MAX_WAIT_S);
tests import the defaults rather than pinning stale literals.
"""

import asyncio

import pytest

from harness.channels.telegram import (
    DEFAULT_DEBOUNCE_TRAILING_S as TRAILING,
    TelegramChannel,
)
from tests.helpers import FakeApplication, GateSleeper, ManualClock, StubUpdate, drain


def make_channel(monkeypatch, *, owner="42", debounce=True):
    """Channel with the debounce flag wired via env and virtual time."""
    monkeypatch.setenv("HARNESS_DEBOUNCE", "1" if debounce else "0")
    app = FakeApplication()
    clock = ManualClock()
    sleeper = GateSleeper(clock)
    channel = TelegramChannel(
        application=app, owner_chat_id=owner, sleeper=sleeper, monotonic=clock
    )
    return app, channel, clock, sleeper


def test_debounce_buffers_only_owner_messages(monkeypatch) -> None:
    """The buffer sits AFTER the owner filter: a stranger's message is never
    buffered and never merged in."""
    app, channel, clock, sleeper = make_channel(monkeypatch)
    received = []

    async def handler(msg):
        received.append(msg)

    async def scenario() -> None:
        await channel.start(handler)
        await app.handlers[0](StubUpdate("mine", 42))
        await app.handlers[0](StubUpdate("theirs", 999))  # dropped pre-buffer
        await drain()
        clock.advance(TRAILING)
        sleeper.release()
        await drain()

    asyncio.run(scenario())
    assert len(received) == 1
    assert received[0].text == "mine"


def test_stop_drops_pending_buffer_deterministically(monkeypatch) -> None:
    """stop() with a pending buffer: the flush task is cancelled and the
    buffer is dropped (never delivered); inbound after stop is ignored."""
    app, channel, clock, sleeper = make_channel(monkeypatch)
    received = []

    async def handler(msg):
        received.append(msg)

    async def scenario() -> None:
        await channel.start(handler)
        await app.handlers[0](StubUpdate("pending", 42))
        await drain()  # flush task parks with "pending"
        await channel.stop()
        await app.handlers[0](StubUpdate("after", 42))  # stopped: ignored
        await drain()

    asyncio.run(scenario())
    assert received == []
    assert channel._buffer == []


# env-configurable windows (HARNESS_DEBOUNCE_TRAILING_S / _MAX_WAIT_S)


def test_debounce_windows_env_configurable(monkeypatch) -> None:
    """HARNESS_DEBOUNCE_TRAILING_S / HARNESS_DEBOUNCE_MAX_WAIT_S (floats)
    override the defaults; the flush uses the configured window."""
    monkeypatch.setenv("HARNESS_DEBOUNCE", "1")
    monkeypatch.setenv("HARNESS_DEBOUNCE_TRAILING_S", "1.0")
    monkeypatch.setenv("HARNESS_DEBOUNCE_MAX_WAIT_S", "3.0")
    app = FakeApplication()
    clock = ManualClock()
    sleeper = GateSleeper(clock)
    channel = TelegramChannel(
        application=app, owner_chat_id="42", sleeper=sleeper, monotonic=clock
    )
    assert channel.debounce_trailing_s == 1.0
    assert channel.debounce_max_wait_s == 3.0
    received = []

    async def handler(msg):
        received.append(msg)

    async def scenario() -> None:
        await channel.start(handler)
        await app.handlers[0](StubUpdate("first", 42))
        await app.handlers[0](StubUpdate("second", 42))
        await drain()  # parks with the configured 1.0 s trailing window
        clock.advance(1.0)
        sleeper.release()
        await drain()

    asyncio.run(scenario())
    assert [m.text for m in received] == ["first\nsecond"]
    assert sleeper.delays == [1.0]


def test_debounce_invalid_window_fails_loudly(monkeypatch) -> None:
    """A non-numeric / non-positive HARNESS_DEBOUNCE_* value raises at
    channel construction — a misconfigured window never silently changes
    the merge behavior."""
    monkeypatch.setenv("HARNESS_DEBOUNCE", "1")
    monkeypatch.setenv("HARNESS_DEBOUNCE_TRAILING_S", "soon")
    with pytest.raises(ValueError, match="HARNESS_DEBOUNCE_TRAILING_S"):
        TelegramChannel(application=FakeApplication(), owner_chat_id="42")
    monkeypatch.setenv("HARNESS_DEBOUNCE_TRAILING_S", "0")
    with pytest.raises(ValueError, match="positive"):
        TelegramChannel(application=FakeApplication(), owner_chat_id="42")
    monkeypatch.delenv("HARNESS_DEBOUNCE_TRAILING_S", raising=False)
    monkeypatch.setenv("HARNESS_DEBOUNCE_MAX_WAIT_S", "-2")
    with pytest.raises(ValueError, match="positive"):
        TelegramChannel(application=FakeApplication(), owner_chat_id="42")
