"""Negotiation verdict/request schema tests (harness/tools.py).

Covers the SERVER-filled ``defer_turns`` mapping, the inform-phase mention
verdict, legacy-verdict compatibility, and the runner plumbing.
"""

import json

import pytest

from harness.negotiation_contract import (
    DEFAULT_DEFER_TURNS,
    DEFER_TURNS_KEY,
)
from harness.tools import (
    Capabilities,
    DecisionRunner,
    RawReply,
)
from tests.helpers.tools import call_from, decision_store, native_call

# helpers


EVENT_INPUTS = {
    "event_id": "evt-1",
    "event_label": "gym",
    "state_label": "start",
    "time": "19.0",
}

# defer N mapping (server-filled from the reason text)


# backward compatibility: legacy verdicts parse exactly as before


# inform-phase verdict: {message: str}, no go/skip/delay action


# popup rendering: negotiation context lines, legacy byte-identical


# runner plumbing: phase-aware request, defer_turns on the recorded verdict


def test_execute_inform_leg_textual_mention(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([RawReply(
        text='tool_decide_event: {"message": "I have gym soon"}'
    )])
    res = runner.execute(
        "neg-gym-inform", "tool_decide_event",
        {**EVENT_INPUTS, "phase": "inform", "skippable": False},
        Capabilities(has_native_tools=False),
        call,
    )
    assert res.verdict == {"message": "I have gym soon"}
    store.close()


def test_execute_defer_records_server_filled_defer_turns(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([RawReply(text=(
        'tool_decide_event: {"initiate": false, "reason": "just a sec, '
        'stay with me", "action": "defer"}'
    ))])
    res = runner.execute(
        "neg-gym-decide-0", "tool_decide_event", EVENT_INPUTS,
        Capabilities(has_native_tools=False),
        call,
    )
    assert res.verdict["action"] == "defer"
    assert res.verdict[DEFER_TURNS_KEY] == 1
    row = store.decision_for_replay("neg-gym-decide-0")
    recorded = json.loads(row["verdict_json"])
    assert recorded["action"] == "defer"
    assert recorded[DEFER_TURNS_KEY] == 1
    store.close()


def test_execute_defer_model_emitted_n_is_overridden(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    call = call_from([native_call("tool_decide_event", {
        "initiate": False, "reason": "a bit longer",
        "action": "defer", "defer_turns": 99,
    })])
    res = runner.execute(
        "neg-gym-decide-1", "tool_decide_event", EVENT_INPUTS,
        Capabilities(has_native_tools=True),
        call,
    )
    # Model-supplied N is ignored; the server mapping wins.
    assert res.verdict[DEFER_TURNS_KEY] == DEFAULT_DEFER_TURNS
    row = store.decision_for_replay("neg-gym-decide-1")
    recorded = json.loads(row["verdict_json"])
    assert recorded[DEFER_TURNS_KEY] == DEFAULT_DEFER_TURNS
    assert "defer_turns" in recorded and recorded["defer_turns"] != 99
    store.close()


def test_execute_rejects_bad_phase(tmp_path):
    store = decision_store(tmp_path)
    runner = DecisionRunner(store)
    with pytest.raises(ValueError, match="phase"):
        runner.execute(
            "neg-bad", "tool_decide_event",
            {**EVENT_INPUTS, "phase": "nonsense"},
            Capabilities(has_native_tools=False),
            call_from([RawReply(text="unused")]),
        )
    store.close()
