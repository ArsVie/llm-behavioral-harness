"""Unit tests for harness/concurrency.py (Iteration 2, A6) -- shutdown semantics.

Covers the injectable sleeper, explicit executor lifecycle (double-shutdown
safe) and SQLite worker/thread ownership.
"""

import asyncio
import threading

from harness.concurrency import (
    AsyncSleeper,
    ExecutorOwner,
)


# --- Sleeper — injectable wait primitive ---


def test_async_sleeper_delegates_to_asyncio_sleep(monkeypatch):
    """The default sleeper really is asyncio.sleep (delegation, not a copy)."""
    recorded: list[float] = []

    async def fake_sleep(seconds):
        recorded.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    asyncio.run(AsyncSleeper()(2.5))
    assert recorded == [2.5]


# --- ExecutorOwner — explicit lifecycle, double-shutdown safe ---


def _llh_threads(name: str) -> list[str]:
    return sorted(t.name for t in threading.enumerate() if t.name.startswith(f"llh-{name}"))


def test_double_shutdown_is_safe_and_shutdown_before_start_is_noop():
    owner = ExecutorOwner("twice")
    owner.shutdown()  # not started: no-op
    owner.start()
    owner.shutdown()
    owner.shutdown()  # double shutdown: no-op, no raise
    owner.shutdown(wait=True)
    assert not owner.is_running


def test_run_in_thread_after_shutdown_raises():
    owner = ExecutorOwner("stopped")
    owner.start()
    owner.shutdown()

    async def drive():
        await owner.run_in_thread(lambda: 1)

    try:
        asyncio.run(drive())
    except RuntimeError as exc:
        assert "not running" in str(exc)
    else:
        raise AssertionError("run_in_thread after shutdown must raise")


def test_owner_context_manager_shuts_down_on_exit():
    with ExecutorOwner("ctx") as owner:
        assert owner.is_running
        assert owner.submit(lambda: 1).result(timeout=5) == 1
    assert not owner.is_running
    assert _llh_threads("ctx") == []
    try:
        owner.submit(lambda: 1)
    except RuntimeError:
        pass
    else:
        raise AssertionError("submit after context exit must raise")


def test_owner_refuses_restart_after_shutdown():
    owner = ExecutorOwner("once")
    owner.start()
    owner.shutdown()
    try:
        owner.start()
    except RuntimeError as exc:
        assert "already shut down" in str(exc)
    else:
        raise AssertionError("restart after shutdown must raise")


# --- SQLite thread ownership ---
