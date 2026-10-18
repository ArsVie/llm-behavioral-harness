"""Decision-layer tests (WS2): verdict parsing (native + textual), dual
persistence, loud parse failures, per-day budget with forced-reply exhaustion,
server_draw determinism, replay-reads-verdict, notice builder, transport
selection and the env config loader. Real SQLiteStore (tmp_path); only the model
callable and the capabilities object are fakes.
"""

import json

import numpy as np
import pytest

from harness.steering import NO_ACTIVE_EVENT, render_steer_block
from harness.store import SQLiteStore
from harness.tools import (
    Capabilities,
    DecisionConfig,
    DecisionParseError,
    DecisionRequeue,
    DecisionRunner,
    EVENT_BUDGET_FORCED_REPLY,
    EVENT_DECISION_PARSE_FAILED,
    EVENT_DECISION_REPLAYED,
    RawReply,
    TOOL_SCHEMAS,
    answer_with,
    build_notice,
    load_decision_config,
    parse_native_reply,
    parse_textual_reply,
    render_popup,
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


def test_parse_native_reply_event():
    verdict = parse_native_reply(
        "tool_decide_event",
        [{
            "function": {
                "name": "tool_decide_event",
                "arguments": '{"initiate": true, "reason": "energized", '
                             '"action": "follow"}',
            }
        }],
    )
    assert verdict == {"initiate": True, "reason": "energized", "action": "follow"}


def test_parse_native_reply_reply():
    verdict = parse_native_reply(
        "tool_decide_reply",
        [{
            "function": {
                "name": "tool_decide_reply",
                "arguments": '{"reply": false, "reason": "in class", '
                             '"terminate_event": true}',
            }
        }],
    )
    assert verdict == {
        "reply": False, "reason": "in class", "terminate_event": True,
    }


def test_parse_native_reply_missing_optional_fields_default():
    verdict = parse_native_reply(
        "tool_decide_event",
        [{"function": {"name": "tool_decide_event",
                       "arguments": '{"initiate": false}'}}],
    )
    assert verdict == {"initiate": False, "reason": "", "action": None}


def test_parse_native_reply_wrong_tool_name_raises():
    with pytest.raises(ValueError):
        parse_native_reply(
            "tool_decide_event",
            [{"function": {"name": "tool_decide_reply",
                           "arguments": "{}"}}],
        )


def test_parse_textual_json_with_prose_around():
    text = (
        "She's mid-set, honestly. tool_decide_event: "
        '{"initiate": false, "reason": "mid-set, spotter needed"} '
        "so I'll wait for the break."
    )
    verdict = parse_textual_reply("tool_decide_event", text)
    assert verdict["initiate"] is False
    assert verdict["reason"] == "mid-set, spotter needed"


def test_parse_textual_shorthand_sketch():
# Form: {name}: {thinking} tool_decide_event: {yes, "too tired"}
    verdict = parse_textual_reply(
        "tool_decide_event", 'Lily: *sighs* tool_decide_event: {yes, "too tired"}'
    )
    assert verdict["initiate"] is True
    assert verdict["reason"] == "too tired"


def test_parse_textual_reply_no_raises():
    verdict = parse_textual_reply(
        "tool_decide_reply", 'tool_decide_reply: {no, "in class"}'
    )
    assert verdict["reply"] is False
    assert verdict["reason"] == "in class"
    assert verdict["terminate_event"] is False


def test_parse_textual_tolerant_of_linebreaks_and_quotes():
    text = (
        "tool_decide_reply:\n"
        '  {"reply": true,\n'
        '   "reason": "she needs me",\n'
        '   "terminate_event": false}\n'
        "then I answer."
    )
    verdict = parse_textual_reply("tool_decide_reply", text)
    assert verdict["reply"] is True
    assert verdict["reason"] == "she needs me"


def test_parse_textual_missing_marker_raises():
    with pytest.raises(ValueError):
        parse_textual_reply("tool_decide_reply", "I will just reply to her.")


def test_parse_textual_garbage_payload_raises():
    with pytest.raises(ValueError):
        parse_textual_reply("tool_decide_reply", "tool_decide_reply: {maybe}")


# popup rendering


def test_render_popup_reply_drops_the_line_when_the_message_is_empty():
    """The session blanks the field when the steer's message is already the
    row above (the transcript carries it); the renderer must then omit the
    line, not print an empty quote."""
    inputs = dict(REPLY_INPUTS, latest_user_message="")
    assert "Latest user message" in render_popup("tool_decide_reply", REPLY_INPUTS)
    assert "Latest user message" not in render_popup("tool_decide_reply", inputs)


def test_tool_schemas_shape():
# The tool is the answer form: required params are the verdict fields, not the pop-up inputs.
    for t in TOOL_SCHEMAS:
        assert t["description"]
        assert t["parameters"]["type"] == "object"
        assert set(t["parameters"]["required"]) <= set(t["parameters"]["properties"])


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


def test_parse_failure_loud_and_requeue(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store, parse_failure_mode="requeue")
    call = call_from([RawReply(text="I think I should reply to her.")])
    with pytest.raises(DecisionRequeue):
        runner.execute(
            "d1", "tool_decide_reply", REPLY_INPUTS, Capabilities(False), call
        )
    events = store.events_since(0)
    failed = [e for e in events if e["event"] == EVENT_DECISION_PARSE_FAILED]
    assert len(failed) == 1
    detail = json.loads(failed[0]["detail"])
    assert detail["decision_id"] == "d1"
    assert detail["transport"] == "textual"
    assert "I think I should reply" in detail["raw_excerpt"]
    # no verdict record for the failed decision (nothing to replay)
    assert store.decision_for_replay("d1") is None
    store.close()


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


def test_server_draw_deterministic_per_seed(tmp_path):
    store1 = decision_store(tmp_path)
    store2 = SQLiteStore(tmp_path / "decisions2.db", audit_mode=True)
    rng1 = np.random.default_rng(4242)
    rng2 = np.random.default_rng(4242)
    runner1 = DecisionRunner(
        store1, decision_source="server_draw", rng=rng1, draw_p=0.6
    )
    runner2 = DecisionRunner(
        store2, decision_source="server_draw", rng=rng2, draw_p=0.6
    )

    def _exploding_call(_request):
        raise AssertionError("server_draw must never call the model")

    v1, v2 = [], []
    for i in range(10):
        r1 = runner1.execute(
            f"d{i}", "tool_decide_reply", REPLY_INPUTS, Capabilities(True),
            _exploding_call,
        )
        r2 = runner2.execute(
            f"d{i}", "tool_decide_reply", REPLY_INPUTS, Capabilities(True),
            _exploding_call,
        )
        assert r1.transport == "server_draw" and r2.transport == "server_draw"
        v1.append(r1.verdict["reply"])
        v2.append(r2.verdict["reply"])
    assert v1 == v2  # same seed -> same draw sequence
    assert any(v1) and not all(v1)  # and it actually varied (p=0.6)
    store1.close()
    store2.close()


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


def test_build_notice_none_when_replying():
    assert build_notice("Lily", {"reply": True}, verbose=True) is None
    assert build_notice("Lily", {"reply": True}, verbose=False) is None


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


def test_load_decision_config_explicit(monkeypatch):
    monkeypatch.setenv("HARNESS_VERBOSE", "1")
    monkeypatch.setenv("HARNESS_BUDGET", "2")
    monkeypatch.setenv("HARNESS_DECISION_SOURCE", "server_draw")
    monkeypatch.setenv("HARNESS_DECISION_PARSE_FAILURE", "abort")
    monkeypatch.setenv("HARNESS_TOOL_MODE", "textual")
    cfg = load_decision_config()
    assert cfg.verbose is True
    assert cfg.budget == 2
    assert cfg.decision_source == "server_draw"
    assert cfg.parse_failure_mode == "abort"
    assert cfg.tool_mode == "textual"


def test_load_decision_config_budget_zero_and_empty(monkeypatch):
    monkeypatch.setenv("HARNESS_BUDGET", "0")
    assert load_decision_config().budget == 0  # always reply
    monkeypatch.setenv("HARNESS_BUDGET", "")
    assert load_decision_config().budget is None  # empty = off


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

def test_an_empty_native_reply_is_asked_once_more_with_the_requirement(tmp_path):
    """A thinking-only completion gets ONE re-ask that states the requirement,
    instead of the retry budget re-sending the prompt the model ignored."""
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([
        RawReply(text=None, tool_calls=None),
        native_call("tool_decide_reply", {"reply": True, "reason": "ok"}),
    ])
    result = runner.execute(
        "d-empty", "tool_decide_reply", REPLY_INPUTS, Capabilities(True), call
    )
    assert len(call.calls) == 2
    assert call.calls[0].nudge is None
    assert "Call tool_decide now" in call.calls[1].nudge
    assert result.verdict["reply"] is True
    store.close()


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


def test_the_popup_ends_by_naming_the_tool_to_answer_with(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([
        native_call("tool_decide_reply", {"reply": False, "reason": "busy"}),
    ])
    runner.execute("d-name", "tool_decide_reply", REPLY_INPUTS,
                   Capabilities(True), call)
    last = call.calls[0].popup.rstrip().splitlines()[-1]
    assert last == 'Answer with: tool_decide (Kind: "reply")'
    store.close()

def test_a_textual_reply_in_prose_is_not_re_asked(tmp_path):
    """Textual transport has text to read, so it takes the parse path."""
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([RawReply(text="I think she should reply, honestly.")])
    with pytest.raises(DecisionRequeue):
        runner.execute("d-prose", "tool_decide_reply", REPLY_INPUTS,
                       Capabilities(False), call)
    assert len(call.calls) == 1
    store.close()


# rendering: a steer with no event name says so

def test_a_steer_without_an_event_renders_the_sentinel():
    block = render_steer_block({
        "kind": "user_message_mid_turn",
        "payload": {"message": "you there?", "state": "in_progress"},
        "t_h": 12.0,
    })
    assert NO_ACTIVE_EVENT in block
    assert "?" not in block.replace("you there?", "")


def test_a_popup_without_an_event_label_renders_the_sentinel():
    rendered = render_popup("tool_decide_event", {
        "time": "12.0", "action": "decide", "delay_count": 0,
    })
    assert NO_ACTIVE_EVENT in rendered


# condensed menu (owner, 2026-10-17): ONE decide tool, kind-named footer


def test_the_condensed_menu_sends_one_tool():
    """The wire menu is a single ``tool_decide`` with the kind discriminator
    and the union of the four pop-ups' fields (the measured package)."""
    assert [t["name"] for t in TOOL_SCHEMAS] == ["tool_decide"]
    params = TOOL_SCHEMAS[0]["parameters"]
    assert params["required"] == ["kind", "reason"]
    assert params["properties"]["kind"]["enum"] == [
        "event", "reply", "proactive", "call"
    ]
    assert {"initiate", "message", "reply", "terminate_event", "answer",
            "turns", "reason"} <= set(params["properties"])


def test_the_popup_footer_names_the_kind_per_popup():
    assert answer_with("tool_decide_event") == \
        'Answer with: tool_decide (Kind: "event")'
    assert answer_with("tool_decide_reply") == \
        'Answer with: tool_decide (Kind: "reply")'
    assert answer_with("tool_decide_proactive") == \
        'Answer with: tool_decide (Kind: "proactive")'
    assert answer_with("tool_decide_call") == \
        'Answer with: tool_decide (Kind: "call")'


def _condensed_call(kind: str, **fields) -> list[dict]:
    return [{"function": {"name": "tool_decide",
                          "arguments": json.dumps(dict(kind=kind, **fields))}}]


def test_condensed_native_calls_route_by_kind():
    """Each pop-up kind parses out of the single tool's call, kind stripped."""
    assert parse_native_reply("tool_decide_event", _condensed_call(
        "event", initiate="yes", reason="r"))["action"] == "follow"
    assert parse_native_reply("tool_decide_reply", _condensed_call(
        "reply", reply=True, reason="r"))["reply"] is True
    assert parse_native_reply("tool_decide_proactive", _condensed_call(
        "proactive", initiate=False, reason="r"))["initiate"] is False
    assert parse_native_reply("tool_decide_call", _condensed_call(
        "call", answer=True, reason="r"))["answer"] is True
    verdict = parse_native_reply("tool_decide_event", _condensed_call(
        "event", initiate="yes", reason="r"))
    assert "kind" not in verdict


def test_a_wrong_kind_is_not_this_popups_answer():
    """The wrong kind is the package's residual failure mode: it must fail
    loudly (and name itself), and a correct call further down still wins."""
    wrong = _condensed_call("call", answer=True)
    with pytest.raises(ValueError) as err:
        parse_native_reply("tool_decide_event", wrong)
    assert "kind 'call'" in str(err.value)
    mixed = wrong + _condensed_call("event", initiate="no", reason="r")
    assert parse_native_reply("tool_decide_event", mixed)["initiate"] is False


def test_legacy_tool_names_and_markers_still_parse():
    """Old replays and the textual fallback keep working: the legacy four
    names are accepted by both parsers (no kind required)."""
    legacy = [{"function": {"name": "tool_decide_call",
                            "arguments": '{"answer": true, "reason": "r"}'}}]
    assert parse_native_reply("tool_decide_call", legacy)["answer"] is True
    assert parse_textual_reply(
        "tool_decide_event",
        'tool_decide_event: {"initiate": "yes", "reason": "r"}',
    )["action"] == "follow"


def test_a_condensed_textual_marker_routes_by_its_kind():
    assert parse_textual_reply(
        "tool_decide_proactive",
        'tool_decide: {"kind": "proactive", "initiate": true, "reason": "r"}',
    )["initiate"] is True
    with pytest.raises(ValueError):
        parse_textual_reply("tool_decide_event",
                            'tool_decide: {"reason": "r"}')
