"""Acceptance tests for engine/circadian.py."""
from __future__ import annotations

from dataclasses import replace


from engine.circadian import c, envelope
from engine.types import (
    TimingParams,
)


# Documented tolerances
TOL_EXACT = 1e-9  # Exact values (e.g. cosine peaks)
TOL_NEAR = 1e-6  # Near values (floating-point calculations)
TOL_ENVELOPE_SHAPE = 0.01  # Envelope shape (maximum jumps)
TOL_ENERGY_BOUNDS = 1e-12  # Energy always in [0, 1]


class TestC:
    """Tests for c(h) — valence offset."""

    def test_c_anchor_opposite(self):
        """c(peak_hour + 12) must be exactly -diurnal_amp."""
        params = TimingParams()  # peak_hour=14 ⇒ 14+12=26=2 (mod 24)
        assert abs(c(2.0, params) - (-0.25)) < TOL_EXACT

class TestEnvelope:
    """Tests for envelope(h) — diurnal envelope."""

    def test_envelope_no_crossing_quiet_hours(self):
        """quiet_hours without wrap: (2.0, 5.0) ⇒ quiet = [2, 5)."""
        params = replace(TimingParams(), quiet_hours=(2.0, 5.0))
        # ENVELOPE_RAMP_H=1.0: ramp up [5, 6], ramp down [1, 2].

        # Inside quiet: must be 0
        assert abs(envelope(2.5, params) - 0.0) < TOL_EXACT
        assert abs(envelope(3.0, params) - 0.0) < TOL_EXACT
        assert abs(envelope(4.9, params) - 0.0) < TOL_EXACT

        # In the middle (far away): must be 1
        assert abs(envelope(10.0, params) - 1.0) < TOL_NEAR
        assert abs(envelope(20.0, params) - 1.0) < TOL_NEAR

        # On ramps: must be between 0 and 1
        e_ramp_up = envelope(5.5, params)
        e_ramp_down = envelope(1.5, params)
        assert 0.0 < e_ramp_up < 1.0
        assert 0.0 < e_ramp_down < 1.0
