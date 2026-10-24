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


from harness.negotiation_contract import NegotiationPhase
from harness.negotiation_state import (
    NegotiationState,
    arm_afk_deadline,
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


def test_arm_refuses_when_nothing_fits_before_the_close():
    assert arm_afk_deadline(
        LIVE_ANCHOR, now=LIVE_END - 1e-9, end_t_h=LIVE_END
    ) is None
