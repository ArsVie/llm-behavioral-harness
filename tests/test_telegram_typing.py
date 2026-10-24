"""Typing capability (S4, HARNESS_TYPING) for the Telegram channel — Wave 1,
W-channel.

``typing_context()`` sends periodic send_chat_action('typing'); the capability
is duck-typed, so channels that lack the method (CLI, FakeChannel) are a no-op.
All waits are virtual (GateSleeper).
"""

import asyncio

from harness.channels.telegram import TelegramChannel
from tests.helpers import FakeApplication, GateSleeper, ManualClock, drain

TYPING_ACTION = {"chat_id": "42", "action": "typing"}


def make_channel(monkeypatch, *, typing=True):
    """Channel with the typing flag wired via env and virtual time."""
    monkeypatch.setenv("HARNESS_TYPING", "1" if typing else "0")
    app = FakeApplication()
    clock = ManualClock()
    sleeper = GateSleeper(clock)
    channel = TelegramChannel(
        application=app, owner_chat_id="42", sleeper=sleeper, monotonic=clock
    )
    return app, channel, sleeper


def test_typing_flag_off_is_noop(monkeypatch) -> None:
    """HARNESS_TYPING off (default): typing_context() sends nothing and waits
    nothing."""
    app, channel, sleeper = make_channel(monkeypatch, typing=False)

    async def scenario() -> None:
        async with channel.typing_context():
            await drain()

    asyncio.run(scenario())
    assert app.bot.chat_actions == []
    assert sleeper.delays == []


def test_typing_context_cleans_up_on_exit(monkeypatch) -> None:
    """Exiting the context cancels the refresh loop: no further actions are
    sent afterwards."""
    app, channel, sleeper = make_channel(monkeypatch)

    async def scenario() -> None:
        async with channel.typing_context():
            await drain()
            assert len(app.bot.chat_actions) == 1
        await drain()

    asyncio.run(scenario())
    assert len(app.bot.chat_actions) == 1
    assert sleeper.delays == [4.5]
