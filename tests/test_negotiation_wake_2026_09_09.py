"""The AFK bomb must actually fire: a wake armed mid-park cuts the park short.

Covers ``request_retarget`` and the sliced park in harness/runtime.py.
"""

from __future__ import annotations


import pytest

import engine.rng as rng_mod
from engine.types import MoodVariant, PersonaParams, TimingParams
from harness.anchor import RealTimeAnchor
from harness.channels.base import FakeChannel
from harness.client import FakeClient
from harness.clock import VirtualClock
from harness.negotiation_contract import NegotiationPhase
from harness.negotiation_state import (
    NegotiationState,
    next_trigger_t_h,
)
from harness.proactive import IntentResolver
from harness.runtime import AsyncRuntime, TimeScale
from harness.scheduler import ProactiveSchedule
from tests.helpers import AnchorManualClock, SeamStore, make_session

SEED = 8001
T0 = 1_000_000.0


def _state(**kw) -> NegotiationState:
    """The live negotiation: window 21.84-22.59, informed at 21.715, bomb
    armed for 21.88."""
    base = {
        "item_id": "ag1", "activity": "read history", "source_type": "routine",
        "start_t_h": 21.84, "end_t_h": 22.59, "salience": 0.81,
        "phase": NegotiationPhase.DECIDE.value, "informed": True,
        "turns_to_decide": 0, "afk_deadline_t_h": 21.88,
        "last_decide_at_t_h": 21.715,
    }
    base.update(kw)
    return NegotiationState(**base)


# --- the deadline the live run never reached ---


def test_the_loop_had_two_park_instants_it_never_used():
    """From the heads-up the next park is the window OPENING, and from
    there it is the bomb. The live loop was asleep to 23:00 and used
    neither."""
    st = _state()
    assert next_trigger_t_h(st, 21.715) == pytest.approx(21.84)
    assert next_trigger_t_h(st, 21.84) == pytest.approx(21.88)


# --- the park sleep has to notice a newly armed deadline ---


def _armed_runtime(max_hours=24.0, t_h=21.7, arm_after=None):
    """An anchor-mode runtime on a fake wall clock. ``arm_after`` requests a
    retarget once that many sleep slices have elapsed — which is what a turn
    does in production: it lands between two slices of the park."""
    store = SeamStore()
    clock = VirtualClock(t_h=t_h)
    session = make_session(
        store, clock=clock, client=FakeClient(responses=["ok!"]),
        persona=PersonaParams(), timing=TimingParams(),
        variant=MoodVariant.DECOUPLED_OFFSETS, seed=SEED,
    )
    manual = AnchorManualClock(T0)
    slices: list[float] = []
    holder: dict[str, AsyncRuntime] = {}

    async def sleeper(delay: float) -> None:
        slices.append(delay)
        await manual.sleep(delay)
        if arm_after is not None and len(slices) == arm_after:
            holder["runtime"].request_retarget()

    runtime = AsyncRuntime(
        session, ProactiveSchedule.restore(SEED, store), FakeChannel(),
        store=store, timing=TimingParams(), seed=SEED,
        time_scale=TimeScale(), max_virtual_hours=max_hours,
        resolver=IntentResolver(store, rng=rng_mod.stream_rng(SEED)),
        sleeper=sleeper,
        anchor=RealTimeAnchor(epoch0_s=T0, t_h0=t_h, tz="UTC"),
        now=manual,
    )
    holder["runtime"] = runtime
    runtime._test_slices = slices
    return store, session, runtime
