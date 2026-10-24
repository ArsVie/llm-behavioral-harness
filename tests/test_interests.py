"""Interest graph tests (A6): catalog structure, paths, samplers, reproducibility."""

import numpy as np
import pytest

from harness.interests import (
    InterestGraph,
)


def test_add_relation_validates_strength():
    g = InterestGraph()
    g.add_relation("a", "b", 0.5)
    with pytest.raises(ValueError):
        g.add_relation("a", "c", 1.5)
    with pytest.raises(ValueError):
        g.add_relation("a", "c", -0.1)
    assert "c" not in g.nodes()


def test_sample_exact_requires_hubs():
    g = InterestGraph()
    g.add_relation("a", "b", 0.5)
    with pytest.raises(ValueError):
        g.sample_exact(np.random.default_rng(1))
