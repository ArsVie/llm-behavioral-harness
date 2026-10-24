"""Assembler tests: system prompt shape, CompanionSnapshot assembly, and the
3-tier context (stable core / day-start block / state card)."""

import dataclasses

from engine.types import PHASE_FRACTIONS
from harness.behavior import BehaviorDirective, BehaviorTrace
from harness.behavior import _render_brief
from harness.domain import (
    AgendaItem,
    BehaviorBrief,
    CompanionSnapshot,
    CurrentActivity,
    EpisodicMemory,
    LifeArc,
    MemoryContext,
    MemoryKind,
    ProactiveIntent,
    Turn,
)
from tests.helpers.domain_builders import nova_persona, sample_brief

PHASE_LABELS = {p[0] for p in PHASE_FRACTIONS}


def _directive(**overrides) -> BehaviorDirective:
    base = BehaviorDirective(
        valence=0.5, energy=0.7, momentum=0.1, reactivity=0.5, warmth=0.8,
        expressiveness=0.6, playfulness=0.5, reflectiveness=0.4,
        initiative=0.6, response_length_scale=1.0, response_delay_s=3.0,
        closing_tendency=0.3,
        prompt_brief=_render_brief(valence=0.5, energy=0.7, momentum=0.1,
                                   warmth=0.8, playfulness=0.5, reflectiveness=0.4),
        trace=BehaviorTrace(phase_label="menstrual", hormonal_gain=1.2,
                            event_memory=0.3, endogenous_tone=-0.2, mood_delta=0.1),
    )
    return dataclasses.replace(base, **overrides)


# CompanionSnapshot assembly


def _activity() -> CurrentActivity:
    return CurrentActivity(t_h=10.5, item=None, description="practice pottery")


def _arcs(n: int = 3) -> tuple[LifeArc, ...]:
    names = ["pottery", "photography", "chess", "running", "drawing"]
    return tuple(
        LifeArc(
            id=f"arc_{i}",
            name=f"learning {names[i]}",
            interest=names[i],
            started_day=1,
            progress=0.4,
            status="active",
            next_intention="practice the fundamentals",
        )
        for i in range(min(n, len(names)))
    )


def _agenda_items(n: int = 2) -> tuple[AgendaItem, ...]:
    return tuple(
        AgendaItem(
            id=f"ag_{i}",
            start_t_h=25.5 + i,
            end_t_h=26.5 + i,
            activity=f"agenda item {i}",
            source_type="arc",
            source_id="arc_1",
            salience=0.8,
            status="planned",
        )
        for i in range(n)
    )


def _episodes(n: int = 3) -> tuple[EpisodicMemory, ...]:
    return tuple(
        EpisodicMemory(
            id=f"ep_{i}",
            summary=f"episode summary {i}",
            category=MemoryKind.USER_FACT,
            occurred_at_t_h=10.0,
            created_at_t_h=12.0,
            importance=0.6,
            access_count=0,
            last_accessed_t_h=None,
            affect=None,
            source_session_id="day-0",
            source_turn_ids=(i,),
            verbatim_anchors=(f"anchor {i}",),
            tags=("x",),
        )
        for i in range(1, n + 1)
    )


def _memory_context(n_episodes: int = 3) -> MemoryContext:
    return MemoryContext(
        recent_turns=(Turn("user", "hi", 9.0), Turn("assistant", "hello", 9.1)),
        session_context=(),
        episodes=_episodes(n_episodes),
        user_model=None,
        evidence_anchors=(),
    )


def _snapshot(
    *,
    intent: ProactiveIntent | None = None,
    arcs: tuple[LifeArc, ...] | None = None,
    agenda: tuple[AgendaItem, ...] | None = None,
    memory: MemoryContext | None = None,
    brief: BehaviorBrief | None = None,
    activity: CurrentActivity | None = None,
) -> CompanionSnapshot:
    return CompanionSnapshot(
        persona=nova_persona(),
        current_behavior=brief if brief is not None else sample_brief(),
        current_activity=activity if activity is not None else _activity(),
        agenda=agenda if agenda is not None else _agenda_items(),
        life_arcs=arcs if arcs is not None else _arcs(),
        memory_context=memory if memory is not None else _memory_context(),
        recent_conversation=(Turn("user", "hi", 9.0), Turn("assistant", "hello", 9.1)),
        proactive_intent=intent,
    )


def _intent(hook: str = "Agenda: pottery class (14.0-15.5h)") -> ProactiveIntent:
    return ProactiveIntent(
        id="pi_1",
        reason="schedule",
        source_type="agenda_item",
        source_id="ag_1",
        hook=hook,
        created_t_h=10.0,
        valid_until_t_h=13.0,
        salience=0.5,
        evidence="agenda_item:ag_1",
    )


# memory-as-data + behavioral isolation


# --- the state card is a stream row, appended only when its bytes change ---


def test_the_card_is_appended_only_when_its_bytes_change(monkeypatch):
    """An unchanged render appends nothing; a changed render appends one row."""
    from harness import session as session_mod

    appended: list[tuple] = []
    texts = iter(["card one", "card one", "card one", "card two"])
    monkeypatch.setattr(
        session_mod, "render_state_card", lambda *a, **k: next(texts)
    )

    s = session_mod.Session.__new__(session_mod.Session)
    s._conversation = None
    s._card_full = None
    s._card_day = None
    s._persist_message = lambda *a, **k: appended.append((a[0], a[1]))

    for _ in range(4):
        s._ensure_state_card(object(), None, day=0, t_h=1.0)
    assert appended == [("system", "card one"), ("system", "card two")]
    assert s._card_full == "card two"
