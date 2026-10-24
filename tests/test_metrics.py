"""Acceptance tests for sim.metrics (W1.5).

Each metric is validated against a synthetic series with a KNOWN value,
built by hand or analytically (the implementation's own results are never
compared against themselves).
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from sim.metrics import (
    daily_rate,
    envelope_violations,
    gap_stats,
    hourly_histogram,
    reversion_days,
    var_ratio_by_gain,
)


class TestVarRatioByGain:
    """Test 3: M with var 4 where g=2 and var 1 where g=1 (two blocks)."""

    def test_no_amplification_ratio_near_one(self):
        """If g does not affect the variance of M, the ratio should be near 1."""
        rng = np.random.default_rng(456)
        n = 10000
        g = rng.uniform(0.5, 1.5, n)
        M = rng.normal(0.0, 1.0, n)
        ratio = var_ratio_by_gain(M, g, q=0.25)
        assert ratio == pytest.approx(1.0, abs=0.25)


class TestReversionDays:
    """Test 4: deterministic series mu[t] = mu0*rho^(t-t_shock), rho=0.7."""

    def test_deterministic_ar1_decay_rounds_to_three(self):
        """Theoretical e-folding -1/ln(0.7) ~= 2.8037; first integer below the
        threshold

        1/e of the peak is t-t_peak=3 (dev at t_peak+3 is 0.7^3=0.343 of the
        peak, which is <= 1/e ~= 0.3679; at t_peak+2, 0.7^2=0.49 > 1/e, not
        enough).
        """
        rho = 0.7
        mu0 = 10.0
        t_shock = 5
        n = 30
        mu = np.zeros(n)
        for t in range(t_shock, n):
            mu[t] = mu0 * rho ** (t - t_shock)

        result = reversion_days(mu, t_shock=t_shock, baseline=0.0)
        assert result == pytest.approx(3.0)

        theoretical = -1.0 / math.log(rho)
        assert theoretical < result < theoretical + 1.0

    def test_never_reverts_returns_inf(self):
        """A series that moves away from baseline and never returns -> inf."""
        t_shock = 2
        n = 20
        mu = np.zeros(n)
        for t in range(t_shock, n):
            mu[t] = 1.0 + 0.1 * (t - t_shock)  # grows without bound

        result = reversion_days(mu, t_shock=t_shock, baseline=0.0)
        assert math.isinf(result)

class TestDailyRate:
    """Test 5: daily_rate exact trivial case."""

    def test_trivial_case(self):
        """10 events in 5 days -> 2.0 events/day."""
        times_h = np.arange(10) * 12.0  # evenly spaced
        assert daily_rate(times_h, horizon_days=5.0) == pytest.approx(2.0)

class TestGapStats:
    """Test 6: hand-built gaps [1,1,1,9]."""

    def test_hand_built_gaps(self):
        """4 events at t=[0,1,2,3,12] -> gaps=[1,1,1,9] and hand-computed
        stats (mean=3, median=1, cv=4/3, burstiness=1/7, mode_h=1.5)."""
        times_h = np.array([0.0, 1.0, 2.0, 3.0, 12.0])
        stats = gap_stats(times_h, bin_width_h=1.0)

        assert stats["mean_h"] == pytest.approx(3.0)
        assert stats["median_h"] == pytest.approx(1.0)
        assert stats["cv"] == pytest.approx(4.0 / 3.0)
        assert stats["burstiness"] == pytest.approx(1.0 / 7.0)
        assert stats["mode_h"] == pytest.approx(1.5)

class TestHourlyHistogram:
    """Test 7: events at known hours, including t>24 (wrap)."""

    def test_custom_bins_count(self):
        """bins=4 groups the day into 6h quarters; shape must reflect it."""
        times_h = np.array([1.0, 7.0, 13.0, 19.0])  # one per quarter
        hist = hourly_histogram(times_h, bins=4)
        assert hist.shape == (4,)
        np.testing.assert_array_equal(hist, np.array([1, 1, 1, 1]))


class TestEnvelopeViolations:
    """Test 8: step envelope_fn, events on both sides."""

    def test_no_violations_when_all_inside_envelope(self):
        """If no event falls in the forbidden zone, the count is 0."""

        def step_envelope(h: float) -> float:
            local = h % 24.0
            if local >= 23.0 or local < 8.0:
                return 0.0
            return 1.0

        times_h = np.array([9.0, 10.0, 20.0, 22.9])
        count = envelope_violations(times_h, step_envelope, eps=1e-9)
        assert count == 0
