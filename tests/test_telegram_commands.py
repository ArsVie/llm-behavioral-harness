"""Command seam S3 for the Telegram channel — Wave 1, W-channel.

Commands NEVER become InboundMessage: they reach the start(on_command=...)
callback as parsed ControlCommand values — and only when that callback was
given. Default None -> commands are dropped.
"""

import asyncio


from harness.channels.telegram import (
    TelegramChannel,
)
from tests.helpers import FakeApplication


def test_command_handler_not_registered_without_callback() -> None:
    """on_command=None (default): only the text handler is registered and a
    command update is dropped — commands never become InboundMessage."""
    app = FakeApplication()
    channel = TelegramChannel(application=app, owner_chat_id="42")
    received = []

    async def handler(msg):
        received.append(msg)

    async def scenario() -> None:
        await channel.start(handler)  # no on_command
        assert len(app.handlers) == 1
        await app.handlers[0](app.command_update("/ping", 42))

    asyncio.run(scenario())
    assert received == []


def test_command_from_non_owner_is_dropped() -> None:
    """The owner filter applies to commands too: a stranger's /command is
    never routed."""
    app = FakeApplication()
    channel = TelegramChannel(application=app, owner_chat_id="42")
    commands = []

    async def on_command(cmd):
        commands.append(cmd)

    async def scenario() -> None:
        await channel.start(lambda msg: None, on_command=on_command)
        await app.handlers[1](app.command_update("/ping", 999))

    asyncio.run(scenario())
    assert commands == []


# setMyCommands: the command menu registers only when commands are enabled.
