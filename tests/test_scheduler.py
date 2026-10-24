"""Scheduler + proactive firing tests (W-E2)."""

import numpy as np
import pytest

import sim.run_events as run_events
from engine.types import PersonaParams, TimingParams
from harness.clock import VirtualClock
from harness.client import FakeClient
from harness.judge import ScriptedJudge
from harness.scheduler import (
    STATE_FACTOR_BOUNDS,
    ProactiveSchedule,
    plan_proactive_events,
)
from harness.session import Session
from harness.store import SQLiteStore

PERSONA = PersonaParams()
TIMING = TimingParams()
SEED = 777


# --- restart regression: next_pending surfaces overdue pending events ---


def _schedule(*hours):
    return ProactiveSchedule(event_hours=np.asarray(list(hours), dtype=float))


# --- timing feedback: A(score_{d-1}) · I(t) enters the hazard ---


def _daily_row(day, *, M=6, mu=0.0, eta=0.0, phase_label="phase_a"):
    return {
        "day": day, "M": M, "m": 0.0, "g": 0.7, "p": 0.5, "arg": 0.0,
        "mu": mu, "eta": eta, "cycle_day": float(day), "phase_label": phase_label,
        "seed": SEED, "score": None,
    }


def test_fire_proactive_creates_proactive_message(tmp_path):
    from engine.types import MoodVariant
    store = SQLiteStore(tmp_path / "s.db")
    client = FakeClient(responses=["proactive hello!"])
    session = Session(
        store,
        persona=PERSONA,
        timing=TIMING,
        variant=MoodVariant.DECOUPLED_OFFSETS,
        seed=SEED,
        client=client,
        clock=VirtualClock(t_h=10.0),
        judge=ScriptedJudge(score=0.5).judge_day,
    )
    result = session.fire_proactive()
    assert result.reply == "proactive hello!"
    turns = [m for m in store.messages_for_day(0) if m["role"] != "system"]
    assert len(turns) == 1
    assert turns[0]["role"] == "assistant"
    assert turns[0]["proactive"] == 1
# fresh transcript → stable system + state-card tail (the tail user message
# always rides along, so the system-only normalization never triggers)
    last_call = client.calls[-1]
    assert last_call["messages"][-1]["role"] == "system"


def test_fire_proactive_validates_reason(tmp_path):
    from engine.types import MoodVariant
    store = SQLiteStore(tmp_path / "s.db")
    session = Session(
        store,
        persona=PERSONA,
        timing=TIMING,
        variant=MoodVariant.DECOUPLED_OFFSETS,
        seed=SEED,
        client=FakeClient(),
        clock=VirtualClock(t_h=10.0),
        judge=ScriptedJudge(score=0.5).judge_day,
    )
    with pytest.raises(ValueError, match="reason"):
        session.fire_proactive(reason="nagging")


def test_session_with_schedule_end_to_end(tmp_path):
    """Clock advance → due proactive events fire in order."""
    from engine.types import MoodVariant
    store = SQLiteStore(tmp_path / "s.db")
    client = FakeClient(responses=[f"proactive #{i}" for i in range(20)])
    clock = VirtualClock(t_h=8.0)
    session = Session(
        store,
        persona=PERSONA,
        timing=TIMING,
        variant=MoodVariant.DECOUPLED_OFFSETS,
        seed=SEED,
        client=client,
        clock=clock,
        judge=ScriptedJudge(score=0.5).judge_day,
    )
    schedule = ProactiveSchedule.plan(5, SEED, PERSONA, TIMING)
    # advance through day 0: fire whatever is due
    clock.advance_hours(16.0)  # to 24:00
    due = schedule.due_at(clock.now_h())
    for t in due:
        if t > clock.now_h():
            clock.advance_hours(t - clock.now_h())
        session.fire_proactive()
        schedule.mark_fired(t)
    assert len(due) > 0
    proactives = store.conn.execute(
        "SELECT COUNT(*) AS n FROM messages WHERE proactive = 1"
    ).fetchone()["n"]
    assert proactives == len(due)
    store.close()


# --- latent state → timing coupling ---

# The day's state vector (E, S, R, A) derives from the day's
# BehaviorDirective via the harness.session seam; STRUCTURED_NO_STATE's neutral patch collapses it to STATE_NEUTRAL (factor 1.0).

B5_SEEDS = (5001, 5002, 5003, 5004, 5005)
#: 90 days ≈ three 28-day cycles, enough to sample the mood/cycle
#: extremes the coupling operates on.
B5_DAYS = 90
B5_PHASES = ("menstrual", "follicular", "ovulatory", "luteal_early", "luteal_late")


def _stateful_rows(days: int, seed: int) -> dict[int, dict]:
    """Deterministic daily rows with day-to-day latent-state variation:
    mood M wanders 2..10, hormonal gain g 0.7..1.0, real cycle phases."""
    rows = {}
    for d in range(days):
        rows[d] = {
            "day": d,
            "M": 2 + (d * 7 + seed * 3) % 9,
            "m": 0.0,
            "g": 0.7 + 0.05 * ((d * 3 + seed) % 7),
            "p": 0.5,
            "arg": 0.0,
            "mu": 0.0,
            "eta": 0.0,
            "cycle_day": float(d % 28),
            "phase_label": B5_PHASES[(d // 6) % 5],
            "seed": seed,
            "score": None,
        }
    return rows


def _store_with_state(days: int, seed: int):
    from tests.helpers import SeamStore

    store = SeamStore()
    for d, row in _stateful_rows(days, seed).items():
        store.save_daily_state(d, row)
    return store


def _engine_store(days: int, seed: int):
    """A store populated with REAL engine day records (sim.run_daily —
    deterministic, engine.rng only: init_rng + day_rng, the reserved streams)."""
    from sim.run_daily import run
    from engine.types import MoodVariant
    from tests.helpers import SeamStore

    result = run(days, seed, MoodVariant.DECOUPLED_OFFSETS, PERSONA)
    store = SeamStore()
    for r in result.records:
        store.save_daily_state(r.t, {"day": r.t, "M": r.M, "m": r.m, "g": r.g,
                                     "p": r.p, "arg": r.arg, "mu": r.mu,
                                     "eta": r.eta, "cycle_day": r.cycle_day,
                                     "phase_label": r.phase_label,
                                     "seed": r.seed, "score": None})
    return store


def test_state_factors_shape_validated():
    with pytest.raises(ValueError, match="state_factors"):
        run_events.run(B5_DAYS, SEED, state_factors=np.ones(B5_DAYS + 1))


def test_plan_and_persist_applies_state_coupling():
    """The store-backed live path couples state by default: populated store ⇒
    real factors and the 'state' hazard component; empty store ⇒ all-1.0
    factors (byte-identical event hours)."""
    store = _engine_store(B5_DAYS, SEED)
    sched = ProactiveSchedule.plan_and_persist(B5_DAYS, SEED, PERSONA, TIMING, store)
    assert sched.opportunities
    opp = next(iter(sched.opportunities.values()))
    assert "state" in opp.hazard_components
    assert STATE_FACTOR_BOUNDS[0] <= opp.hazard_components["state"] <= STATE_FACTOR_BOUNDS[1]

    empty = _store_with_state(0, SEED)
    sched_empty = ProactiveSchedule.plan_and_persist(B5_DAYS, SEED, PERSONA, TIMING, empty)
    assert np.array_equal(sched_empty.event_hours,
                          plan_proactive_events(B5_DAYS, SEED, PERSONA, TIMING))
