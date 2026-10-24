"""Acceptance tests for engine/mood.py (W1.1).

OWNERSHIP: task W1.1 (this file + engine/mood.py). Uses the shared fixtures
from tests/conftest.py (rng, persona, timing) — frozen, do not touch. Seeds
and tolerances documented in each test.
"""
from __future__ import annotations

import dataclasses

import numpy as np

from engine.types import MoodState, MoodVariant, PersonaParams
from engine import mood


# 1. nu = inf: M reproduces Binomial(N, p) exactly (no Beta sampling)


class _BetaSpyRng:
    """Wrapper around a real Generator that counts calls to .beta().

    numpy.random.Generator is a native (Cython) object with read-only
    attributes: it does not accept monkeypatch.setattr directly on an
    instance. Composition (delegation via __getattr__) is used instead of
    patching the object.
    """

    def __init__(self, inner: np.random.Generator) -> None:
        self._inner = inner
        self.beta_calls = 0

    def beta(self, *args, **kwargs):
        self.beta_calls += 1
        return self._inner.beta(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


# 2. Constant-score mu recursion converges to the closed form


# 3. Stationary sd of eta ~ sigma_e / sqrt(1 - rho_e^2)


# 4. The 3 variants are identical when m=0, eta=0, g=1


# 5. step does not mutate state; update/step_endogenous return new instances


# 6. Determinism: same Generator (same seed) => same M


def test_step_deterministic_with_same_seed_finite_nu(persona: PersonaParams) -> None:
    """Same criterion as above but with finite nu (exercises rng.beta in
    addition to rng.binomial) so the beta-binomial branch is not left uncovered."""
    params_finite_nu = dataclasses.replace(persona, nu=8.0)
    state = MoodState(mu=0.15, eta=-0.05)

    rng_a = np.random.default_rng(2718)
    rng_b = np.random.default_rng(2718)

    result_a = mood.step(state, params_finite_nu, m=0.1, g=0.9, variant=MoodVariant.DECOUPLED_OFFSETS, rng=rng_a)
    result_b = mood.step(state, params_finite_nu, m=0.1, g=0.9, variant=MoodVariant.DECOUPLED_OFFSETS, rng=rng_b)

    assert result_a == result_b


# Extras: logit/sigmoid base utilities.
