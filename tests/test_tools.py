"""Decision-layer tests (WS2): verdict parsing (native + textual), dual
persistence, loud parse failures, per-day budget with forced-reply exhaustion,
server_draw determinism, replay-reads-verdict, notice builder, transport
selection and the env config loader. Real SQLiteStore (tmp_path); only the model
callable and the capabilities object are fakes.
"""

import json

import numpy as np
import pytest

from harness.tools import (
    Capabilities,
    DecisionConfig,
    DecisionParseError,
    DecisionRunner,
    EVENT_BUDGET_FORCED_REPLY,
    EVENT_DECISION_PARSE_FAILED,
    EVENT_DECISION_REPLAYED,
    RawReply,
    TOOL_SCHEMAS,
    load_decision_config,
    parse_native_reply,
    parse_textual_reply,
)
from tests.helpers.tools import call_from, decision_store, native_call

# helpers


REPLY_INPUTS = {
    "event_label": "gym",
    "state_label": "in_progress",
    "time": "19.5",
    "latest_user_message": "are you coming to class?",
    "conversation_context": "she said she would go to the gym at 19:00.",
}

EVENT_INPUTS = {
    "event_id": "evt-1",
    "event_label": "gym",
    "state_label": "start",
    "time": "19.0",
}

# parsing


def test_malformed_native_arguments_are_salvaged_not_rejected():
    """A nested marker payload inside ``arguments`` is salvaged, not rejected:
    only text with no payload at all is still a loud failure."""
    from harness.tools import parse_native_reply

    def call(arguments: str) -> list[dict]:
        return [{"id": "c1", "type": "function",
                 "function": {"name": "tool_decide_event", "arguments": arguments}}]

    # 1. the marker payload nested in a non-JSON arguments string
    verdict = parse_native_reply(
        "tool_decide_event",
        call('tool_decide_event: {"initiate": "yes", "reason": "reading"}'),
    )
    assert verdict["initiate"] is True and verdict["reason"] == "reading"

    # 2. a bare brace payload in the L369 shorthand the model also uses
    shorthand = parse_native_reply("tool_decide_event", call('{yes, "reading"}'))
    assert shorthand["initiate"] is True and shorthand["reason"] == "reading"

    # 3. genuinely empty arguments are an empty object, not a failure
    assert parse_native_reply("tool_decide_event", call(""))["initiate"] is False

    # 4. no payload at all still raises: tolerance must not invent a verdict
    with pytest.raises(ValueError):
        parse_native_reply("tool_decide_event", call("just prose, no payload"))


def test_parse_native_reply_wrong_tool_name_raises():
    with pytest.raises(ValueError):
        parse_native_reply(
            "tool_decide_event",
            [{"function": {"name": "tool_decide_reply",
                           "arguments": "{}"}}],
        )


def test_parse_textual_garbage_payload_raises():
    with pytest.raises(ValueError):
        parse_textual_reply("tool_decide_reply", "tool_decide_reply: {maybe}")


# popup rendering


# runner: transport selection + execution


def test_transport_selection_auto_by_capability(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([RawReply(text='tool_decide_reply: {yes, "ok"}')])
    runner.execute(
        "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False), call
    )
    assert call.calls[0].native is False

    call2 = call_from([native_call("tool_decide_reply",
                                     {"reply": True, "reason": "ok"})])
    runner.execute(
        "d2", "tool_decide_reply", REPLY_INPUTS, Capabilities(True), call2
    )
    assert call2.calls[0].native is True
    assert call2.calls[0].tools == TOOL_SCHEMAS
    store.close()


def test_transport_forced_modes(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store, tool_mode="textual")
    call = call_from([RawReply(text='tool_decide_reply: {yes, "ok"}')])
    res = runner.execute(
        "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(True), call
    )
    assert res.transport == "textual"

    runner2 = DecisionRunner(store, tool_mode="native")
    call2 = call_from([native_call("tool_decide_reply",
                                     {"reply": True, "reason": "ok"})])
    res2 = runner2.execute(
        "d2", "tool_decide_reply", REPLY_INPUTS, Capabilities(False), call2
    )
    assert res2.transport == "native"
    store.close()


def test_execute_native_dual_persistence(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    tool_calls = [{
        "id": "call_1",
        "type": "function",
        "function": {
            "name": "tool_decide_reply",
            "arguments": json.dumps(
                {"reply": False, "reason": "in class",
                 "terminate_event": True}
            ),
        },
    }]
    call = call_from([RawReply(tool_calls=tool_calls)])
    res = runner.execute(
        "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(True), call
    )
    assert res.source == "model"
    assert res.transport == "native"
    assert res.verdict == {
        "reply": False, "reason": "in class", "terminate_event": True,
    }
    assert res.record_id is not None
    row = store.decision_for_replay("d1")
    # dual persistence: raw reply AND parsed verdict both on the record
    assert row["raw_reply"] == json.dumps(tool_calls)
    assert json.loads(row["verdict_json"]) == res.verdict
    assert json.loads(row["inputs_json"]) == REPLY_INPUTS
    assert row["popup_kind"] == "tool_decide_reply"
    assert row["source"] == "model"
    assert row["transport"] == "native"
    assert row["day"] == 0
    assert row["budget_consumed"] == 1  # accepted no-reply
    store.close()


def test_execute_textual_persists_raw_text(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([RawReply(text='tool_decide_event: {yes, "lets go"}')])
    res = runner.execute(
        "d1", "tool_decide_event", EVENT_INPUTS, Capabilities(False), call
    )
    assert res.transport == "textual"
    row = store.decision_for_replay("d1")
    assert row["raw_reply"] == 'tool_decide_event: {yes, "lets go"}'
    assert json.loads(row["verdict_json"])["initiate"] is True
    assert row["budget_consumed"] == 0  # event decisions never consume budget
    store.close()


# loud parse failures


def test_parse_failure_abort(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store, parse_failure_mode="abort")
    call = call_from([RawReply(text="no marker here")])
    with pytest.raises(DecisionParseError):
        runner.execute(
            "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False), call
        )
    events = store.events_since(0)
    assert any(e["event"] == EVENT_DECISION_PARSE_FAILED for e in events)
    store.close()


def test_parse_failure_server_draw_fallback(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(
        store,
        parse_failure_mode="server_draw",
        rng=np.random.default_rng(7),
    )
    call = call_from([RawReply(text="no marker here")])
    res = runner.execute(
        "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False), call
    )
    assert res.source == "server_draw"
    assert res.transport == "server_draw_fallback"
    assert res.parse_failed is True
    row = store.decision_for_replay("d1")
    assert row["source"] == "server_draw"
    assert row["transport"] == "server_draw_fallback"
    assert row["raw_reply"] == "no marker here"  # raw still persisted
    events = store.events_since(0)
    assert any(e["event"] == EVENT_DECISION_PARSE_FAILED for e in events)
    store.close()


# budget (per-day window; 0 = always reply; unset = off)


def _no_reply_call(text='tool_decide_reply: {no, "busy"}'):
    return call_from([RawReply(text=text)])


def test_budget_off_unlimited(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store, budget=None)
    for i in range(3):
        res = runner.execute(
            f"d{i}", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
            _no_reply_call(),
        )
        assert res.verdict["reply"] is False
        assert res.budget_consumed is True
        assert res.forced is False
    assert len(store.decisions_for_day(0)) == 3
    store.close()


def test_budget_zero_always_reply(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store, budget=0)
    res = runner.execute(
        "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
        _no_reply_call(),
    )
    assert res.verdict["reply"] is True
    assert res.verdict["forced"] is True
    assert "budget exhausted" in res.verdict["reason"]
    assert res.budget_consumed is False
    row = store.decision_for_replay("d1")
    assert row["budget_consumed"] == 0
    events = store.events_since(0)
    assert any(e["event"] == EVENT_BUDGET_FORCED_REPLY for e in events)
    store.close()


def test_budget_exhaustion_forces_reply_then_day_rollover_resets(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store, budget=1)
    # first no-reply: accepted, consumes the single budget slot
    r1 = runner.execute(
        "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
        _no_reply_call(),
    )
    assert r1.verdict["reply"] is False and r1.budget_consumed is True
    # second no-reply the same day: rejected, reply forced
    r2 = runner.execute(
        "d2", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
        _no_reply_call(),
    )
    assert r2.verdict["reply"] is True and r2.forced is True
    assert r2.budget_consumed is False
    # third decision on the NEXT day: the window reset, no-reply accepted
    inputs_day1 = dict(REPLY_INPUTS, time="25.0")
    r3 = runner.execute(
        "d3", "tool_decide_reply", inputs_day1, Capabilities(False),
        _no_reply_call(),
    )
    assert r3.verdict["reply"] is False and r3.budget_consumed is True
    assert store.decisions_for_day(1)  # recorded under day 1
    store.close()


def test_budget_counts_only_accepted_no_replies(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store, budget=1)
    # a reply=True verdict does not consume budget
    runner.execute(
        "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
        call_from([RawReply(text='tool_decide_reply: {yes, "sure"}')]),
    )
    # so a no-reply afterwards is still accepted
    r2 = runner.execute(
        "d2", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
        _no_reply_call(),
    )
    assert r2.verdict["reply"] is False and r2.budget_consumed is True
    store.close()


# server_draw (decision_source=server_draw)


def test_server_draw_requires_rng(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store, decision_source="server_draw", rng=None)
    with pytest.raises(RuntimeError):
        runner.execute(
            "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
            call_from([RawReply(text="unused")]),
        )
    store.close()


def test_server_draw_event_verdict(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(
        store, decision_source="server_draw", rng=np.random.default_rng(1)
    )
    res = runner.execute(
        "d1", "tool_decide_event", EVENT_INPUTS, Capabilities(False),
        call_from([RawReply(text="unused")]),
    )
    assert res.verdict["initiate"] in (True, False)
    assert res.verdict["reason"]  # canned server-draw reason
    row = store.decision_for_replay("d1")
    assert row["source"] == "server_draw"
    assert row["raw_reply"] is None
    store.close()


# replay reads the recorded verdict, without re-rolling


def test_replay_reads_recorded_verdict(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([RawReply(text='tool_decide_reply: {no, "in class"}')])
    first = runner.execute(
        "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False), call
    )
    assert first.verdict["reply"] is False

    def _exploding_call(_request):
        raise AssertionError("replay must never call the model again")

    replay = runner.execute(
        "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
        _exploding_call,
    )
    assert replay.from_replay is True
    assert replay.source == "replay"
    assert replay.transport == "replay"
    assert replay.verdict == first.verdict
    assert replay.record_id == first.record_id
    # exactly one decision record; the replay did not duplicate it
    assert len(store.decisions_for_day(0)) == 1
    events = store.events_since(0)
    assert any(e["event"] == EVENT_DECISION_REPLAYED for e in events)
    store.close()


def test_replay_never_rerolls_event_decisions(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([RawReply(text='tool_decide_event: {yes, "go"}')])
    runner.execute(
        "d1", "tool_decide_event", EVENT_INPUTS, Capabilities(False), call
    )

    def _exploding_call(_request):
        raise AssertionError("replay must never call the model again")

    replay = runner.execute(
        "d1", "tool_decide_event", EVENT_INPUTS, Capabilities(False),
        _exploding_call,
    )
    assert replay.from_replay and replay.verdict["initiate"] is True
    store.close()


# notice builder (verbose flag)


def test_runner_notice_flag(tmp_path):
    store = decision_store(tmp_path)
    quiet = DecisionRunner(store, verbose=False)
    res = quiet.execute(
        "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
        _no_reply_call(),
    )
    assert res.notice and "busy" not in res.notice   # quiet: no reason shown

    chatty = DecisionRunner(store, verbose=True)
    res2 = chatty.execute(
        "d2", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
        call_from([RawReply(text='tool_decide_reply: {no, "in class"}')]),
    )
    assert "in class" in res2.notice                  # verbose: reason shown

    # replying -> no notice at all
    res3 = chatty.execute(
        "d3", "tool_decide_reply", REPLY_INPUTS, Capabilities(False),
        call_from([RawReply(text='tool_decide_reply: {yes, "sure"}')]),
    )
    assert res3.notice is None
    store.close()


# env config loader


def test_load_decision_config_rejects_bad_values(monkeypatch):
    monkeypatch.setenv("HARNESS_BUDGET", "abc")
    with pytest.raises(ValueError):
        load_decision_config()
    monkeypatch.setenv("HARNESS_BUDGET", "-1")
    with pytest.raises(ValueError):
        load_decision_config()
    monkeypatch.delenv("HARNESS_BUDGET")
    monkeypatch.setenv("HARNESS_DECISION_SOURCE", "dice")
    with pytest.raises(ValueError):
        load_decision_config()


def test_decision_config_validation():
    with pytest.raises(ValueError):
        DecisionConfig(tool_mode="magic")
    with pytest.raises(ValueError):
        DecisionConfig(parse_failure_mode="ignore")
    with pytest.raises(ValueError):
        DecisionConfig(decision_source="calculator")


# runner: a native completion with neither a tool call nor text

def test_a_re_ask_carries_the_popup_and_the_requirement_together(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([
        RawReply(text="   ", tool_calls=None),
        native_call("tool_decide_reply", {"reply": False, "reason": "busy"}),
    ])
    runner.execute("d-ws", "tool_decide_reply", REPLY_INPUTS,
                   Capabilities(True), call)
    assert call.calls[1].popup == call.calls[0].popup
    assert call.calls[1].tools == call.calls[0].tools
    store.close()


# rendering: a steer with no event name says so

# condensed menu (owner, 2026-10-17): ONE decide tool, kind-named footer


def _condensed_call(kind: str, **fields) -> list[dict]:
    return [{"function": {"name": "tool_decide",
                          "arguments": json.dumps(dict(kind=kind, **fields))}}]


def test_a_wrong_kind_is_not_this_popups_answer():
    """The wrong kind is the package's residual failure mode: it must fail
    loudly (and name itself), and a correct call further down still wins."""
    wrong = _condensed_call("call", answer=True)
    with pytest.raises(ValueError) as err:
        parse_native_reply("tool_decide_event", wrong)
    assert "kind 'call'" in str(err.value)
    mixed = wrong + _condensed_call("event", initiate="no", reason="r")
    assert parse_native_reply("tool_decide_event", mixed)["initiate"] is False


def test_a_condensed_textual_marker_routes_by_its_kind():
    assert parse_textual_reply(
        "tool_decide_proactive",
        'tool_decide: {"kind": "proactive", "initiate": true, "reason": "r"}',
    )["initiate"] is True
    with pytest.raises(ValueError):
        parse_textual_reply("tool_decide_event",
                            'tool_decide: {"reason": "r"}')
