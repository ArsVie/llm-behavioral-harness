"""AFK-bomb reachability — the decide leg must be reachable when he is away.

Live defect the re-arm exists for (``results/live-companion/companion.db``,
days 3/7/11, 2026-10-14 run): the last user turn was long before the window
opened, so ``anchor + SHORT_AFK_H`` was ALREADY PAST when the inform leg opened
the decide phase. ``next_trigger_t_h`` only offers strictly-future deadlines, so
the bomb dropped out of the park; the next wake was the window close, where
``decide_status_at`` checks the backstop FIRST and answered ``forced``. The
decide leg never ran, the forced reason ("missed it entirely, the window
closed") was recorded as a server verdict, and the memory pipeline promoted
that machine sentence into recalled experience.

Pure-machine tests here; the session-level arming test lives in
``tests/test_negotiation_state.py`` (session fixtures).
"""

from __future__ import annotations

import pytest

from harness.negotiation_contract import NegotiationPhase, SHORT_AFK_H
from harness.negotiation_state import (
    AFK_ARM_GRACE_H,
    NegotiationState,
    arm_afk_deadline,
    decide_status_at,
    next_trigger_t_h,
)

#: Live d3 numbers: ag_3_i_alternative music.
LIVE_ANCHOR = 91.41591155131658      # last user turn
LIVE_START, LIVE_END = 91.75, 92.50  # window
LIVE_INFORM = 91.75                  # the inform leg opened the decide phase here


def _decide_state(*, afk: float | None, last_decide_at: float,
                  start: float = LIVE_START, end: float = LIVE_END):
    return NegotiationState(
        item_id="ag_3_i_alternative music",
        activity="a couple of albums on shuffle",
        source_type="interest",
        start_t_h=start,
        end_t_h=end,
        salience=0.8,
        phase=NegotiationPhase.DECIDE.value,
        informed=True,
        turns_to_decide=0,
        afk_deadline_t_h=afk,
        last_decide_at_t_h=last_decide_at,
        delay_count=0,
    )


def test_stale_bomb_without_rearm_is_unreachable():
    """The trap: a past deadline drops out of the park, the close wake forces."""
    st = _decide_state(afk=LIVE_ANCHOR + SHORT_AFK_H, last_decide_at=LIVE_INFORM)
    assert next_trigger_t_h(st, LIVE_INFORM) == pytest.approx(LIVE_END)
    assert decide_status_at(st, now=LIVE_END, companion_turn=False) == "forced"


def test_arm_clamps_a_stale_anchor_past_the_opening_instant():
    deadline = arm_afk_deadline(LIVE_ANCHOR, now=LIVE_INFORM, end_t_h=LIVE_END)
    assert deadline == pytest.approx(LIVE_INFORM + AFK_ARM_GRACE_H)
    assert deadline > LIVE_INFORM


def test_armed_bomb_is_visible_to_the_park_and_due_at_the_next_wake():
    deadline = arm_afk_deadline(LIVE_ANCHOR, now=LIVE_INFORM, end_t_h=LIVE_END)
    st = _decide_state(afk=deadline, last_decide_at=LIVE_INFORM)
    wake = next_trigger_t_h(st, LIVE_INFORM)
    assert wake is not None and wake < LIVE_END
    assert decide_status_at(st, now=wake, companion_turn=False) == "due"


def test_arm_keeps_a_fresh_anchor_untouched():
    """He spoke inside the window: the bomb keeps its ordinary timing."""
    anchor = LIVE_START + 0.05
    deadline = arm_afk_deadline(anchor, now=LIVE_INFORM, end_t_h=LIVE_END)
    assert deadline == pytest.approx(anchor + SHORT_AFK_H)


def test_arm_without_an_open_conversation_is_due_at_the_next_wake():
    """No conversation = he is away by definition; the mention still decides."""
    deadline = arm_afk_deadline(None, now=LIVE_INFORM, end_t_h=LIVE_END)
    assert deadline == pytest.approx(LIVE_INFORM + AFK_ARM_GRACE_H)


def test_arm_refuses_when_nothing_fits_before_the_close():
    assert arm_afk_deadline(
        LIVE_ANCHOR, now=LIVE_END - 1e-9, end_t_h=LIVE_END
    ) is None


def test_a_forced_close_still_wins_when_the_bomb_was_refused():
    """No armable deadline: today's backstop behaviour is preserved."""
    st = _decide_state(afk=None, last_decide_at=LIVE_INFORM)
    assert next_trigger_t_h(st, LIVE_INFORM) == pytest.approx(LIVE_END)
    assert decide_status_at(st, now=LIVE_END, companion_turn=False) == "forced"
