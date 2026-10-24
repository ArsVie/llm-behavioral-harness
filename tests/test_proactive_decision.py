"""Proactive-as-decision primitives (WS2): the ``proactive_intent`` steer kind,
the ``tool_decide_proactive`` schema and runner path, and the
``render_popup`` branch.

Uses the real SQLiteStore (tmp_path); the model callable and the capabilities
object are fakes.
"""

import json

import numpy as np
import pytest

from harness.steering import (
    KIND_PROACTIVE,
    render_steer_block,
    wrap_steer_marker,
)
from harness.tools import (
    Capabilities,
    DecisionRunner,
    EVENT_DECISION_REPLAYED,
    RawReply,
    render_popup,
)
from tests.helpers.tools import call_from, decision_store

# helpers


PROACTIVE_INPUTS = {
    "intent_id": "pi-gym-check",
    "hook": "she mentioned trying the new gym",
    "reason": "reach_out_after_gym_talk",
    "source_type": "conversation",
    "source_id": "msg-42",
    "valid_until": "19.75",
    "time": "19.25",
    "silence_h": 4.0,
    "latest_user_message": "gym was packed today",
}
MINIMAL_INPUTS = {
    "hook": "h",
    "reason": "r",
    "source_type": "s",
    "source_id": "i",
    "time": "19.25",
}
LATEST_INPUTS = {
    **PROACTIVE_INPUTS,
    "latest_user_message": "gym was packed today",
}


# -- steer kind registration + priority ------------------------------------- #


# -- steer rendering (payload keys hook/reason/source_type/source_id/valid_until) -- #


def test_render_proactive_never_raises_on_minimal_payload():
    block = render_steer_block(
        {"kind": KIND_PROACTIVE, "payload": {}, "t_h": 5.0}
    )
    assert block
    # str()-fallbacks keep non-string payload values render-safe.
    block2 = render_steer_block(
        {"kind": KIND_PROACTIVE, "payload": {"hook": 42}, "t_h": 5.0}
    )
    assert "Proactive: 42" in block2
    # wrap_steer_marker round-trips the rendered block.
    wrapped = wrap_steer_marker(block)
    assert block in wrapped


# -- schema + verdict parsing ------------------------------------------------- #


# -- render_popup branch ------------------------------------------------------ #


def test_render_popup_proactive_minimal_and_conditional_lines():
    # No latest message / no silence -> context lines are not drawn.
    popup = render_popup("tool_decide_proactive", MINIMAL_INPUTS)
    assert "Latest user message" not in popup
    assert "User silence" not in popup
    # Unknown kinds still raise.
    with pytest.raises(ValueError, match="unknown popup_kind"):
        render_popup("tool_decide_proactive_typo", MINIMAL_INPUTS)


def test_render_popup_proactive_never_raises_on_garbage_values():
    # Missing keys and None/odd values degrade, never raise.
    popup = render_popup("tool_decide_proactive", {"hook": None})
    assert popup
    popup2 = render_popup(
        "tool_decide_proactive",
        {"hook": "h", "silence_h": "4.0", "latest_user_message": ""},
    )
    # silence must be numeric to render; empty latest message is falsy.
    assert "User silence" not in popup2
    assert "Latest user message" not in popup2


# -- DecisionRunner execute + replay via FakeClient --------------------------- #


def _proactive_inputs_json(inputs):
    return json.dumps(inputs, ensure_ascii=False, sort_keys=True)


def test_execute_proactive_textual_via_fake_client(tmp_path):
    """A textual proactive verdict is parsed, recorded and replayable."""
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)

    def _call(request):
        assert request.popup_kind == "tool_decide_proactive"
        assert "gym was packed today" in request.popup
        return RawReply(text='tool_decide_proactive: {yes, "sounds good"}')

    res = runner.execute(
        "pro-1", "tool_decide_proactive", LATEST_INPUTS,
        Capabilities(has_native_tools=False), _call,
        day=0, t_h=19.25, delivered_t_h=19.3,
    )
    assert res.verdict == {"initiate": True, "reason": "sounds good"}
    assert res.source == "model"
    assert res.transport == "textual"
    assert res.record_id is not None
    assert res.notice is None  # a proactive fire is not a user-visible notice
    row = store.decision_for_replay("pro-1")
    assert row["popup_kind"] == "tool_decide_proactive"
    assert json.loads(row["verdict_json"]) == res.verdict
    assert json.loads(row["inputs_json"]) == LATEST_INPUTS
    assert row["raw_reply"] == 'tool_decide_proactive: {yes, "sounds good"}'
    assert row["budget_consumed"] == 0  # proactive never consumes the budget
    store.close()


def test_execute_proactive_replay_reads_recorded_verdict(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    first = runner.execute(
        "pro-3", "tool_decide_proactive", LATEST_INPUTS,
        Capabilities(False),
        call_from([RawReply(
            text='tool_decide_proactive: {yes, "she asked first"}'
        )]),
        day=0, t_h=19.25,
    )
    assert first.verdict["initiate"] is True

    def _exploding_call(_request):
        raise AssertionError("replay must never call the model again")

    replay = runner.execute(
        "pro-3", "tool_decide_proactive", LATEST_INPUTS,
        Capabilities(False), _exploding_call, day=0, t_h=19.25,
    )
    assert replay.from_replay is True
    assert replay.source == "replay"
    assert replay.transport == "replay"
    assert replay.verdict == first.verdict
    assert replay.record_id == first.record_id
    assert len(store.decisions_for_day(0)) == 1
    events = store.events_since(0)
    assert any(e["event"] == EVENT_DECISION_REPLAYED for e in events)
    store.close()


def test_execute_proactive_decline_never_builds_notice(tmp_path):
    """decline is the everyday no-go verdict: consumed quietly, unlike a
    decide_reply no-reply which surfaces a user-visible notice."""
    store = decision_store(tmp_path)
    runner = DecisionRunner(store, verbose=True)
    res = runner.execute(
        "pro-4", "tool_decide_proactive", LATEST_INPUTS,
        Capabilities(False),
        call_from([RawReply(
            text='tool_decide_proactive: {no, "mid-task"}'
        )]),
        day=0, t_h=19.25,
    )
    assert res.verdict["initiate"] is False
    assert res.notice is None
    store.close()


# -- server_draw branch -------------------------------------------------------- #


def test_server_draw_proactive_verdict_and_no_model_call(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(
        store, decision_source="server_draw",
        rng=np.random.default_rng(99), draw_p=0.6,
    )

    def _exploding_call(_request):
        raise AssertionError("server_draw must never call the model")

    res = runner.execute(
        "pro-draw-1", "tool_decide_proactive", MINIMAL_INPUTS,
        Capabilities(True), _exploding_call, day=0, t_h=19.25,
    )
    assert res.source == "server_draw"
    assert res.transport == "server_draw"
    assert res.verdict["initiate"] in (True, False)
    assert "server draw" in res.verdict["reason"]
    assert set(res.verdict) == {"initiate", "reason"}
    row = store.decision_for_replay("pro-draw-1")
    assert row["source"] == "server_draw"
    assert row["raw_reply"] is None
    store.close()


def test_execute_rejects_unknown_popup_kind(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    with pytest.raises(ValueError, match="unknown popup_kind"):
        runner.execute(
            "bad", "tool_decide_unknown", MINIMAL_INPUTS,
            Capabilities(False), call_from([RawReply(text="x")]),
        )
    store.close()
