"""Schedule persistence tests (wave-1 A1): store round-trip + ProactiveSchedule bridge."""

from engine.types import PersonaParams, TimingParams
from harness.scheduler import (
    REASON_CHECK_IN,
    REASON_SCHEDULE,
    ProactiveSchedule,
)
from harness.store import SQLiteStore

PERSONA = PersonaParams()
TIMING = TimingParams()
SEED = 4242


def _events():
    return [
        {"t_h": 10.0, "day": 0, "reason": REASON_SCHEDULE},
        {"t_h": 26.5, "day": 1, "reason": REASON_SCHEDULE},
        {"t_h": 50.0, "day": 2, "reason": REASON_CHECK_IN},
    ]


def test_plan_and_persist_roundtrip(tmp_path):
    store = SQLiteStore(tmp_path / "s.db")
    schedule = ProactiveSchedule.plan_and_persist(5, SEED, PERSONA, TIMING, store)
    rows = store.conn.execute(
        "SELECT t_h, day, reason FROM schedule_events WHERE seed = ? ORDER BY t_h",
        (SEED,),
    ).fetchall()
    assert [r["t_h"] for r in rows] == [float(h) for h in schedule.event_hours]
    for r in rows:
        assert r["day"] == int(r["t_h"] // 24.0)
        assert r["reason"] == REASON_SCHEDULE
    assert schedule._fired == set()  # freshly planned: nothing fired yet
    assert schedule.next_pending(0.0) is not None
    store.close()


def test_replan_after_firing_does_not_refire(tmp_path):
    store = SQLiteStore(tmp_path / "s.db")
    schedule = ProactiveSchedule.plan_and_persist(5, SEED, PERSONA, TIMING, store)
    first = schedule.next_pending(0.0)
    assert first is not None
    schedule.mark_fired_persisted(first, fired_t_h=first + 0.1, seed=SEED, store=store)
    # re-plan the same horizon: the fired row must stay fired in the new schedule
    schedule2 = ProactiveSchedule.plan_and_persist(5, SEED, PERSONA, TIMING, store)
    assert first in schedule2._fired
    assert schedule2.next_pending(first) != first
    # and the store row itself is untouched (still 'fired')
    row = store.conn.execute(
        "SELECT status FROM schedule_events WHERE seed = ? AND t_h = ?",
        (SEED, first),
    ).fetchone()
    assert row["status"] == "fired"
    store.close()


def test_restore_resumes_without_replanning(tmp_path):
    store = SQLiteStore(tmp_path / "s.db")
    schedule = ProactiveSchedule.plan_and_persist(5, SEED, PERSONA, TIMING, store)
    first = schedule.next_pending(0.0)
    assert first is not None
    schedule.mark_fired_persisted(first, fired_t_h=first + 0.1, seed=SEED, store=store)
    restored = ProactiveSchedule.restore(SEED, store)
    assert sorted(restored.event_hours) == sorted(schedule.event_hours)
    assert first in restored._fired
    assert restored.next_pending(first) == schedule.next_pending(first)
    store.close()
