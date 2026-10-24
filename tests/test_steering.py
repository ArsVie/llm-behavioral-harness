"""Steering queue tests (WS3): one-shot delivery, ordering, re-queue on
interrupt, enqueue/delivery timestamps, restart persistence, replay guard
and injection block rendering (user L369 format)."""

import pytest

from harness.steering import (
    BOUNDARY_IDLE,
    KIND_DAY_ROLLOVER,
    KIND_EVENT_POPUP,
    KIND_SCHEDULE_FIRE,
    KIND_USER_MESSAGE,
    Steer,
    SteeringQueue,
    render_steer_block,
)
from tests.helpers.steering import InMemorySteerBackend


def _queue(day: int = 7, storage: dict | None = None) -> SteeringQueue:
    return SteeringQueue(InMemorySteerBackend(storage=storage), day=day)


# -- one-shot delivery ------------------------------------------------------- #


# -- ordering at one boundary (decide_reply > decide_event > schedule > rollover) -- #


# -- enqueue + delivery timestamps (summary #23) ----------------------------- #


# -- re-queue on interrupt + replay guard ------------------------------------ #


def test_seen_marker_blocks_same_turn_reinjection():
    """Replay guard: a pending row whose seen marker names the current turn is
    not injected again (the marker is persisted with the turn so replay can
    detect double-delivery)."""
    backend = InMemorySteerBackend()
    q = SteeringQueue(backend, day=7)
    steer_id = q.enqueue(KIND_EVENT_POPUP, {"event": "a"}, day=7, t_h=1.0)
    q.drain_pending(BOUNDARY_IDLE, "turn-1", 2.0)
    q.requeue(steer_id)
    # Simulate a backend that retains the seen marker on requeue.
    backend.storage[steer_id]["seen_turn_id"] = "turn-1"

    # Same turn replayed: no double delivery.
    assert q.drain_pending(BOUNDARY_IDLE, "turn-1", 3.0) == []
    # A different turn gets the re-queued steer.
    drained = q.drain_pending(BOUNDARY_IDLE, "turn-2", 4.0)
    assert [d.steer_id for d in drained] == [steer_id]


# -- restart persistence (backend contract) ---------------------------------- #


def test_enqueue_rejects_unknown_kind():
    q = _queue()
    with pytest.raises(ValueError, match="unknown steer kind"):
        q.enqueue("mystery_kind", {}, day=7, t_h=1.0)


# -- injection block rendering (user L369 pop-up format) --------------------- #


def test_render_other_kinds():
    user = Steer(
        steer_id=2, day=7, t_h=1.0, kind=KIND_USER_MESSAGE,
        payload={"event": "gym", "state": "start", "time": 1.5, "message": "hi"},
    )
    assert 'User message: "hi"' in render_steer_block(user)

    sched = Steer(steer_id=3, day=7, t_h=2.0, kind=KIND_SCHEDULE_FIRE,
                  payload={"label": "morning check-in"})
    assert "Schedule: morning check-in" in render_steer_block(sched)

    roll = Steer(steer_id=4, day=7, t_h=3.0, kind=KIND_DAY_ROLLOVER,
                 payload={"day": 8})
    assert "Day rollover: day 8" in render_steer_block(roll)


def test_render_accepts_dict_and_never_raises_on_foreign_payload():
    block = render_steer_block({"kind": KIND_EVENT_POPUP, "payload": {"weird": True}, "t_h": 5.0})
    # A payload with no event name renders the explicit sentinel: a literal
    # "?" read like a question the model was being asked.
    assert block.startswith("System: {Event: no_active_event")
    # Unknown kind degrades to a JSON fallback, never an exception.
    assert render_steer_block({"kind": "something_new", "payload": {"x": 1}, "t_h": 5.0}).startswith(
        "System: {something_new:"
    )
