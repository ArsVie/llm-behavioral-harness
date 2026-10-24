"""Defensive branches that only fire on degenerate input."""

from __future__ import annotations

import pytest

from engine.types import TimingParams
from harness.behavior import derive_behavior
from harness.embeddings import cosine


def test_derive_behavior_rejects_a_non_positive_mood_scale():
    """A non-positive mood_scale is rejected instead of producing nonsense."""

    class _Record:
        M = 5
        phase_label = "follicular"
        mu = 0.0
        eta = 0.0
        g = 1.0
        m = 0.0

    for bad in (0, -1):
        with pytest.raises(ValueError, match="mood_scale"):
            derive_behavior(
                _Record(), TimingParams(), hour=12.0, mood_scale=bad
            )


@pytest.mark.parametrize("a,b", [
    ([0.0, 0.0], [1.0, 0.0]),
    ([1.0, 0.0], [0.0, 0.0]),
    ([0.0, 0.0], [0.0, 0.0]),
])
def test_cosine_of_a_zero_vector_is_zero_not_a_division_error(a, b):
    """An all-zero embedding degrades to 0.0 instead of raising."""
    assert cosine(a, b) == 0.0
