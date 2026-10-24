"""Synthetic user tests (W-E1)."""

from harness.synth_user import SyntheticUser


def test_bad_month_distinct_from_good():
    good = SyntheticUser.good_month(days=5)
    bad = SyntheticUser.bad_month(days=5)
    assert good.message_for(0) != bad.message_for(0)
