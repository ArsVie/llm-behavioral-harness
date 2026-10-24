"""Iteration-2 A3 tests (proactivity/runtime): ContactOpportunity separation,
opportunity-time intent resolution, exact intent identity, A6 concurrency,
rollover clock discipline (E0) and SUPPRESS-as-normal semantics.

Runs on SeamStore (test_proactive) and the real SQLiteStore where noted; the
sleeper is always injected.
"""

from __future__ import annotations

import asyncio
import functools
import threading
from dataclasses import replace

import pytest

import engine.rng as rng_mod
from engine.types import MoodVariant, PersonaParams, TimingParams
from harness.channels.base import FakeChannel
from harness.client import FakeClient
from harness.clock import VirtualClock
from harness.domain import ProactiveIntent
from harness.judge import ScriptedJudge
from harness.proactive import SOURCE_AGENDA, IntentResolver, compose_hook
from harness.runtime import TimeScale
from harness.scheduler import (
    REASON_CHECK_IN,
    REASON_SCHEDULE,
    REASON_VALIDITY_H,
    ProactiveSchedule,
)
from harness.session import Session, TurnResult
from harness.store import SQLiteStore
from tests.helpers import (
    SeamStore,
    ground_agenda,
    make_session,
    rows,
    suppressed_codes,
)
from tests.helpers.runtime import run_runtime

PERSONA = PersonaParams()
TIMING = TimingParams()
VARIANT = MoodVariant.DECOUPLED_OFFSETS
SEED = 12345

FAST = TimeScale(seconds_per_virtual_hour=0.02)

#: The shared runtime driver at this file's own default scale.
_run = functools.partial(run_runtime, scale=FAST)


def _session(*, replies=None, session_cls=None):
    """Local 3-tuple wrapper over the shared make_session (store, clock,
    session) — this file's call sites unpack all three and use the
    module's PERSONA/TIMING/VARIANT/SEED constants; some pass a
    specialized session_cls (ExactIntentSession)."""
    store = SeamStore()
    clock = VirtualClock()
    session = make_session(
        store,
        clock=clock,
        client=FakeClient(responses=replies or ["ok!"]),
        persona=PERSONA,
        timing=TIMING,
        variant=VARIANT,
        seed=SEED,
        session_cls=session_cls or Session,
    )
    return store, clock, session
SLOW = TimeScale(seconds_per_virtual_hour=0.5)


# helpers


def _stored_intent(item, intent_id, t_h, *, reason=REASON_SCHEDULE):
    """A fully-grounded ProactiveIntent exactly as the resolver would build
    it (deterministic hook), with a caller-chosen id."""
    return ProactiveIntent(
        id=intent_id, reason=reason, source_type=SOURCE_AGENDA,
        source_id=item.id, hook=compose_hook(item, reason),
        created_t_h=t_h, valid_until_t_h=t_h + REASON_VALIDITY_H[reason],
        salience=0.8, evidence=f"agenda_item:{item.id}", opportunity_id=None,
    )


class FixedIdResolver(IntentResolver):
    """Real resolver whose resolved intent is renamed to a fixed id."""

    def __init__(self, store, intent_id: str, *args, **kwargs):
        super().__init__(store, *args, **kwargs)
        self._intent_id = intent_id

    def resolve(self, opportunity):
        intent = super().resolve(opportunity)
        if intent is None:
            return None
        return replace(intent, id=self._intent_id)


class ExactIntentSession(Session):
    """A5-seam double over the legacy session.

    ``fire_proactive(intent_id)`` fetches the exact stored intent by id and
    persists ``message.intent_id``; ``fire_calls`` records every id the runtime
    passes.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._firing_id: str | None = None
        self.fire_calls: list[str] = []

    def fire_proactive(self, intent_id: str) -> TurnResult:
        intent = self.store.load_proactive_intent(intent_id)
        if intent is None:
            raise ValueError(f"unknown proactive intent: {intent_id!r}")
        self._firing_id = intent_id
        try:
            result = self._chat(None, proactive=True, intent=intent)
        finally:
            self._firing_id = None
        # The session passes intent_id to add_message; the legacy _chat does
        # not, so exact provenance is attached to the stored row.
        self.store.update_message_intent_id(
            self.store.recent_messages()[-1]["id"], intent_id
        )
        self.fire_calls.append(intent_id)
        return result

    def _resolve_intent(self, reason):
        if self._firing_id is not None:
            return self.store.load_proactive_intent(self._firing_id)
        return super()._resolve_intent(reason)


# contact opportunities: planned, persisted, restored


# IntentResolver resolves at opportunity time, linking opportunity_id


# SUPPRESS no_grounded_reason is normal on the opportunity path


def test_planned_opportunities_without_grounded_source_all_suppressed():
    store = SeamStore()
    schedule = ProactiveSchedule.plan_and_persist(1, SEED, PERSONA, TIMING, store)
    assert len(schedule.event_hours) > 0
    channel = FakeChannel()
    _run(store, _session()[2], schedule, channel, max_hours=24.5)
    assert channel.sent == []                       # nothing hallucinated
    assert "no_grounded_reason" in suppressed_codes(store)
    # All day-0 opportunities consumed, not stranded; only future
    # day-1 rows remain pending (the run ended before midnight+1)
    pending = store.pending_schedule_events(SEED)
    assert pending and all(r["day"] >= 1 for r in pending)
    assert store.list_proactive_intents() == []     # no intents persisted


# exact intent identity end-to-end


def test_exact_intent_identity_two_same_reason_intents():
    """Adversarial (plan §5-A3, invariant 7): two simultaneous intents with the
    SAME reason -- the runtime must fire the exact validated id, never the
    same-reason sibling.
    """
    store, clock, session = _session(replies=["pottery ping!"],
                                         session_cls=ExactIntentSession)
    pottery = ground_agenda(store, 9.5, 10.5, item_id="pottery",
                             salience=0.9, activity="pottery class")
    gym = ground_agenda(store, 9.5, 10.5, item_id="gym",
                         salience=0.7, activity="gym session")
    # both intents stored up front, same reason "schedule"; #88 created after #87
    store.save_proactive_intent(_stored_intent(pottery, "87", t_h=9.9))
    store.save_proactive_intent(_stored_intent(gym, "88", t_h=9.95))
    store.save_schedule_events(SEED, [
        {"t_h": 10.0, "day": 0, "reason": REASON_SCHEDULE},
    ])
    channel = FakeChannel()
    _run(store, session, ProactiveSchedule.restore(SEED, store), channel,
         max_hours=11.0,
         resolver=FixedIdResolver(store, "87", rng=rng_mod.stream_rng(SEED)))

    assert len(channel.sent) == 1 and channel.sent[0].proactive
    # the runtime passed the exact validated id, not a reason
    assert session.fire_calls == ["87"]
    # the persisted message carries exact intent provenance
    last = store.recent_messages()[-1]
    assert last["intent_id"] == "87"
    # The snapshot renders #87's intent hook, not #88's (the agenda
    # lane lists both items; the intent hook is #87's)
    tail = session.client.calls[-1]["messages"][-1]["content"]
    assert "reaching out first" in tail
    assert "Pottery class (" in tail and "reminded you of him" in tail
    assert "Gym session (" not in tail
    # lifecycle: #87 fired, #88 untouched
    assert {i.id for i in store.list_proactive_intents(status="fired")} == {"87"}
    assert "88" not in {
        i.id for i in store.list_proactive_intents(status="fired")
    }
    assert rows(store, SEED)[10.0]["status"] == "fired"


# rollover clock: events near midnight fire, not expire


def test_near_midnight_events_fire_not_expire_under_accelerated_time():
    """E0 regression: under fast accelerated time the rollover loop must not
    jump the virtual clock past a pending event, or event B expires spuriously.
    """
    store, clock, session = _session(replies=["a!", "b!"])
    ground_agenda(store, 20.0, 21.0, item_id="slot_a", activity="evening a")
    ground_agenda(store, 21.0, 22.0, item_id="slot_b", activity="evening b")
    store.save_schedule_events(SEED, [
        {"t_h": 20.5, "day": 0, "reason": REASON_SCHEDULE},
        {"t_h": 21.0, "day": 0, "reason": REASON_SCHEDULE},
    ])
    channel = FakeChannel()

    async def blocking_sleeper(delay: float) -> None:
        # bounded real wait: deterministic trigger for the rollover-vs-firing
        # race (the rollover's 24:00 sleep completes during event A's delay)
        await asyncio.sleep(0.3)

    _run(store, session, ProactiveSchedule.restore(SEED, store), channel,
         max_hours=25.0, scale=FAST, sleeper=blocking_sleeper)

    schedule_rows = rows(store, SEED)
    assert schedule_rows[20.5]["status"] == "fired"
    # The near-midnight event fired at its own time, not expired early
    assert schedule_rows[21.0]["status"] == "fired"
    assert schedule_rows[21.0]["fired_t_h"] == pytest.approx(21.0)
    assert "expired" not in suppressed_codes(store)
    assert len([m for m in channel.sent if m.proactive]) == 2


def test_rollover_parks_at_pending_event_before_midnight():
    """The rollover advances the clock only UP TO a pending event (park), so
    the firing loop gates it at its own time (fired_t_h == the event hour),
    then the rollover crosses midnight afterwards."""
    store, clock, session = _session(replies=["late evening hi"])
    ground_agenda(store, 21.5, 22.5, item_id="late", activity="late pottery")
    store.save_schedule_events(SEED, [
        {"t_h": 22.0, "day": 0, "reason": REASON_SCHEDULE},  # awake, 2h before midnight
    ])
    channel = FakeChannel()
    _run(store, session, ProactiveSchedule.restore(SEED, store), channel,
         max_hours=25.5, scale=FAST)
    assert len(channel.sent) == 1 and channel.sent[0].proactive
    row = rows(store, SEED)[22.0]
    assert row["status"] == "fired"
    assert row["fired_t_h"] == pytest.approx(22.0)  # gated at its own time
    assert clock.now_h() >= 24.0                    # midnight still crossed


def test_overdue_pending_event_does_not_hang_rollover():
    """An overdue pending event must not park the rollover forever; the firing
    loop's recovery evaluation owns it and the run terminates.
    """
    store = SeamStore()
    clock = VirtualClock(t_h=27.0)  # 03:00 next day — quiet hours
    session = Session(
        store, persona=PERSONA, timing=TIMING, variant=VARIANT, seed=SEED,
        client=FakeClient(responses=["ok!"]), clock=clock,
        judge=ScriptedJudge(score=0.5).judge_day,
    )
    store.save_schedule_events(SEED, [
        {"t_h": 23.5, "day": 0, "reason": REASON_CHECK_IN},  # valid until 11:30 d+1
    ])
    channel = FakeChannel()
    _run(store, session, ProactiveSchedule.restore(SEED, store), channel,
         max_hours=27.5, scale=FAST)  # completes → no hang
    assert channel.sent == []
    assert rows(store, SEED)[23.5]["status"] in ("pending", "expired")


# concurrency integration


def test_runtime_shuts_down_owned_executor():
    store, clock, session = _session()
    channel = FakeChannel()
    runtime = _run(store, session, ProactiveSchedule.restore(SEED, store),
                   channel, max_hours=0.5, scale=FAST)
    assert not runtime._executor.is_running          # explicit shutdown
    names = [t.name for t in threading.enumerate()]
    assert not any(n.startswith("llh-runtime") for n in names)  # threads joined


def test_runtime_leaves_sqlite_store_usable_after_run(tmp_path):
    """The runtime re-opens the store connection thread-safe but must NOT close
    it -- the store's own ``close()`` owns its lifecycle.
    """
    store = SQLiteStore(tmp_path / "s.db")
    try:
        store.save_daily_state(0, {
            "day": 0, "M": 6, "m": 0.0, "g": 0.7, "p": 0.5, "arg": 0.0,
            "mu": 0.0, "eta": 0.0, "cycle_day": 0.0, "phase_label": "phase_a",
            "seed": SEED, "score": None,
        })
        session = Session(
            store, persona=PERSONA, timing=TIMING, variant=VARIANT, seed=SEED,
            client=FakeClient(responses=["ok!"]), clock=VirtualClock(),
            judge=ScriptedJudge(score=0.5).judge_day,
        )
        _run(store, session, ProactiveSchedule.restore(SEED, store),
             FakeChannel(), max_hours=0.5, scale=FAST)
        # connection still live and usable by the store after the run
        assert store.conn.execute("SELECT 1 AS one").fetchone()["one"] == 1
        assert store.pending_schedule_events(SEED) == []
    finally:
        store.close()


# end-to-end: a planned contact opportunity flows through the runtime


def test_planned_opportunity_resolves_and_fires_end_to_end():
    """A planned ContactOpportunity flows through the runtime: the scheduler
    creates it (no semantic reason), the firing loop resolves it at its own
    time into a grounded intent carrying opportunity_id, the intent fires,
    and the opportunity is logged to the audit trail."""
    store, clock, session = _session(replies=["pottery time!"])
    schedule = ProactiveSchedule.plan_and_persist(1, SEED, PERSONA, TIMING, store)
    h = float(schedule.event_hours[0])  # the planner does not place events in quiet hours
    opp = schedule.opportunity_for(h)
    assert opp is not None and opp.desired_t_h == h
    ground_agenda(store, h - 0.5, h + 0.5, item_id="slot", activity="pottery class")
    channel = FakeChannel()
    _run(store, session, schedule, channel, max_hours=h + 2.0, scale=SLOW)

    assert len(channel.sent) == 1 and channel.sent[0].proactive
    fired = store.list_proactive_intents(status="fired")
    assert len(fired) == 1
    # The fired intent carries its opportunity's exact id
    assert fired[0].opportunity_id == opp.id
    # the opportunity itself was logged to the audit trail
    opp_events = [e for e in store.events_since(0)
                  if e["event"] == "contact_opportunity"]
    assert any(f"id={opp.id}" in e["detail"] for e in opp_events)
    assert rows(store, SEED)[h]["status"] == "fired"
