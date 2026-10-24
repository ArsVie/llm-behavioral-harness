"""Acceptance tests for sim.run_daily (W2.1).

Per-day composition order and replay contract: see the docstring of
sim/run_daily.py. Seeds and tolerances are documented in each test.
"""
from __future__ import annotations


import numpy as np
import pytest
import yaml

from engine.types import (
    PHASE_FOLLICULAR,
    PHASE_LUTEAL_EARLY,
    PHASE_LUTEAL_LATE,
    PHASE_MENSTRUAL,
    PHASE_OVULATORY,
    MoodVariant,
)
from sim import run_daily
from sim.run_daily import main, run

ALL_PHASES = {
    PHASE_MENSTRUAL,
    PHASE_FOLLICULAR,
    PHASE_OVULATORY,
    PHASE_LUTEAL_EARLY,
    PHASE_LUTEAL_LATE,
}


# --- 1. Basic SimResult shape ---


# --- 2. Determinism ---


# --- 3. Shocks: forced score and mu drop after the shock ---


def test_run_shocks_force_score_and_drop_mu() -> None:
    """shocks={10: -1.0, 11: -1.0, 12: -1.0}: records[10..12].score == -1.0
    exactly; mu drops after the shock (records[13].mu < records[10].mu)."""
    shocks = {10: -1.0, 11: -1.0, 12: -1.0}
    result = run(20, seed=42, variant=MoodVariant.DECOUPLED_OFFSETS, shocks=shocks)

    for t in (10, 11, 12):
        assert result.records[t].score == -1.0

    assert result.records[13].mu < result.records[10].mu


# --- 4. Records reflect mu/eta USED (input state, not the updated one) ---


# --- 5. Variants: ORIGINAL vs DECOUPLED_OFFSETS differ in the arg series ---


def test_variants_differ_in_arg_series() -> None:
    """Same seed, ORIGINAL vs DECOUPLED_OFFSETS: the arg series is not
    identical (B != 0 and A != 0 by default, so m(t) and g(t) break the
    degeneracy)."""
    result_original = run(30, seed=99, variant=MoodVariant.ORIGINAL)
    result_decoupled = run(30, seed=99, variant=MoodVariant.DECOUPLED_OFFSETS)

    arg_original = result_original.arg
    arg_decoupled = result_decoupled.arg

    assert not np.array_equal(arg_original, arg_decoupled)


# --- 6. synthetic_score: exact override, no RNG; mean ~ 2*(M/N - 0.5) ---


# --- 7. CLI smoke ---


def test_cli_smoke_returns_zero(capsys: pytest.CaptureFixture[str]) -> None:
    """main(["--days", "30", "--seed", "7"]) returns 0."""
    exit_code = main(["--days", "30", "--seed", "7"])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "30" in captured.out
    assert "7" in captured.out


def test_cli_params_yaml_changes_result(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    """--params with valid YAML (lam: 0.7) changes the result vs the default.
    Compared indirectly via two runs equivalent to what the CLI does, with
    and without the override."""
    params_path = tmp_path / "params.yaml"
    params_path.write_text(yaml.safe_dump({"lam": 0.7}))

    persona_override = run_daily._load_persona_overrides(str(params_path))
    assert persona_override.lam == pytest.approx(0.7)

    result_default = run(30, seed=7, variant=MoodVariant.DECOUPLED_OFFSETS)
    result_override = run(30, seed=7, variant=MoodVariant.DECOUPLED_OFFSETS, persona=persona_override)

    assert not np.array_equal(result_default.M, result_override.M) or not np.array_equal(
        result_default.arg, result_override.arg
    )

    exit_code = main(["--days", "30", "--seed", "7", "--params", str(params_path)])
    assert exit_code == 0
    capsys.readouterr()


def test_cli_params_invalid_key_exits_2(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    """An invalid key in the --params YAML yields exit code 2."""
    params_path = tmp_path / "bad_params.yaml"
    params_path.write_text(yaml.safe_dump({"not_a_real_field": 1.0}))

    exit_code = main(["--days", "10", "--seed", "1", "--params", str(params_path)])
    assert exit_code == 2

    captured = capsys.readouterr()
    assert captured.err != ""


# --- Extras: default persona/shocks, composition robustness with the public signature ---
