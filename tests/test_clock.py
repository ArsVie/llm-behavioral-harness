"""Virtual clock tests (W-E1)."""

import pytest

from harness.clock import VirtualClock


def test_no_backwards_jumps():
    c = VirtualClock(t_h=100.0)
    with pytest.raises(ValueError):
        c.advance_hours(-1.0)
    with pytest.raises(ValueError):
        c.advance_to_day(2)
