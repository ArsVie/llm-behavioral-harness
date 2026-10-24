"""Tests for the Channel protocol, message shapes, FakeChannel, and
active-channel selection (Part B, seams B-1 + B-3)."""

from __future__ import annotations

import asyncio

from harness.channels import (
    FakeChannel,
)
from harness.config import select_channel


def _run(coro) -> None:
    asyncio.run(coro)


def test_feed_without_start_raises() -> None:
    """feed() before start() (no handler registered) raises a clear error."""
    fake = FakeChannel()

    async def scenario() -> None:
        await fake.feed("nobody listening")

    try:
        _run(scenario())
    except RuntimeError as exc:
        assert "start()" in str(exc)
    else:
        raise AssertionError("feed() without handler should have raised")


def test_select_channel_unknown_name_raises_value_error() -> None:
    """An unknown channel name raises ValueError listing valid names."""
    try:
        select_channel("bogus")
    except ValueError as exc:
        message = str(exc)
        assert "bogus" in message
        for valid in ("cli", "telegram", "fake"):
            assert valid in message
    else:
        raise AssertionError("select_channel('bogus') should have raised")
