"""Pricing-table lookup and channel selection.

The pricing table turns the token ledger into dollars; channel selection
keeps ``import harness.config`` free of python-telegram-bot.
"""

from __future__ import annotations

import pytest

from harness.pricing import (
    rates_from_json,
)

_RATE_KEYS = ("input_per_mtok", "cached_input_per_mtok", "output_per_mtok")


# --- price_for -----------------------------------------------------------


# --- rates_from_json -----------------------------------------------------


def test_rates_from_json_drops_extra_keys():
    payload = {"m": {**{k: 1.0 for k in _RATE_KEYS}, "note": "ignored"}}
    assert set(rates_from_json(payload)["m"]) == set(_RATE_KEYS)


def test_rates_from_json_rejects_a_missing_rate_key():
    """Loudly, by name: a typo in --pricing-json must not render $0 quietly."""
    payload = {"m": {"input_per_mtok": 1.0}}
    with pytest.raises(ValueError, match="missing rate keys"):
        rates_from_json(payload)


def test_rates_from_json_rejects_a_non_dict_entry():
    with pytest.raises(ValueError, match="not a dict"):
        rates_from_json({"m": 1.0})


# --- select_channel ------------------------------------------------------
