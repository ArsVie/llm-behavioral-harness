"""WS-D (reduced) -- structural prompt-cache order tests.

Caching here is structural: request N+1 is a byte-identical extension of
request N, with the stable prefix (system + tools + history) never rewritten
and the volatile runtime context appended as the LAST message.

    system   = core | persona                    (STABLE prefix)
    messages = [history..., user request, STATE CARD]   <- volatile tail

``assemble_snapshot`` keeps the legacy full 3-tier string for aux/experiment
callers, as a byte-identical decomposition of the two parts.
"""

from datetime import datetime, timezone

from harness.anchor import RealTimeAnchor
from harness.prompts import MEMORIES_HEADER
from harness.assembler import (
    AFFECTIVE_HEADER,
    AGENDA_HEADER,
    BEHAVIORAL_HEADER,
    CURRENT_INTENT_HEADER,
    TEMPORAL_HEADER,
    assemble_snapshot,
    build_context_messages,
    render_day_start_block,
    render_state_card,
)
from harness.domain import (
    AgendaItem,
    CompanionSnapshot,
    CurrentActivity,
    EpisodicMemory,
    GenerationControls,
    LifeArc,
    MemoryContext,
    MemoryKind,
    PersonaProfile,
    ProactiveIntent,
    Turn,
)
from harness.prompts import render_popup_block
from tests.helpers.domain_builders import sample_brief, sample_prompt_brief

#: Anchor fixture: 2026-08-15T13:30:00Z at t_h 7.5 in America/Chihuahua
#: (UTC-6 in August) → t_h 27.0 is 03:00 local, Sunday, virtual day 1.
G3_EPOCH0_S = datetime(2026, 8, 15, 13, 30, 0, tzinfo=timezone.utc).timestamp()


def _anchor() -> RealTimeAnchor:
    return RealTimeAnchor(epoch0_s=G3_EPOCH0_S, t_h0=7.5, tz="America/Chihuahua")


def _agenda_items() -> tuple:
    return (
        AgendaItem("ag_0", 25.5, 26.5, "agenda item 0", "arc", "arc_1", 0.8, "planned"),
        AgendaItem("ag_1", 26.5, 27.5, "agenda item 1", "arc", "arc_1", 0.8, "planned"),
    )


def _arcs() -> tuple:
    return tuple(
        LifeArc(
            id=f"arc_{i}", name=f"learning {n}", interest=n,
            started_day=1, progress=0.4, status="active",
            next_intention="practice the fundamentals",
        )
        for i, n in enumerate(["pottery", "photography", "chess"])
    )


def _episodes() -> tuple:
    return tuple(
        EpisodicMemory(
            id=f"ep_{i}", summary=f"episode summary {i}",
            category=MemoryKind.USER_FACT, occurred_at_t_h=10.0,
            created_at_t_h=12.0, importance=0.6, access_count=0,
            last_accessed_t_h=None, affect=None, source_session_id="day-0",
            source_turn_ids=(i,), verbatim_anchors=(f"anchor {i}",), tags=("x",),
        )
        for i in range(1, 4)
    )


def _snapshot(rich: bool = True) -> CompanionSnapshot:
    return CompanionSnapshot(
        persona=PersonaProfile(name="Nova", core="CORE TEXT.", interests=(), routines=()),
        current_behavior=sample_brief(),
        current_activity=CurrentActivity(t_h=10.5, item=None, description="practice pottery"),
        agenda=_agenda_items() if rich else (),
        life_arcs=_arcs() if rich else (),
        memory_context=MemoryContext(
            recent_turns=(Turn("user", "hi", 9.0), Turn("assistant", "hello", 9.1)),
            session_context=(),
            episodes=_episodes() if rich else (),
            user_model=None,
            evidence_anchors=(),
        ),
        recent_conversation=(Turn("user", "hi", 9.0), Turn("assistant", "hello", 9.1)),
        proactive_intent=ProactiveIntent(
            id="pi_1", reason="schedule", source_type="agenda_item",
            source_id="ag_1", hook="Agenda: pottery class (14.0-15.5h)",
            created_t_h=10.0, valid_until_t_h=13.0, salience=0.5,
            evidence="agenda_item:ag_1",
        ) if rich else None,
    )


def _controls() -> GenerationControls:
    return GenerationControls(
        response_delay_s=3.0, closing_tendency=0.3, initiative_factor=0.6,
        closing_guidance="End the conversation warmly when it winds down.",
        max_tokens=128,
    )


def _recent_turns(n: int = 4) -> list[dict]:
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}"}
        for i in range(n)
    ]


# --- (a) stable-prefix byte identity across turns and across conversations ---


# --- (b) volatile state differs between turns and appears at the TAIL ---


#: Every section header the assembled request can carry.
_ALL_HEADERS = (
    AGENDA_HEADER, TEMPORAL_HEADER, AFFECTIVE_HEADER, BEHAVIORAL_HEADER,
    CURRENT_INTENT_HEADER, MEMORIES_HEADER,
)


def test_the_layout_loses_no_content_and_duplicates_none():
    """Content preservation across the three scopes, with no overlap.

    Nothing was dropped and nothing is sent twice: every section lives in
    exactly one scope.
    """
    snap = _snapshot(rich=True)
    controls = _controls()
    brief = sample_prompt_brief()
    popup = render_popup_block("EVENT: pottery class starts in 10 minutes")
    legacy = assemble_snapshot(
        snap, controls=controls, prompt_brief=brief, popup=popup,
    )
    system, messages = build_context_messages(
        snapshot=snap, recent_turns=[], user_request=None,
        t_h=27.0, anchor=_anchor(),
    )
    scopes = {
        "system": system,
        "day_start": render_day_start_block(snap),
        "card": render_state_card(snap, controls=controls, prompt_brief=brief),
    }
    for header in _ALL_HEADERS:
        if header not in legacy:
            continue
        holders = [name for name, text in scopes.items() if header in text]
        assert holders, f"{header!r} was dropped entirely"
        assert len(holders) == 1, f"{header!r} is sent twice: {holders}"
# The stable system is still the byte-identical prefix of the legacy prompt:
# nothing in the persona/rules core moved.
    assert legacy.startswith(system)
