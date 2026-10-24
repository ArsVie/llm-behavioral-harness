"""Gate tests: ``content_gate`` verifies groundedness against the store;
``context_gate`` checks quiet hours, cooldown and daily cap."""

from engine.types import TimingParams
from harness.domain import DailyAgenda
from harness.gates import content_gate, context_gate
from harness.proactive import IntentResolver, compose_hook
from harness.scheduler import REASON_SCHEDULE
from tests.helpers import SeamStore, agenda_item

TIMING = TimingParams()

AGENDA_HOUR = 14.0


def _store():
    return SeamStore()




def _seed_proactives(store, day: int, n: int) -> None:
    for i in range(n):
        store.add_message("assistant", f"p{i}", t_h=float(i), day=day, proactive=True)


def _grounded_intent(store, *, now_h=None, item=None):
    """A real intent from the resolver over a seeded agenda item."""
    now_h = AGENDA_HOUR if now_h is None else now_h
    item = item if item is not None else agenda_item(start=now_h, end=now_h + 1.0)
    store.save_agenda(0, DailyAgenda(0, (item,)))
    intent = IntentResolver(store).resolve(now_h + 0.1)
    assert intent is not None
    return intent


# ---- content_gate (groundedness) ----


def test_content_gate_none_intent():
    store = _store()
    decision = content_gate(None, store, now_h=AGENDA_HOUR)
    assert decision.allowed is False
    assert decision.code == "no_valid_reason"


def test_content_gate_source_superseded_abandoned_arc():
    store = _store()
    # A LifeArc-sourced intent.
    from dataclasses import replace
    from harness.domain import LifeArc
    arc = LifeArc(
        id="arc_pottery", name="pottery", interest="pottery",
        started_day=0, progress=0.3, status="active", next_intention="glaze",
    )
    store.upsert_life_arc(arc)
    base = _grounded_intent(store)
    intent = replace(
        base, source_type="arc", source_id=arc.id,
        hook=compose_hook(arc, REASON_SCHEDULE),
    )
    assert content_gate(intent, store, now_h=intent.created_t_h).allowed
    store.update_life_arc_status(arc.id, "abandoned")
    decision = content_gate(intent, store, now_h=intent.created_t_h)
    assert decision.allowed is False
    assert decision.code == "source_superseded"


# ---- context_gate ----


def test_context_gate_daily_cap():
    store = _store()
    _seed_proactives(store, day=0, n=TIMING.daily_cap)
    blocked = context_gate(
        14.0, day=0, store=store, timing=TIMING, last_fired_t_h=None
    )
    assert blocked.allowed is False
    assert blocked.code == "daily_cap"
    store.close()
