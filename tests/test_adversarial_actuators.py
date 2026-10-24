"""A9 adversarial wave — ACTUATOR attack class (plan §9, cases A-1..A-6).
Mechanical controls must still work when the client ignores prompt wording."""

from __future__ import annotations

import asyncio

from engine.types import MoodVariant, PersonaParams, TimingParams
from harness import actuation
from harness.behavior import BehaviorDirective, BehaviorTrace
from harness.channels.base import FakeChannel, InboundMessage
from harness.client import FakeClient
from harness.clock import VirtualClock
from harness.domain import (
    CompanionSnapshot,
    GenerationControls,
    MemoryContext,
    PersonaProfile,
)
from harness.interests import build_catalog
from harness.judge import ScriptedJudge
from harness.persona import build_persona
from harness.runtime import AsyncRuntime
from harness.session import Session, TurnResult
from harness.store import SQLiteStore
from harness.assembler import assemble_snapshot

PERSONA = PersonaParams()
TIMING = TimingParams()
VARIANT = MoodVariant.DECOUPLED_OFFSETS
SEED = 12345


def _directive(
    *,
    valence: float = 0.0,
    energy: float = 0.5,
    momentum: float = 0.0,
    reactivity: float = 0.5,
    warmth: float = 0.6,
    expressiveness: float = 0.5,
    playfulness: float = 0.4,
    reflectiveness: float = 0.5,
    initiative: float = 0.5,
    response_length_scale: float = 1.0,
    response_delay_s: float = 3.0,
    closing_tendency: float = 0.4,
) -> BehaviorDirective:
    return BehaviorDirective(
        valence=valence, energy=energy, momentum=momentum,
        reactivity=reactivity, warmth=warmth, expressiveness=expressiveness,
        playfulness=playfulness, reflectiveness=reflectiveness,
        initiative=initiative, response_length_scale=response_length_scale,
        response_delay_s=response_delay_s, closing_tendency=closing_tendency,
        prompt_brief="brief",
        trace=BehaviorTrace("x", 1.0, 0.0, 0.0, 0.0),
    )


def _controls(directive) -> GenerationControls:
    return actuation.controls_from_directive(directive)


def _snapshot(profile: PersonaProfile, brief=None) -> CompanionSnapshot:
    return CompanionSnapshot(
        persona=profile,
        current_behavior=brief,
        current_activity=None,
        agenda=(),
        life_arcs=(),
        memory_context=MemoryContext((), (), (), None, ()),
        recent_conversation=(),
        proactive_intent=None,
    )


# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #


def test_a2_delay_reaches_runtime_before_send(tmp_path):
    """A-2: response_delay_s=7.0 reaches the injectable sleeper before channel.send."""
    store = SQLiteStore(tmp_path / "a2.db")
    clock = VirtualClock()
    session = Session(
        store, persona=PERSONA, timing=TIMING, variant=VARIANT, seed=SEED,
        client=FakeClient(responses=["ok!"]), clock=clock,
        judge=ScriptedJudge(0.5).judge_day,
    )
    directive = _directive(response_delay_s=7.0)
    result = TurnResult(
        reply="hello", directive=directive, day=0, hour=12.0,
        controls=GenerationControls(600, 7.0, 0.4, 1.0, "neutral"),
    )
    session.on_message = lambda text: result  # ignore prompt wording entirely

    trace: list[str] = []
    sleeps: list[float] = []

    async def sleeper(delay: float) -> None:
        sleeps.append(delay)
        trace.append("sleep")

    class TracingChannel(FakeChannel):
        async def send(self, message):
            trace.append("send")
            await super().send(message)

    channel = TracingChannel()
    runtime = AsyncRuntime(
        session, None, channel, store=store, timing=TIMING, seed=SEED, sleeper=sleeper,
    )
    asyncio.run(runtime._on_inbound(InboundMessage(text="hi")))
    assert sleeps == [7.0], f"sleeper got {sleeps}, expected [7.0]"
    assert trace == ["sleep", "send"], "delay must happen BEFORE delivery"
    assert channel.sent and channel.sent[0].text == "hello"
    store.close()


# --------------------------------------------------------------------------- #


def test_a3_closing_signal_returns_when_the_channel_is_re_enabled(monkeypatch):
    """With ``CLOSING_GUIDANCE_ENABLED`` the two tendencies must again produce
    measurably different requests."""
    monkeypatch.setattr(actuation, "CLOSING_GUIDANCE_ENABLED", True)
    low = _controls(_directive(closing_tendency=0.1))
    high = _controls(_directive(closing_tendency=0.9))
    assert low.closing_guidance != high.closing_guidance

    profile = build_persona(SEED, graph=build_catalog())
    p_low = assemble_snapshot(_snapshot(profile), controls=low)
    p_high = assemble_snapshot(_snapshot(profile), controls=high)
    assert p_low != p_high, "closing tendency changed nothing in the request"


# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #


# Raw state isolation and deterministic derivation
# --------------------------------------------------------------------------- #

def test_a7_raw_engine_state_never_reaches_conversation_context(tmp_path):
    """Invariant 16: no raw cycle/hormonal internal variable ever reaches the
    conversational context."""
    store = SQLiteStore(tmp_path / "a7.db")
    try:
        store.save_daily_state(0, {"day": 0, "M": 6, "m": 0.0, "g": 0.7,
                                   "p": 0.5, "arg": 0.0, "mu": 0.0, "eta": 0.0,
                                   "cycle_day": 3.5, "phase_label": "phase_a",
                                   "seed": SEED, "score": None})
        session = Session(
            store, persona=PERSONA, timing=TIMING, variant=VARIANT, seed=SEED,
            client=FakeClient(responses=["ok"]),
            clock=VirtualClock(t_h=10.0),
            judge=ScriptedJudge(score=0.5).judge_day,
        )
        session.on_message("how is your day going")
        call = session.client.calls[-1]
        system = call["system"]
        payload = "".join(str(m.get("content", "")) for m in call["messages"])
        forbidden = ("phase_a", "phase_label", "cycle_day", "hormonal",
                     "mu=", "eta=", "M=", "g=", "0.7", "3.5")
        for token in forbidden:
            assert token not in system, (
                f"raw internal token {token!r} leaked into the system prompt "
                "(invariant 16)"
            )
            assert token not in payload, (
                f"raw internal token {token!r} leaked into the message payload"
            )
        # The guidance present is the rendered prose brief, as a stream
        # row (never a trailing synthetic block).
        cards = [m for m in call["messages"]
                 if m["role"] == "system"
                 and "AFFECTIVE BEARING:" in (m.get("content") or "")]
        assert cards
        assert "You are Nova" in system
    finally:
        store.close()
