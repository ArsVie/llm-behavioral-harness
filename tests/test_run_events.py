"""Tests for sim/run_events.py (W2.2 — Wave 2).

OWNERSHIP: task W2.2 (sim/run_events.py + this file). Uses the defaults of
PersonaParams/TimingParams (fixtures `persona`/`timing` from tests/conftest.py,
FROZEN) unless the test itself needs to vary them explicitly.
"""
from __future__ import annotations


import numpy as np

from engine.types import TimingParams
from sim import run_events


# --- 1. Sanity: runs, sorted array, valid hour range, healthy daily rate ---


# --- 2. Determinism ---


# --- 3. Guards, checked on two seeds ---


# --- 4. daily_cap exercised with a high rate ---


def test_daily_cap_is_exercised_with_high_rate():
    timing = TimingParams(theta_h=2.0)
    days = 90
    events = run_events.run(days, seed=123, timing=timing)

    days_of_events = (events // 24.0).astype(int)
    _, counts = np.unique(days_of_events, return_counts=True)

    assert np.any(counts == timing.daily_cap)
    assert np.all(counts <= timing.daily_cap)


# --- 5. max_gap exercised with a very low rate ---


def test_max_gap_is_exercised_with_low_rate():
    timing = TimingParams(theta_h=2000.0)
    days = 10
    events = run_events.run(days, seed=123, timing=timing)

    assert len(events) > 0, "the max_gap guard must force at least one contact"

# Gaps from simulation start (t_last=0) to the first event and between consecutive events are bounded by max_gap_h + margin.
    gaps = np.diff(np.concatenate(([0.0], events)))
    assert np.all(gaps <= timing.max_gap_h + 12.0)


# --- 6. adj_from_score: anchor values ---


# --- 7. Measurable phase effect in the stream (not only in the modulator formula) ---


# --- 8. main(): CLI smoke ---


def test_main_smoke(capsys):
    exit_code = run_events.main(["--days", "20", "--seed", "5"])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "events" in captured.out
    assert "rate" in captured.out


# --- Extras: direct coverage of the composition helpers ---
