"""Onboarding: ``/setup`` works on the live runtime, the identity persists,
and the interest graph gets extended — with a bounded fallback that never
raises and never samples against the bare catalog on a warm start."""

from __future__ import annotations

import json

import pytest

from harness import proposal_cache
from harness.bootstrap import (
    ensure_companion_initialized,
)
from harness.channels.telegram import ControlCommand
from harness.clock import VirtualClock
from harness.commands import CommandContext, handle_command
from harness.domain import UserProfile
from harness.interest_extension import (
    apply_proposal,
    extend_graph_for_user,
)
from harness.interests import build_catalog
from tests.helpers.store import make_store

MINE = ("mathematics", "lifting", "anime", "history")


class StubExtender:
    """A client whose reply is a well-formed extension proposal."""

    def __init__(self, payload: str | None = None, boom: bool = False):
        self.payload = payload if payload is not None else json.dumps({
            "lifting": {"neighbours": ["strength training", "powerlifting"],
                        "bridges": ["outdoors"]},
            "anime": {"neighbours": ["manga", "animation"], "bridges": ["fantasy novels"]},
            "history": {"neighbours": ["archaeology", "museums"],
                        "bridges": ["literature"]},
        })
        self.boom = boom
        self.calls = 0

    def chat(self, messages, *, system=None, temperature=0.8, **kw):
        self.calls += 1
        if self.boom:
            raise RuntimeError("provider down")
        return self.payload


@pytest.fixture
def proposal_cache_dir(tmp_path, monkeypatch):
    """Enable the on-disk proposal cache, pointed at a throwaway directory.

    ``conftest`` disables it suite-wide so no test writes the developer's real
    cache; the caching tests opt back in here.
    """
    monkeypatch.setenv(proposal_cache.CACHE_ENV_VAR, str(tmp_path / "cache"))
    return tmp_path / "cache"


# -- 0. the proposal cache: a repeated interest set costs no call ---------- #


def test_interest_order_does_not_change_the_question(proposal_cache_dir):
    extend_graph_for_user(build_catalog(), MINE, client=StubExtender())
    hit = extend_graph_for_user(build_catalog(), tuple(reversed(MINE)), client=None)
    assert hit.source == "cache", "the same SET of interests must be one key"


# -- 1. the interest graph actually gets extended -------------------------- #


@pytest.mark.parametrize("client", [None, StubExtender(boom=True),
                                    StubExtender(payload="not json at all")])
def test_onboarding_never_dies_on_the_extension(client):
    """No client, a provider error, or junk all fall back — never raise."""
    graph = build_catalog()
    result = extend_graph_for_user(graph, MINE, client=client)
    assert result.source == "heuristic"
    for name in ("lifting", "anime", "history"):
        assert name in graph.nodes()


# -- 2. identity is persisted and reproducible ----------------------------- #


def test_bootstrap_persists_the_user_profile_and_graph(tmp_path):
    store = make_store(tmp_path, "boot.db")
    try:
        ensure_companion_initialized(
            store, seed=8001,
            user=UserProfile(name="Ars", interests=MINE),
            day=0, client=StubExtender(),
        )
        stored = store.load_user_profile()
        assert stored is not None
        assert stored.name == "Ars" and stored.interests == MINE
        graph = store.load_interest_graph()
        assert graph is not None and "manga" in graph.nodes()
    finally:
        store.close()


def test_resume_samples_against_the_stored_graph_not_the_catalog(tmp_path):
    """A warm start must not re-extend, and must not silently re-sample
    against the bare catalog — the persona's buckets have to stay
    reproducible from the store alone."""
    store = make_store(tmp_path, "resume.db")
    client = StubExtender()
    try:
        first = ensure_companion_initialized(
            store, seed=8001, user=UserProfile(name="Ars", interests=MINE),
            day=0, client=client,
        )
        # Two setup calls on a cold start: the interest extension and the
        # routine catalog; resume must not make a THIRD call.
        assert client.calls == 2
        second = ensure_companion_initialized(
            store, seed=8001, user=UserProfile(name="Ars", interests=MINE),
            day=0, client=client,
        )
        assert client.calls == 2, "a warm start called the model again"
        assert first.persona == second.persona
    finally:
        store.close()


# -- 3. /setup succeeds on the live runtime -------------------------------- #


def test_setup_command_succeeds_when_the_hook_is_wired(tmp_path):
    """The end-to-end command path, on a blank store."""
    store = make_store(tmp_path, "setup.db")
    try:
        def _hook() -> str:
            boot = ensure_companion_initialized(
                store, seed=8001,
                user=UserProfile(name="Ars", interests=MINE),
                day=0, client=StubExtender(),
            )
            return f"{boot.persona.name} ready for {boot.user_profile.name}"

        ctx = CommandContext(
            store=store, clock=VirtualClock(t_h=8.0), request_setup=_hook,
        )
        reply = handle_command(ControlCommand(name="setup", args="", sender_id=1), ctx)
        assert reply.startswith("setup complete"), reply
        assert store.load_persona() is not None
        assert store.load_user_profile().name == "Ars"

        # ... and it refuses a second time rather than regenerating.
        again = handle_command(ControlCommand(name="setup", args="", sender_id=1), ctx)
        assert "already initialized" in again
    finally:
        store.close()


# -- 4. interest names must mean one thing ---------------------------------- #


def test_extension_rejects_ambiguous_names_from_the_model():
    """The model may not reintroduce what the catalog just removed."""
    graph = build_catalog()
    apply_proposal(graph, ("anime",), {
        "anime": {"neighbours": ["metal", "rock", "manga", "fantasy"]},
    })
    nodes = set(graph.nodes())
    assert "manga" in nodes
    for bare in ("metal", "rock", "fantasy"):
        assert bare not in nodes, f"{bare!r} was accepted as a node"


# -- 5. a slow provider must not hang onboarding ---------------------------- #


def test_a_hanging_provider_falls_back_within_the_budget():
    """An unresponsive provider falls back within the budget: ``/setup`` runs
    inside the runtime lock and nothing is raised while the client waits, so
    the WAIT itself has to be bounded."""
    import time

    class Hangs:
        def chat(self, messages, *, system=None, temperature=0.8, **kw):
            time.sleep(30)  # far past the budget this test sets
            return "{}"

    graph = build_catalog()
    lines: list[str] = []
    started = time.monotonic()
    result = extend_graph_for_user(
        graph, MINE, client=Hangs(), logger=lines.append, budget_s=0.5,
    )
    elapsed = time.monotonic() - started

    assert elapsed < 5.0, f"onboarding blocked for {elapsed:.1f}s on a hung provider"
    assert result.source == "heuristic"
    assert any("no reply within" in line for line in lines), lines
    # ... and onboarding still completed: the interests are in the graph.
    for name in ("lifting", "anime", "history"):
        assert name in graph.nodes()


# -- 6. the onboarding call is configured for a fast, parseable answer ------ #
