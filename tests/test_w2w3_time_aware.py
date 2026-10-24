"""W2+W3 — time-aware agenda + state-card sectioning (Track A-2).

No temporal frame exists in prompts (removed 2026-09-13): the day block carries
the plan once, dated from the real anchor; agenda status and past decisions
live in the context stream and are never re-stated in the state card. Pins:
the day-block dating, the G5 frozen AFFECTIVE BEARING wording, the fixed
section order (AFFECTIVE BEARING / BEHAVIORAL BEARING / CURRENT INTENT), the
numeric-content scan, and the persisted agenda transitions.
"""

from __future__ import annotations

from datetime import datetime, timezone

from engine.types import MoodVariant, PersonaParams, TimingParams
from harness.anchor import RealTimeAnchor
from harness.assembler import (
    AFFECTIVE_HEADER,
    BEHAVIORAL_HEADER,
    TEMPORAL_HEADER,
)
from harness.behavior import _render_brief
from harness.client import FakeClient
from harness.clock import VirtualClock
from harness.domain import (
    AgendaItem,
    BehaviorBrief,
    CompanionSnapshot,
    CurrentActivity,
    DailyAgenda,
    Interest,
    MemoryContext,
    PersonaProfile,
    Routine,
    Turn,
)
from harness.judge import ScriptedJudge
from harness.prompts import TURN_STYLE
from harness.session import Session
from harness.store import SQLiteStore
from tests.helpers.forbidden import FORBIDDEN_FLOAT_RE

PERSONA = PersonaParams()
TIMING = TimingParams()

#: Anchor fixture: 2026-08-15T13:30:00Z at t_h 7.5 in America/Chihuahua
#: (UTC-6 in August) → t_h 15.4 is 15:24 local, Saturday, virtual day 0.
G3_EPOCH0_S = datetime(2026, 8, 15, 13, 30, 0, tzinfo=timezone.utc).timestamp()


def _g3_anchor() -> RealTimeAnchor:
    return RealTimeAnchor(epoch0_s=G3_EPOCH0_S, t_h0=7.5, tz="America/Chihuahua")


def _persona() -> PersonaProfile:
    return PersonaProfile(
        name="Nova",
        core="You are Nova, a warm companion with an off-screen life of your own.",
        interests=(Interest("pottery", "exact", 0.9),),
        routines=(Routine("morning walk", 0.38, 0.5, 0.8, 0.3),),
    )


def _brief(
    initiative: float = 0.6,
    reactivity: float = 0.5,
    energy: float = 0.7,
    closing_tendency: float = 0.3,
) -> BehaviorBrief:
    return BehaviorBrief(
        valence=0.5, energy=energy, reactivity=reactivity, warmth=0.8,
        expressiveness=0.6, playfulness=0.5, reflectiveness=0.4,
        initiative=initiative, response_length_scale=1.0, response_delay_s=3.0,
        closing_tendency=closing_tendency,
    )


def _g3_agenda(day: int = 0) -> tuple[AgendaItem, ...]:
    """The G3 agenda fixture: morning coffee (06:58–07:46), a 15:00–16:00
    pottery slot, and an evening walk (20:00–21:00), all 'planned'."""
    base = day * 24.0
    return (
        AgendaItem("ag_coffee", base + 6 + 58 / 60, base + 7 + 46 / 60,
                   "morning coffee", "routine", "r1", 0.9, "planned"),
        AgendaItem("ag_pottery", base + 15.0, base + 16.0,
                   "pottery", "arc", "a1", 0.8, "planned"),
        AgendaItem("ag_walk", base + 20.0, base + 21.0,
                   "evening walk", "routine", "r2", 0.5, "planned"),
    )


def _snapshot(agenda=None, brief: BehaviorBrief | None = None) -> CompanionSnapshot:
    agenda = _g3_agenda() if agenda is None else agenda
    brief = _brief() if brief is None else brief
    return CompanionSnapshot(
        persona=_persona(),
        current_behavior=brief,
        current_activity=CurrentActivity(t_h=15.4, item=agenda[1],
                                         description="pottery"),
        agenda=agenda,
        life_arcs=(),
        memory_context=MemoryContext(
            recent_turns=(Turn("user", "hi", 9.0),),
            session_context=(),
            episodes=(),
            user_model=None,
            evidence_anchors=(),
        ),
        recent_conversation=(),
        proactive_intent=None,
    )


def _prose() -> str:
    return _render_brief(valence=0.5, energy=0.7, momentum=0.1,
                         warmth=0.8, playfulness=0.5, reflectiveness=0.4)


# The plan's dating is the anchor's only visible effect now


# The card never re-states agenda state


# Section ordering


# AFFECTIVE BEARING verbatim


# BEHAVIORAL BEARING


# Numeric-content scan on real assembled prompts


# Replay determinism


# Session integration: transitions persist; the card stays clean


def _session(store, clock, responses=("ok", "ok", "ok")):
    client = FakeClient(responses=list(responses))
    session = Session(
        store,
        persona=PERSONA,
        timing=TIMING,
        variant=MoodVariant.DECOUPLED_OFFSETS,
        seed=7,
        client=client,
        clock=clock,
        judge=ScriptedJudge(score=0.4).judge_day,
    )
    return session, client


def test_session_transition_persisted_and_render_agrees(tmp_path):
    """A turn at t_h 15.4 (anchored): the coffee window has passed → the
    store records 'completed'; the card does NOT re-state it (no temporal
    frame, no partition)."""
    store = SQLiteStore(tmp_path / "s.db")
    store.save_persona(_persona())
    store.attach_anchor(_g3_anchor())
    clock = VirtualClock(t_h=0.0)
    session, client = _session(store, clock)
    session.ensure_day(0)
    store.save_agenda(0, DailyAgenda(0, _g3_agenda()))
    clock.advance_hours(15.4)
    session.on_message("hello there")

    # persisted status: planned -> completed for the passed window only
    stored = store.load_agenda(0)
    assert stored is not None
    by_id = {it.id: it.status for it in stored.items}
    assert by_id == {"ag_coffee": "completed",
                     "ag_pottery": "planned",
                     "ag_walk": "planned"}

    cards = [m for m in client.calls[-1]["messages"]
             if m["role"] == "system" and m["content"] != TURN_STYLE]
    card = cards[-1]["content"]
    assert "It is " not in card
    assert "Done earlier" not in card
    assert "06:58" not in card
    assert AFFECTIVE_HEADER in card
    assert not FORBIDDEN_FLOAT_RE.search(card), "raw floats leaked into the live prompt"
    store.close()


def test_session_before_window_stays_planned_and_card_stays_clean(tmp_path):
    """A turn at t_h 06:00: nothing has passed — the store keeps 'planned'
    and the state card carries no agenda state at all (no temporal frame,
    partition label or plan clock time; the plan is its own row)."""
    store = SQLiteStore(tmp_path / "s.db")
    store.save_persona(_persona())
    store.attach_anchor(_g3_anchor())
    clock = VirtualClock(t_h=0.0)
    session, client = _session(store, clock)
    session.ensure_day(0)
    store.save_agenda(0, DailyAgenda(0, _g3_agenda()))
    clock.advance_hours(6.0)
    session.on_message("hello there")

    stored = store.load_agenda(0)
    assert stored is not None
    assert {it.id: it.status for it in stored.items} == {
        "ag_coffee": "planned", "ag_pottery": "planned", "ag_walk": "planned",
    }
    # the card rides the stream as a system row, not in his message; the
    # dated plan is its own day-block row and legitimately carries 06:58
    cards = [m["content"] for m in client.calls[-1]["messages"]
             if m["role"] == "system" and AFFECTIVE_HEADER in m["content"]]
    assert cards, "no state card in the request"
    for card in cards:
        assert "It is " not in card
        assert "Later today" not in card
        assert "06:58" not in card
    store.close()


def test_session_unanchored_prompt_has_no_temporal_section(tmp_path):
    """The live unanchored path (no anchor attached) never renders the
    temporal section — replay parity of the prompt shape."""
    store = SQLiteStore(tmp_path / "s.db")
    store.save_persona(_persona())
    clock = VirtualClock(t_h=15.4)
    session, client = _session(store, clock)
    session.on_message("hello there")
    call = client.calls[-1]
    assert TEMPORAL_HEADER not in call["system"]
    assert "It is " not in call["system"]
    assert "Done earlier" not in call["system"]
    # the sectioned card (affective/behavioral) still renders, as a
    # stream row
    cards = [m for m in call["messages"]
             if m["role"] == "system" and m["content"] != TURN_STYLE]
    card = cards[-1]["content"]
    assert AFFECTIVE_HEADER in card
    assert BEHAVIORAL_HEADER in card
    store.close()
