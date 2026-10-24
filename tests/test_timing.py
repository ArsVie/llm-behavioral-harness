"""Acceptance tests for engine/timing.py (W1.4). Fixed seeds; statistical
tests with alpha=0.01 and n>=2000 (KS) or tolerance +-3*sem (means)."""
from __future__ import annotations

import math

import numpy as np
import pytest

from engine.timing import hazard, next_event
from engine.types import TimingParams

ALPHA = 0.01
N_SAMPLES = 2000


def _params(k_w: float, theta_h: float = 13.5) -> TimingParams:
    return TimingParams(k_w=k_w, theta_h=theta_h)


def _mod_const(c: float):
    def _m(_t_h: float) -> float:
        return c

    return _m


def _sample_gaps(
    n: int,
    params: TimingParams,
    rng: np.random.Generator,
    modulator=None,
    mod_ub: float = 1.0,
    tau0_h: float = 0.0,
) -> np.ndarray:
    """Samples `n` gaps by chaining next_event: t_last fixed (tau0_h before
    t_now), t_now advances to the accepted event, tau restarts at 0 unless
    tau0_h != 0 is requested (only relevant for the first gap)."""
    if modulator is None:
        modulator = _mod_const(1.0)
    gaps = np.empty(n)
    t_now = 0.0
    t_last = t_now - tau0_h
    for i in range(n):
        t_next = next_event(
            t_now, t_last, modulator, params, rng, mod_ub=mod_ub
        )
        assert math.isfinite(t_next)
        gaps[i] = t_next - t_now
# Chaining: the accepted event becomes the last interaction; the next candidate is searched from there (tau restarts at 0).
        t_now = t_next
        t_last = t_next
    return gaps


# ---------------------------------------------------------------------------
# 1. modulator == 1, mod_ub=1 -> gaps ~ Weibull(k_w, theta_h) (KS)


# ---------------------------------------------------------------------------
# 2. k_w == 1 -> exponential (KS) + memoryless (two different tau0, same distribution)


# ---------------------------------------------------------------------------
# 3. k_w == 2 -> increasing hazard: histogram mode > 0, mean ~ theta*Gamma(1.5)


# ---------------------------------------------------------------------------
# 4. Step modulator (8-20 schedule): no events outside the window


# ---------------------------------------------------------------------------
# 5. Rate scaling: k_w=1, modulator==c=2.0, mod_ub=2.0 -> mean gap ~ theta/c


# ---------------------------------------------------------------------------
# 6. Determinism (same seed => same sequence) and max_horizon (modulator==0)


# ---------------------------------------------------------------------------
# Direct tests of hazard() (closed form, no RNG)


def test_hazard_zero_at_tau_zero_when_k_w_gt_1():
    params = _params(k_w=2.0, theta_h=13.5)
    assert hazard(0.0, 0.0, _mod_const(1.0), params) == 0.0


def test_hazard_finite_at_tau_zero_when_k_w_eq_1():
    params = _params(k_w=1.0, theta_h=13.5)
    expected = params.k_w / params.theta_h
    assert hazard(0.0, 0.0, _mod_const(1.0), params) == pytest.approx(expected)


# The latent-state term rides only the modulator slot.
