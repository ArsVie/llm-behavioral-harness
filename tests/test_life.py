"""Tests for harness/life.py: arc seeding, agenda generation, step_life and replenishment."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path


from engine.rng import stream_rng

from harness import domain
from harness.life import (
    LIFE_STREAM,
    DAY_HOURS,
    LifeStore,
    current_activity_now,
    generate_agenda,
    init_life,
    step_life,
)
from tests.helpers.life import life_persona, run_life_days

#: Fixed seed for the 30-day core simulation.
CORE_SEED = 14


# Seam-faithful fake store (JSON-persisted so reopen reproduces state)

class FakeLifeStore:
    """§15 store-seam subset for life.py, flushed to a JSON file per write."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._arcs: dict[str, domain.LifeArc] = {}
        self._agendas: dict[int, dict[str, domain.AgendaItem]] = {}
        if self.path.exists():
            self._load()

    # -- persistence -------------------------------------------------------
    def _load(self) -> None:
        data = json.loads(self.path.read_text())
        for raw in data.get("arcs", []):
            arc = domain.LifeArc(**raw)
            self._arcs[arc.id] = arc
        for day_str, items in data.get("agendas", {}).items():
            self._agendas[int(day_str)] = {
                it["id"]: domain.AgendaItem(**it) for it in items
            }

    def _flush(self) -> None:
        payload = {
            "arcs": [dataclasses.asdict(a) for a in self._arcs.values()],
            "agendas": {
                str(day): [dataclasses.asdict(it) for it in items.values()]
                for day, items in self._agendas.items()
            },
        }
        self.path.write_text(json.dumps(payload, sort_keys=True))

    # -- arc ops (seam) ----------------------------------------------------
    def upsert_life_arc(self, arc: domain.LifeArc) -> None:
        self._arcs[arc.id] = arc
        self._flush()

    def get_life_arc(self, arc_id: str) -> domain.LifeArc | None:
        return self._arcs.get(arc_id)

    def list_life_arcs(self, status: str | None = None) -> list[domain.LifeArc]:
        arcs = list(self._arcs.values())
        if status is not None:
            arcs = [a for a in arcs if a.status == status]
        return arcs

    def update_life_arc_status(self, arc_id: str, status: str) -> None:
        self._arcs[arc_id] = dataclasses.replace(self._arcs[arc_id], status=status)
        self._flush()

    # -- agenda ops (seam) -------------------------------------------------
    def save_agenda(self, day: int, agenda: domain.DailyAgenda) -> None:
        self._agendas[day] = {it.id: it for it in agenda.items}
        self._flush()

    def load_agenda(self, day: int) -> domain.DailyAgenda | None:
        items = self._agendas.get(day)
        if items is None:
            return None
        return domain.DailyAgenda(day=day, items=tuple(items.values()))

    def update_agenda_item_status(self, item_id: str, status: str) -> None:
        for items in self._agendas.values():
            if item_id in items:
                items[item_id] = dataclasses.replace(items[item_id], status=status)
                self._flush()
                return
        raise KeyError(item_id)

    def list_agenda_items(
        self, day: int | None = None, status: str | None = None
    ) -> list[domain.AgendaItem]:
        items: list[domain.AgendaItem] = []
        for d, its in self._agendas.items():
            if day is not None and d != day:
                continue
            items.extend(its.values())
        if status is not None:
            items = [it for it in items if it.status == status]
        return items

    def close(self) -> None:
        self._flush()


# Fixtures

def _store(tmp_path: Path) -> FakeLifeStore:
    return FakeLifeStore(tmp_path / "life_store.json")


def _simulate(seed: int, persona: domain.PersonaProfile, store: "LifeStore",
              days: int = 30, start_day: int = 1):
    """Run init_life + days of generate_agenda/step_life; return live state."""
    arcs = init_life(seed, persona, store, start_day=start_day)
    agendas: dict[int, domain.DailyAgenda] = {}
    results: dict[int, object] = {}
    for day in range(start_day, start_day + days):
        rng = stream_rng(seed, LIFE_STREAM, day)
        agenda = generate_agenda(day, persona, arcs, store, rng)
        result = step_life(day, persona, arcs, agenda, store, rng)
        arcs = result.updated_arcs
        agendas[day] = result.agenda
        results[day] = result
    return arcs, agendas, results


def _day_start(day: int) -> float:
    return day * DAY_HOURS


#: Alias for current_activity_now under test.
life_now = current_activity_now


# init_life

# generate_agenda

# step_life

# Core 30-day simulation

def test_reload_reproduces_persistent_state_real_store(tmp_path):
    """The same restart/reload contract against the real SQLiteStore."""
    from harness.store import SQLiteStore

    persona = life_persona()
    path = tmp_path / "life_real.db"

    store1 = SQLiteStore(path)
    arcs, agendas, _ = _simulate(CORE_SEED, persona, store1, days=30)
    store1.close()

    # --- restart: new store instance over the same file ---
    store2 = SQLiteStore(path)
    # Compare state as id-keyed maps and sort by id; persistence
    # preserves state, not list order.
    reloaded_arcs = sorted(store2.list_life_arcs(), key=lambda a: a.id)
    arcs_sorted = sorted(arcs, key=lambda a: a.id)
    assert {a.id: a for a in reloaded_arcs} == {a.id: a for a in arcs_sorted}
    assert store2.load_agenda(30) == agendas[30]
    for day in (1, 15, 30):
        stored_items = {it.id: it for it in store2.list_agenda_items(day=day)}
        assert stored_items == {it.id: it for it in agendas[day].items}

    # --- continuation determinism: day 31 from reloaded state == fresh run ---
    agenda31_reloaded = generate_agenda(31, persona, reloaded_arcs, store2,
                                        stream_rng(CORE_SEED, LIFE_STREAM, 31))
    step31_reloaded = step_life(31, persona, reloaded_arcs, agenda31_reloaded, store2,
                                stream_rng(CORE_SEED, LIFE_STREAM, 31))
    store2.close()

    store3 = SQLiteStore(tmp_path / "life_fresh.db")
    fresh_arcs, _, _ = _simulate(CORE_SEED, persona, store3, days=30)
    fresh_arcs = sorted(fresh_arcs, key=lambda a: a.id)
    agenda31_fresh = generate_agenda(31, persona, fresh_arcs, store3,
                                     stream_rng(CORE_SEED, LIFE_STREAM, 31))
    step31_fresh = step_life(31, persona, fresh_arcs, agenda31_fresh, store3,
                             stream_rng(CORE_SEED, LIFE_STREAM, 31))
    store3.close()

    assert agenda31_reloaded == agenda31_fresh
    assert step31_reloaded.updated_arcs == step31_fresh.updated_arcs
    assert step31_reloaded.agenda == step31_fresh.agenda


# RNG stream isolation

# arc start-time respect

def _late_arc() -> domain.LifeArc:
    """An arc that does not start until day 15 (used by the T1 tests)."""
    return domain.LifeArc(
        id="arc_late",
        name="learning pottery",
        interest="pottery",
        started_day=15,
        progress=0.1,
        status="active",
        next_intention="practice the fundamentals",
    )


# CurrentActivity resolves the active item at the current time

# transition_past_windows: planned items become completed as windows pass

def _transition_fixture(day: int = 0):
    base = _day_start(day)
    return domain.DailyAgenda(
        day=day,
        items=(
            domain.AgendaItem("ag_coffee", base + 6 + 58 / 60, base + 7 + 46 / 60,
                              "morning coffee", "routine", "r1", 0.9, "planned"),
            domain.AgendaItem("ag_pottery", base + 15.0, base + 16.0,
                              "pottery", "arc", "a1", 0.8, "planned"),
            domain.AgendaItem("ag_walk", base + 20.0, base + 21.0,
                              "evening walk", "routine", "r2", 0.5, "planned"),
        ),
    )


# arc replenishment

def test_replenishment_life_never_permanently_dies(tmp_path):
    """60 days: active arcs never reach 0 (the post-step spawn is certain),
    and replacement arcs actually appear with fresh ids."""
    persona = life_persona()
    store = _store(tmp_path)
    arcs, active_counts, _ = run_life_days(12345, persona, store, 60)
    assert 0 not in active_counts, "active life must never die"
    assert active_counts[-1] >= 1
    spawned = [a for a in arcs if a.id.endswith("_s0")]
    assert spawned, "replenishment must spawn replacement arcs"
    assert all(a.status in {"active", "completed", "abandoned"} for a in arcs)
    assert len({a.id for a in arcs}) == len(arcs)  # ids stay unique


def test_replenishment_not_every_completion_spawns(tmp_path):
    """Some below-minimum days roll and fail: replacements do not mirror
    completions one-for-one (NOT every completed arc creates another)."""
    persona = life_persona()
    store = _store(tmp_path)
    arcs = init_life(777, persona, store)
    below_min_days = 0
    spawn_days = 0
    for day in range(1, 121):
        agenda = generate_agenda(day, persona, arcs, store,
                                 stream_rng(777, LIFE_STREAM, day))
        result = step_life(day, persona, arcs, agenda, store,
                           stream_rng(777, LIFE_STREAM, day))
        # pre-spawn active count: today's spawned arc (if any) is excluded
        pre_spawn_active = [
            a for a in result.updated_arcs
            if a.status == "active" and not (a.id.endswith("_s0") and a.started_day == day)
        ]
        if len(pre_spawn_active) < 2:  # N_MIN_ACTIVE
            below_min_days += 1
        if any(a.id.endswith("_s0") and a.started_day == day for a in result.updated_arcs):
            spawn_days += 1
        arcs = result.updated_arcs
    assert below_min_days > spawn_days, (
        "every below-minimum day spawned — no failed rolls"
    )


def test_replenishment_candidates_descendant_and_fresh(tmp_path):
    """Replacement arcs come from completed arcs or fresh interests; an
    interest with an active arc is never duplicated."""
    persona = life_persona()
    store = _store(tmp_path)
    arcs = init_life(999, persona, store)
    for day in range(1, 61):
        agenda = generate_agenda(day, persona, arcs, store,
                                 stream_rng(999, LIFE_STREAM, day))
        result = step_life(day, persona, arcs, agenda, store,
                           stream_rng(999, LIFE_STREAM, day))
        arcs = result.updated_arcs
        active_interests = [a.interest for a in arcs if a.status == "active"]
        assert len(active_interests) == len(set(active_interests)), (
            f"day {day}: two active arcs on the same interest"
        )
    all_arcs = store.list_life_arcs()
    persona_interests = {i.name for i in persona.interests}
    spawned = [a for a in all_arcs if a.id.endswith("_s0")]
    assert spawned
    for s in spawned:
        assert s.interest in persona_interests  # interests stay on-persona
        assert s.status in {"active", "completed", "abandoned"}
        assert s.next_intention and s.started_day <= 60
    completed_interests = {a.interest for a in all_arcs if a.status == "completed"}
    assert any(s.interest in completed_interests for s in spawned), (
        "expected at least one descendant of a completed arc"
    )
    assert any(s.interest not in completed_interests for s in spawned), (
        "expected at least one fresh-interest replacement"
    )


def test_replenishment_meaningful_events_change_trajectory(tmp_path):
    """Meaningful recent companion events raise the spawn probability."""
    from harness.store import SQLiteStore

    persona = life_persona()

    seed = 1  # a seed whose run has days with exactly one arc active

    def run(good_events: bool) -> list[int]:
        store = SQLiteStore(tmp_path / f"boost_{good_events}.db")
        arcs = init_life(seed, persona, store)
        spawn_days: list[int] = []
        for day in range(1, 61):
            if good_events and day > 1:
                store.log_event(day - 1, (day - 1) * 24.0 + 23.0, "day_finalized",
                                "score=0.750 shadow=False")
            agenda = generate_agenda(day, persona, arcs, store,
                                     stream_rng(seed, LIFE_STREAM, day))
            result = step_life(day, persona, arcs, agenda, store,
                               stream_rng(seed, LIFE_STREAM, day))
            arcs = result.updated_arcs
            for a in result.updated_arcs:
                if a.id.endswith("_s0") and a.started_day == day:
                    spawn_days.append(day)
        store.close()
        return spawn_days

    plain = run(False)
    boosted = run(True)
    assert plain and boosted
    assert plain != boosted, "good recent days must change the spawn trajectory"
