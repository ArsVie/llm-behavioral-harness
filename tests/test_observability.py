"""Observability read model, event fold and HTTP surface.

Every test drives the real modules against a real SQLite store written by the
repo's own ``SQLiteStore``, so the read model is pinned to the schema the bot
actually writes (not to a hand-built fixture that can drift).
"""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from harness import cache_audit
from harness.assembler import (
    AFFECTIVE_HEADER,
    BEHAVIORAL_HEADER,
    CURRENT_INTENT_HEADER,
    TEMPORAL_HEADER,
)
from harness.client import Usage
from harness.prompts import (
    ABOUT_YOU_HEADER,
    ACTIVITY_HEADER,
    AGENDA_HEADER,
    ARCS_HEADER,
    CLOSING_HEADER,
    MEMORIES_HEADER,
    SYSTEM_CORE,
    SYSTEM_CORE_PARAGRAPHS,
    TOOL_PROTOCOL,
)
from harness.store import SQLiteStore
from harness.tools import TOOL_SCHEMAS
from harness.trace import CACHE_FLOOR
from observability import calls, db, reader
from observability import context as context_mod
from observability import events as events_mod
from observability import server as server_mod
from tests.helpers.store import make_store

_MESSAGES = [
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": "hello there"},
    {"role": "user", "content": "did you read what I sent you earlier?"},
    {"role": "assistant", "content": "yes, twice over, and I made a note"},
    {"role": "tool", "content": "recorded at 17:42: replied."},
    {"role": "user", "content": "good, then keep going the way you were"},
    {"role": "assistant", "content": "already am, no need to hover"},
    {"role": "system", "content": "today's plan: read a little"},
]

ENVELOPE_A = {
    "model": "deepseek/deepseek-v4-flash",
    "system": "You are Lily.\n\nA state card rides at the end of this conversation.",
    "messages": _MESSAGES,
    "temperature": 0.8,
}


def _store_with_history(tmp_path, *, audit: bool = True):
    """A store holding two calls, messages, a steer, a decision and a check-worthy row."""
    (tmp_path / "runs").mkdir(parents=True, exist_ok=True)
    store = SQLiteStore(tmp_path / "runs" / "companion.db", audit_mode=audit)
    store.conn.execute("insert into kv_store (key, value) values (?, ?)",
                       ("anchor.epoch0_s", "1788910828.9"))
    store.conn.execute("insert into kv_store (key, value) values (?, ?)",
                       ("anchor.t_h0", "17.67"))
    store.conn.execute("insert into kv_store (key, value) values (?, ?)",
                       ("anchor.tz", "America/Chihuahua"))
    store.conn.commit()

    first = dict(ENVELOPE_A)
    second = json.loads(json.dumps(ENVELOPE_A))
    # The next turn extends the first request (her reply, his next line), as
    # the harness sends it; replacing a sent message would be a rewrite.
    second["messages"] = first["messages"] + [{"role": "assistant", "content": "hi back"},
                                              {"role": "user", "content": "and now?"}]

    store.log_llm_call(
        1, 24.5, "chat", "prompt-one", "hi back", "deepseek/deepseek-v4-flash",
        {"reasoning": "thinking", "tool_calls": ["record_reply"]},
        repro=first if audit else None, lane="product",
        usage=Usage(prompt_tokens=1000, completion_tokens=40, total_tokens=1040,
                    cached_tokens=800, cache_miss_tokens=200),
    )
    store.log_llm_call(
        1, 24.6, "chat", "prompt-two", "yes", "deepseek/deepseek-v4-flash",
        None, repro=second if audit else None, lane="product",
        usage={"prompt_tokens": 1200, "completion_tokens": 10, "total_tokens": 1210,
               "cached_tokens": 10, "cache_miss_tokens": 1190},
    )
    store.add_message("user", "hi", 24.5, 1)
    store.add_message("assistant", "hi back", 24.5, 1)
    store.conn.execute("insert into state_events (day, t_h, event, detail) values (?,?,?,?)",
                       (1, 24.5, "decision_parse_failed", '{"decision_id": "x"}'))
    store.conn.execute("insert into state_events (day, t_h, event, detail) values (?,?,?,?)",
                       (1, 24.6, "assistant_reply", "len=7"))
    store.conn.execute(
        "insert into decision_records (day, t_h, popup_kind, inputs_json, raw_reply, "
        "verdict_json, source, transport, budget_consumed) values (?,?,?,?,?,?,?,?,?)",
        (1, 24.5, "tool_decide_event", '{"hook": "h"}', '{"action": "skip"}',
         '{"action": "skip"}', "model", "native", 0),
    )
    store.enqueue_steer(1, 24.6, "popup", {"kind": "popup"})
    store.conn.execute(
        "insert into proactive_intents (id, reason, source_type, source_id, hook, "
        "created_t_h, valid_until_t_h, salience, evidence, status) "
        "values (?,?,?,?,?,?,?,?,?,?)",
        ("pi_1", "agenda", "agenda_item", "ag_1", "the villanelle is due", 30.0, 40.0, 0.7,
         "{}", "active"),
    )
    store.conn.execute(
        "insert into judgements (day, score, justification, model, shadow) values (?,?,?,?,?)",
        (1, 0.42, "fine", "judge", 1),
    )
    store.conn.commit()
    return store


# --------------------------------------------------------------------- tokens
# --------------------------------------------------------------------- events
def test_event_builders_cover_every_table(tmp_path):
    _store_with_history(tmp_path)
    ref = reader.find_runs(tmp_path)[0]
    with reader.open_run(ref.path) as conn:
        anchor = reader.load_anchor(conn)
        collected = events_mod.collect_events(conn, anchor)
    kinds = {event.kind for event in collected}
    assert {"message", "state", "decision", "steer", "proactive", "call", "judgement"} <= kinds
    assert [event.seq for event in collected] == sorted(event.seq for event in collected)
    assert all(event.real is not None for event in collected)
    # The cursor's time and the time the row SHOWS must be the same instant:
    # seq = round(t_h * 1e6) * 1e6 + rank * 1e5 + id, so decode and compare.
    for event in collected:
        sorted_t_h = (event.seq // 1_000_000) / 1e6
        assert round(sorted_t_h, 4) == round(event.t_h, 4), (
            f"{event.kind} {event.label} sorts at {sorted_t_h} but shows {event.t_h}"
        )
    assert any(event.severity == "error" for event in collected)


def test_conversation_events_render_open_and_close(tmp_path):
    _store_with_history(tmp_path)
    rows = [{"id": "c1", "opened_t_h": 10.0, "closed_t_h": 12.0, "opened_by": "user",
             "close_reason": "user_left"}]
    event = events_mod.from_conversations(None, rows)[0]
    assert "opened by user" in event.detail and "user_left" in event.detail
    # A lifecycle row sits at its LAST state change, and says so.
    assert event.t_h == 12.0 and event.day == 0
    assert (event.seq // 1_000_000) / 1e6 == 12.0

    open_only = events_mod.from_conversations(
        None, [{"id": "c2", "opened_t_h": 30.0, "opened_by": "user"}]
    )[0]
    assert open_only.t_h == 30.0 and open_only.day == 1, "still-open sits at its open"


def test_the_stream_stamp_carries_the_date_and_the_ui_shows_it(tmp_path):
    """A bare clock repeats every day, so the row carries the date too."""
    from datetime import datetime, timedelta

    class _Anchor:
        def real(self, t_h):
            return datetime(2026, 9, 8) + timedelta(hours=t_h)

    # Same time of day, three days apart: the case that made a live run read as
    # if it were going backwards.
    same_clock_different_days = [
        events_mod.from_state_events(_Anchor(), [
            {"id": 1, "day": 0, "t_h": 13.34, "event": "x", "detail": "a"},
        ])[0],
        events_mod.from_state_events(_Anchor(), [
            {"id": 2, "day": 3, "t_h": 85.34, "event": "x", "detail": "b"},
        ])[0],
    ]
    stamps = [event.stamp for event in same_clock_different_days]
    assert stamps[0] != stamps[1], f"same clock, different days: {stamps}"
    assert stamps[0].startswith("09-08") and stamps[1].startswith("09-11"), stamps
    assert stamps[0].endswith(stamps[1][-8:]), (
        f"the two must share the clock and differ only by date: {stamps}"
    )

    unanchored = events_mod.from_state_events(
        None, [{"id": 3, "day": 2, "t_h": 50.0, "event": "x", "detail": "c"}]
    )[0]
    assert unanchored.real is None and unanchored.stamp == "d2 t50.00", (
        "an unanchored run still gets a day-qualified stamp"
    )

    payload = unanchored.to_json()
    assert payload["stamp"] == unanchored.stamp and payload["day"] == 2


def test_a_broken_anchor_yields_no_local_clock():
    class Broken:
        def real(self, t_h):
            raise ValueError("boom")

    rows = [{"id": 1, "day": 1, "t_h": 2.0, "role": "user", "content": "hi"}]
    assert events_mod.from_messages(Broken(), rows)[0].real is None


def test_schedule_events_show_the_fire_time_and_the_cause():
    rows = [{"id": 9, "seed": 8001, "t_h": 30.0, "day": 1, "reason": "agenda",
             "status": "fired", "fired_t_h": 30.25, "caused_by": "agenda_item"}]
    event = events_mod.from_schedule(None, rows)[0]
    assert "fired" in event.detail and "30.25" in event.detail
    assert "agenda_item" in event.detail
    assert event.raw["caused_by"] == "agenda_item"


def test_schedule_events_without_a_fire_time_stay_plain():
    rows = [{"id": 10, "seed": 8001, "t_h": 31.0, "day": 1, "reason": "callback",
             "status": "expired", "fired_t_h": None}]
    event = events_mod.from_schedule(None, rows)[0]
    assert "at t_h" not in event.detail
    assert event.severity == "warn"


# -------------------------------------------------------------------- context
def test_system_parts_name_every_rendered_section():
    """Every block the harness renders is named off the harness' own
    constants: the stable core by its exact paragraphs, the labelled sections
    by their headers, the block openers by the templates they came from."""
    system = "\n\n".join([
        "You are Lily, a companion who keeps odd hours.",
        *SYSTEM_CORE.split("\n\n"),
        TOOL_PROTOCOL,
        AGENDA_HEADER + "\n- gym (19:00\u201321:00)",
        TEMPORAL_HEADER + "\nDone earlier: nothing",
        AFFECTIVE_HEADER + "\nCurrent bearing: quietly bright.",
        BEHAVIORAL_HEADER + "\nYou respond readily.",
        CURRENT_INTENT_HEADER + "\nNo active intent.",
        ACTIVITY_HEADER + " reading",
        ARCS_HEADER + "\n- climbing",
        MEMORIES_HEADER + "\n- remembers the walk",
        ABOUT_YOU_HEADER + "\n- likes tea",
        CLOSING_HEADER + " wind down",
        "You are reaching out first. Share the small win.",
    ])
    assert [part["kind"] for part in context_mod.system_parts(system)] == [
        "persona voice", *(name for name, _ in SYSTEM_CORE_PARAGRAPHS),
        "tool protocol", "agenda", "temporal frame", "affective bearing",
        "behavioral bearing", "current intent", "activity", "life arcs",
        "memories", "user model", "closing guidance", "proactive opening",
    ]


def test_system_parts_name_retired_wordings_and_refuse_to_guess():
    """Archived runs carry the pre-rewrite core: its opening words still name
    the block. What none of the vocabulary claims stays unlabelled — the old
    mention-scan labeled these by what they merely mentioned."""
    retired = "\n\n".join([
        "You are a companion with an inner life of your own. A state card is attached below.",
        "Read the card before every reply and let it guide your words naturally.",
        "Show, do not announce: never say \"I am feeling X\".",
        "Never name the internal state: no labels, no numbers.",
        "When the card and your character pull apart, you stay yourself.",
        "Sometimes the harness delivers a real arriving event to you directly.",
        "When a decision tool is offered, it arrives with its own instructions.",
        "Current behavioral guidance: Current bearing: quietly bright.",
        "Availability: calmly present and available.",
    ])
    assert [part["kind"] for part in context_mod.system_parts(retired)] == [
        "core: an inner life", "card: read it every reply",
        "card: show, don't announce", "card: never name the state",
        "card: your character wins", "steer trust rule", "tool protocol",
        "mood brief", "availability",
    ]
    guessed = context_mod.system_parts(
        "Ask her about the state card sometime.\n\nSomething else entirely.")
    assert [part["kind"] for part in guessed] == ["unlabelled · 1/2", "unlabelled · 2/2"]


def test_build_context_carries_each_tool_schema_for_the_drawer():
    payload = context_mod.build_context(
        envelope=ENVELOPE_A, tools=TOOL_SCHEMAS, tools_source="code",
        previous=None, context_window=1000, usage={})
    assert [tool["name"] for tool in payload["tools"]] == [
        tool["name"] for tool in TOOL_SCHEMAS]
    assert [tool["schema"] for tool in payload["tools"]] == TOOL_SCHEMAS
    # A name whose schema this build does not hold stays schema-less and
    # unpriced, and the tools bucket stops claiming a total it cannot add up.
    bodyless = context_mod.build_context(
        envelope=ENVELOPE_A, tools=[{"name": "calendar"}], tools_source="recorded",
        previous=None, context_window=1000, usage={})
    tool = bodyless["tools"][0]
    assert (tool["schema"], tool["tokens"]) == (None, None)
    bucket = next(b for b in bodyless["buckets"] if b["key"] == "tools")
    assert bucket["tokens"] is None
    assert bucket["priced_tokens"] is None
    assert bucket["share_pct"] is None


def test_message_nodes_name_roles_and_the_byte_fallback_marks_them():
    envelope = {"messages": [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "x"}}]},
        {"role": "system", "content": "card"},
        {"role": "tool", "content": "result"},
    ]}
    nodes = context_mod.message_nodes(envelope)
    context_mod.mark_shared_states(nodes, 1)
    assert [node["state"] for node in nodes] == ["cached", "fresh", "fresh", "fresh"]
    assert nodes[1]["label"] == "tool call" and nodes[1]["tool_calls"] == ["x"]
    assert nodes[2]["label"] == "state card" and nodes[3]["label"] == "tool result"


def test_build_context_without_envelope_reports_unavailable():
    payload = context_mod.build_context(envelope=None, tools=None, tools_source="none",
                                        previous=None, context_window=1000, usage={})
    assert payload["available"] is False
    assert payload["reason"]


def test_build_context_splits_the_conversation_by_what_each_message_is():
    """The bar shows the day plan, the cards, his messages and her replies as
    their own segments, and the conversation's segments sum to its bucket."""
    envelope = {"system": "You are Lily.", "messages": [
        {"role": "system", "content": "Sunday's plan:\n- gym"},
        {"role": "system", "content": "AFFECTIVE BEARING:\nquietly bright"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hey you"},
        {"role": "user", "content": "how was the gym"},
        {"role": "system", "content": "STATE UPDATE \u2014 only what changed:\n- tired"},
    ]}
    payload = context_mod.build_context(
        envelope=envelope, tools=[], tools_source="none", previous=None,
        context_window=1000, usage={"prompt_tokens": 200})
    segments = {seg["key"]: seg for seg in payload["composition"]}
    assert list(segments) == ["system", "tools", "day_plan", "state_card",
                              "card_update", "his", "hers"]
    assert segments["his"]["count"] == 2 and segments["his"]["label"] == "his messages"
    conversation = payload["buckets"][2]["priced_tokens"]
    assert sum(seg["tokens"] for key, seg in segments.items()
               if key not in ("system", "tools")) == conversation


# --------------------------------------------------------------------- reader
def test_rows_and_counts_tolerate_a_missing_table(tmp_path):
    store = _store_with_history(tmp_path)
    with reader.open_run(store.path) as conn:
        assert db.rows(conn, "select * from no_such_table") == []
        assert db.count(conn, "no_such_table") == 0
        assert reader.counters(conn)["messages"] == 2


def test_usage_payload_matches_the_spend_formula(tmp_path):
    store = _store_with_history(tmp_path)
    with reader.open_run(store.path) as conn:
        payload = reader.usage_payload(reader.call_rows(conn))
    totals = payload["totals"]
    assert totals["calls"] == 2
    assert totals["prompt_tokens"] == 2200
    assert totals["cached_tokens"] == 810
    assert totals["cache_hit_pct"] == pytest.approx(810 / 2200 * 100, abs=0.1)
    assert totals["prompt_hit_pct"] == pytest.approx(810 / 2200 * 100, abs=0.1)
    assert totals["ledger_mismatch_calls"] == 0
    assert totals["cost_usd"] > 0
    assert [lane["key"] for lane in payload["by_lane"]] == ["product"]
    assert {role["key"] for role in payload["by_role"]} == {"chat"}
    assert totals["savings_usd"] > 0
    assert reader.usage_payload([])["totals"]["calls"] == 0
    assert reader.usage_payload([])["by_lane"] == []


def test_usage_payload_flags_legacy_rows_whose_split_does_not_sum(tmp_path):
    store = _store_with_history(tmp_path)
    conn = _writable(store.path)
    try:
        conn.execute("update llm_calls set cache_miss_tokens = 0 where id = 2")
        conn.commit()
    finally:
        conn.close()
    with reader.open_run(store.path) as conn:
        totals = reader.usage_payload(reader.call_rows(conn))["totals"]
    assert totals["ledger_mismatch_calls"] == 1
    # cached / (cached + miss) overstates the hit share on that row; cached /
    # prompt does not — and only the flagged row changes.
    assert totals["cache_hit_pct"] == pytest.approx(810 / 1010 * 100, abs=0.1)
    assert totals["prompt_hit_pct"] == pytest.approx(810 / 2200 * 100, abs=0.1)
    assert totals["cache_hit_pct"] > totals["prompt_hit_pct"]


def test_usage_payload_ignores_rows_without_a_prompt_total(tmp_path):
    store = _store_with_history(tmp_path)
    conn = _writable(store.path)
    try:
        conn.execute("update llm_calls set prompt_tokens = NULL where id = 2")
        conn.commit()
    finally:
        conn.close()
    with reader.open_run(store.path) as conn:
        totals = reader.usage_payload(reader.call_rows(conn))["totals"]
    assert totals["ledger_mismatch_calls"] == 0


def test_checks_payload_reports_a_crashing_check_instead_of_raising(tmp_path, monkeypatch):
    store = _store_with_history(tmp_path)
    with reader.open_run(store.path) as conn:
        def boom(_ctx):
            raise IndexError("No item with that key")

        monkeypatch.setattr(reader, "collect_findings", boom)
        payload = reader.checks_payload(conn, reader.load_anchor(conn))
    assert payload["counts"]["error"] == 1
    assert payload["findings"][0]["code"] == "checks-crashed"
    assert "IndexError" in payload["findings"][0]["message"]


def test_call_rows_measure_the_proven_prefix_and_flag_a_warm_miss(tmp_path):
    store = _store_with_history(tmp_path)
    with reader.open_run(store.path) as conn:
        rows = reader.call_rows(conn)
    first, second = rows
    assert first["prefix_share_pct"] is None
    assert second["prefix_share_pct"] >= CACHE_FLOOR * 100
    assert second["system_stable"] is True
    assert second["verdict"] == "prefix shared but not cached"
    payload = reader.call_payload(second, None)
    assert payload["cache_hit_pct"] == 0.8
    assert payload["tool_calls"] == []
    assert payload["has_envelope"] is True
    assert payload["reasoning_chars"] == 0
    assert payload["real"] is None


def test_a_miss_after_the_provider_ttl_reads_as_expiry(tmp_path):
    store = _store_with_history(tmp_path)
    store.conn.execute("UPDATE llm_calls SET t_h = t_h + 3.0 WHERE id = "
                       "(SELECT MAX(id) FROM llm_calls)")
    store.conn.commit()
    with reader.open_run(store.path) as conn:
        second = reader.call_rows(conn)[1]
    assert second["verdict"].startswith("cache expired after ")


def test_call_rows_flag_a_re_bill_past_the_block_floor(tmp_path):
    """With the prefix intact and the hit above the floor, cached is held to
    128 * floor(prev prompt / 128); below it, the backend was behind and
    re-billed tokens that were already sent."""
    store = _store_with_history(tmp_path)
    conn = _writable(store.path)
    try:
        conn.execute("update llm_calls set cached_tokens = 720, "
                     "cache_miss_tokens = 480 where id = 2")
        conn.commit()
    finally:
        conn.close()
    with reader.open_run(store.path) as conn:
        second = reader.call_rows(conn)[1]
    assert second["verdict"] == "re-billed 176 tokens past the block floor"


def _writable(path: str) -> sqlite3.Connection:
    """A write connection for test setup (the read model itself stays ro)."""
    return sqlite3.connect(path)


def test_call_rows_flag_a_changed_system_prefix(tmp_path):
    store = _store_with_history(tmp_path)
    drifted = json.loads(json.dumps(ENVELOPE_A))
    drifted["system"] = "different"
    drifted["messages"] = drifted["messages"][:-1] + [{"role": "user", "content": "z"}]
    conn = _writable(store.path)
    try:
        conn.execute("update llm_calls set repro_json = ? where id = 2",
                     (json.dumps(drifted),))
        conn.commit()
    finally:
        conn.close()
    with reader.open_run(store.path) as conn:
        rows = reader.call_rows(conn)
    assert rows[1]["system_stable"] is False
    assert rows[1]["verdict"] == "stable prefix CHANGED"


def test_call_rows_flag_a_tool_menu_break(tmp_path):
    """The schemas sit between the system block and the conversation: a proven
    menu difference kills the prefix there even when every message matches."""
    store = _store_with_history(tmp_path)
    first = json.loads(json.dumps(ENVELOPE_A))
    first["tools"] = [{"type": "function", "function": {"name": "probe"}}]
    second = json.loads(json.dumps(ENVELOPE_A))
    second["messages"] = second["messages"][:-1] + [{"role": "user", "content": "z"}]
    second["tools"] = [{"type": "function", "function": {"name": "other"}}]
    conn = _writable(store.path)
    try:
        conn.execute("update llm_calls set repro_json = ? where id = 1",
                     (json.dumps(first),))
        conn.execute("update llm_calls set repro_json = ? where id = 2",
                     (json.dumps(second),))
        conn.commit()
    finally:
        conn.close()
    with reader.open_run(store.path) as conn:
        rows = reader.call_rows(conn)
    assert rows[1]["system_stable"] is True
    assert rows[1]["verdict"] == "tool menu differs from the previous call"
    assert rows[1]["prefix_share_pct"] < CACHE_FLOOR * 100


def test_a_menu_record_gap_proves_nothing(tmp_path):
    """Only two literal menus can claim a change. A record without one — an
    old mainline envelope, or an aux-shaped record — proves nothing either
    way, and the walk treats it as matching."""
    store = _store_with_history(tmp_path)
    first = json.loads(json.dumps(ENVELOPE_A))
    first["tools"] = [{"type": "function", "function": {"name": "probe"}}]
    gap = json.loads(json.dumps(ENVELOPE_A))
    gap["messages"] = gap["messages"][:-1] + [{"role": "user", "content": "z"}]
    conn = _writable(store.path)
    try:
        conn.execute("update llm_calls set repro_json = ? where id = 1",
                     (json.dumps(first),))
        conn.execute("update llm_calls set repro_json = ? where id = 2",
                     (json.dumps(gap),))
        conn.commit()
    finally:
        conn.close()
    with reader.open_run(store.path) as conn:
        rows = reader.call_rows(conn)
    assert rows[1]["verdict"] != "tool menu differs from the previous call", (
        "a menu gap is not a claim"
    )

    # An aux-shaped record is a gap too: its shape proves nothing.
    aux = json.loads(json.dumps(ENVELOPE_A))
    aux["messages"] = aux["messages"][:-1] + [{"role": "user", "content": "z"}]
    aux["kwargs"] = {"system": "s", "json_mode": True}
    conn = _writable(store.path)
    try:
        conn.execute("update llm_calls set repro_json = ? where id = 2",
                     (json.dumps(aux),))
        conn.commit()
    finally:
        conn.close()
    with reader.open_run(store.path) as conn:
        rows = reader.call_rows(conn)
    assert rows[1]["verdict"] != "tool menu differs from the previous call"


def test_aux_envelope_hoists_the_kwargs_system(tmp_path):
    """The metered aux lane nests the system under kwargs; the panel sees it."""
    store = _store_with_history(tmp_path)
    env_a = cache_audit.envelope_of({"repro_json": json.dumps(ENVELOPE_A)})
    assert env_a is not None
    mainline_system = env_a["system"]
    aux = {
        "messages": [{"role": "user", "content": "plan"}],
        "kwargs": {"system": mainline_system, "json_mode": True},
    }
    conn = _writable(store.path)
    try:
        conn.execute(
            "update llm_calls set role = 'aux_day_planner', repro_json = ? where id = 2",
            (json.dumps(aux),),
        )
        conn.commit()
    finally:
        conn.close()
    hoisted = cache_audit.envelope_of({"repro_json": json.dumps(aux)})
    assert hoisted is not None
    assert hoisted["system"] == mainline_system
    assert hoisted["kwargs"]["system"] == mainline_system, "the hoist is additive"
    with reader.open_run(store.path) as conn:
        rows = reader.call_rows(conn)
        payload = calls.context_payload(conn, None, call_id=2, context_window=1_000_000)
    assert rows[1]["system_stable"] is True, "same base prefix after hoisting"
    assert payload["system_parts"], "the hoisted system prices into blocks"
    assert sum(p["priced_tokens"] for p in payload["system_parts"]) > 0


def test_call_rows_limit_keeps_the_newest_but_the_order_oldest_first(tmp_path):
    store = _store_with_history(tmp_path)
    with reader.open_run(store.path) as conn:
        rows = reader.call_rows(conn, limit=1)
    assert [row["id"] for row in rows] == [2]
    assert rows[0]["prefix_share_pct"] is None


def test_tool_schemas_come_from_the_wire_dump_or_the_build_menu(tmp_path):
    """The call's own wire dump comes first, the build's menu after it.

    The dump holds the request bytes as they went out, so the schemas come
    back verbatim. A call with no dump falls back to the menu every
    canonical call rides — read from the code that defines it, never a
    name-only guess.
    """
    store = _store_with_history(tmp_path)
    whole = [tool["name"] for tool in TOOL_SCHEMAS]
    sent = [{"type": "function", "function": tool} for tool in TOOL_SCHEMAS]

    with reader.open_run(store.path) as conn:
        row = db.rows(conn, "select * from llm_calls where id = 1")[0]

    # No wire dump on disk: the build's menu, and the label says why.
    tools, source = calls.tool_schemas_for(row, run_path=store.path)
    assert [tool["name"] for tool in tools] == whole
    assert "harness/tools.py" in source and "no wire dump" in source

    # The call's own dump wins, verbatim (the OpenAI wrapper, as sent).
    wire_dir = Path(store.path).parent / "wire"
    wire_dir.mkdir(parents=True, exist_ok=True)
    body = {"messages": [{"role": "system", "content": ENVELOPE_A["system"]},
                         *ENVELOPE_A["messages"]],
            "tools": sent}
    (wire_dir / "00001_20260101-000000.json").write_text(
        json.dumps(body), encoding="utf-8")
    tools, source = calls.tool_schemas_for(row, run_path=store.path)
    assert tools == sent
    assert "wire dump" in source and f"{len(sent)} schemas as sent" in source

    # A dump without a menu says exactly that, never a code-menu guess.
    body["tools"] = None
    (wire_dir / "00001_20260101-000000.json").write_text(
        json.dumps(body), encoding="utf-8")
    tools, source = calls.tool_schemas_for(row, run_path=store.path)
    assert tools == []
    assert "no tool menu" in source


def test_find_runs_ignores_a_dangling_symlink(tmp_path):
    (tmp_path / "ok").mkdir()
    good = tmp_path / "ok" / "real.db"
    good.write_bytes(b"")
    (tmp_path / "gone.db").symlink_to(tmp_path / "missing-target")
    runs = reader.find_runs(tmp_path)
    assert [ref.label for ref in runs] == ["ok/real"]
    assert runs[0].wal_mtime is None


def test_envelope_rejects_json_that_is_not_an_object():
    assert cache_audit.envelope_of({"repro_json": None}) is None
    assert cache_audit.envelope_of({"repro_json": "[1, 2]"}) is None
    assert cache_audit.envelope_of({"repro_json": "{not json"}) is None
    assert cache_audit.envelope_of({"repro_json": '{"system": "s"}'}) == {"system": "s"}


def test_call_detail_tolerates_unparseable_meta(tmp_path):
    store = _store_with_history(tmp_path)
    conn = _writable(store.path)
    try:
        conn.execute("update llm_calls set meta = ? where id = 1", ("{broken",))
        conn.commit()
    finally:
        conn.close()
    with reader.open_run(store.path) as conn:
        detail = reader.call_detail(conn, None, 1)
    assert detail is not None
    assert detail["meta"] == {}
    assert detail["reasoning"] == ""


def test_context_payload_reports_the_latest_call_and_its_provenance(tmp_path):
    store = _store_with_history(tmp_path)
    with reader.open_run(store.path) as conn:
        payload = reader.context_payload(conn, reader.load_anchor(conn), call_id=None,
                                        context_window=1_000_000)
    assert payload["available"] is True
    assert payload["call"]["id"] == 2
    # The call's own usage split drives the marks: 10 of 1200 tokens cached,
    # so nothing in the conversation sits inside the cached prefix.
    assert payload["prefix"]["source"] == "provider"
    assert payload["prefix"]["shared_messages"] == 0
    assert payload["prefix"]["fresh_tokens"] == 1190
    assert payload["prefix"]["system_stable"] is True
    # No wire dump beside this store: the constant menu comes from the code
    # that sends it — whatever ``TOOL_SCHEMAS`` holds in this build.
    assert [tool["name"] for tool in payload["tools"]] == [
        t["name"] for t in TOOL_SCHEMAS
    ]
    assert "harness/tools.py" in payload["tools_source"]


def test_call_detail_renders_the_envelope_and_reports_hash_only_rows(tmp_path):
    store = _store_with_history(tmp_path)
    with reader.open_run(store.path) as conn:
        detail = reader.call_detail(conn, reader.load_anchor(conn), 1)
        assert detail is not None
        assert detail["envelope"]["system"].startswith("You are Lily")
        assert detail["reasoning"] == "thinking"
        assert detail["response"] == "hi back"
        assert detail["meta"]["tool_calls"] == ["record_reply"]
        assert reader.call_detail(conn, None, 999) is None
    hash_only = _store_with_history(tmp_path / "plain", audit=False)
    with reader.open_run(hash_only.path) as conn:
        detail = reader.call_detail(conn, None, 1)
    assert detail is not None and detail["envelope_available"] is False
    # No envelope to price, and the constant menu still rode the call.
    assert [tool["name"] for tool in detail["tools"]] == [
        t["name"] for t in TOOL_SCHEMAS
    ]


def test_events_payload_filters_by_cursor_and_reports_the_newest(tmp_path):
    store = _store_with_history(tmp_path)
    with reader.open_run(store.path) as conn:
        anchor = reader.load_anchor(conn)
        everything = reader.events_payload(conn, anchor)
        assert everything["returned"] == len(everything["events"])
        newest = everything["latest_seq"]
        page = reader.events_payload(conn, anchor, after=everything["events"][0]["seq"])
        assert page["events"][-1]["seq"] == newest
        assert len(page["events"]) < len(everything["events"])
        empty = reader.events_payload(conn, anchor, after=newest)
        assert empty["events"] == [] and empty["latest_seq"] == newest
        truncated = reader.events_payload(conn, anchor, limit=2)
        assert truncated["truncated"] is True and len(truncated["events"]) == 2


def test_checks_payload_reports_the_inspector_verdicts(tmp_path):
    store = _store_with_history(tmp_path)
    # A model id the rate table does not know is a WARN, so the warn bucket
    # has a real row to count.
    store.conn.execute("update llm_calls set model = 'unknown-model' where id = 2")
    store.conn.commit()
    with reader.open_run(store.path) as conn:
        payload = reader.checks_payload(conn, reader.load_anchor(conn))
    assert payload["counts"]["warn"] >= 1
    assert any(finding["code"] == "cost-rates-unknown"
               for finding in payload["findings"])
    assert all(finding["severity"] in {"error", "warn", "info"} for finding in payload["findings"])


def test_latest_ids_and_run_summary(tmp_path):
    store = _store_with_history(tmp_path)
    ref = reader.find_runs(tmp_path)[0]
    with reader.open_run(store.path) as conn:
        latest = reader.latest_ids(conn)
    assert latest["call_id"] == 2 and latest["message_id"] == 2
    summary = reader.run_summary(ref, now=ref.mtime, context_window=555)
    assert summary["calls"] == 2
    assert summary["model"] == "deepseek/deepseek-v4-flash"
    assert summary["lane"] == "product"
    assert summary["context_window"] == 555
    assert summary["active"] is True
    assert summary["idle_s"] == 0.0
    assert summary["usage"]["calls"] == 2


def test_deployments_parse_launchers_and_match_only_their_databases(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    root = tmp_path / "repo"
    (root / "results" / "live-companion").mkdir(parents=True)
    (root / "results" / "profiles" / "smoke").mkdir(parents=True)
    (root / "results" / "decision-probe").mkdir(parents=True)
    telegram_db = root / "results" / "live-companion" / "companion.db"
    cli_db = root / "results" / "profiles" / "smoke" / "companion.db"
    probe_db = root / "results" / "decision-probe" / "decision_probe.db"
    for path in (telegram_db, cli_db, probe_db):
        path.write_bytes(b"")

    (scripts / "live_telegram.sh").write_text(
        "exec .venv/bin/python -m experiments.live_companion --channel telegram "
        "--db results/live-companion/companion.db --condition FULL\n")
    (scripts / "live_cli.sh").write_text(
        'DB="$REPO/results/profiles/$PROFILE/companion.db"\n'
        "exec .venv/bin/python -m experiments.live_companion --channel cli "
        '--db "$DB" --enable-commands\n')
    (scripts / "live_old.sh.bak").write_text("--db results/retired/companion.db\n")

    found = db.deployments(scripts_dir=scripts, root=root)
    assert sorted(item.channel for item in found) == ["cli", "telegram"]
    assert all(item.pattern.startswith(str(root)) for item in found)
    assert db.deployments(scripts_dir=tmp_path / "missing", root=root) == []
    (scripts / "live_nodb.sh").write_text("echo nothing to deploy\n")
    assert sorted(item.channel for item in db.deployments(scripts_dir=scripts, root=root)) \
        == ["cli", "telegram"]  # a launcher without --db is skipped
    blocked = scripts / "live_blocked.sh"
    blocked.write_text('--db "results/x/companion.db"\n')
    blocked.chmod(0o000)
    assert db.deployments(scripts_dir=scripts, root=root) is not None  # unreadable: skipped
    blocked.chmod(0o644)
    not_a_dir = tmp_path / "plain-file"
    not_a_dir.write_text("x")
    assert db.deployments(scripts_dir=not_a_dir, root=root) == []
    closed = tmp_path / "closed-dir"
    closed.mkdir()
    closed.chmod(0o000)
    assert db.deployments(scripts_dir=closed, root=root) == []  # unreadable dir
    closed.chmod(0o755)

    table = db.deployed_runs(scripts_dir=scripts, root=root)
    assert table[str(telegram_db.resolve())].channel == "telegram"
    assert table[str(cli_db.resolve())].channel == "cli"
    assert str(probe_db.resolve()) not in table
    assert db.deployment_for(probe_db, table) is None
    assert db.deployment_for(telegram_db, table) is not None


def test_runs_payload_hides_probe_runs_unless_asked(tmp_path, monkeypatch):
    _store_with_history(tmp_path)
    monkeypatch.setattr(reader, "deployed_runs", lambda root=None: {})
    monkeypatch.setattr(reader, "live_processes", lambda pattern="live_companion": {})
    hidden = reader.runs_payload(tmp_path, context_window=100)
    assert hidden["runs"] == []
    assert (hidden["deployed"], hidden["total"]) == (0, 1)
    full = reader.runs_payload(tmp_path, context_window=100, include_all=True)
    assert len(full["runs"]) == 1
    assert full["runs"][0]["deployed"] is None


def test_runs_payload_marks_a_deployed_run(tmp_path, monkeypatch):
    store = _store_with_history(tmp_path)
    deployment = db.Deployment(channel="telegram", script="live_telegram.sh", pattern="*")
    monkeypatch.setattr(
        reader, "deployed_runs",
        lambda root=None: {str(Path(store.path).resolve()): deployment})
    monkeypatch.setattr(reader, "live_processes", lambda pattern="live_companion": {})
    payload = reader.runs_payload(tmp_path, context_window=100)
    assert [run["deployed"] for run in payload["runs"]] == ["telegram"]
    assert payload["runs"][0]["deployed_by"] == "live_telegram.sh"

def test_live_processes_map_databases_to_pids(monkeypatch, tmp_path):
    class Completed:
        returncode = 0
        stdout = (
            "  PID ARGS\n"
            "  877 .venv/bin/python -m experiments.live_companion --channel telegram "
            "--db results/live-companion/companion.db --condition FULL\n"
            " 1537 /app/.venv/bin/python -m src.deriver\n"
            " 900 python -m experiments.live_companion --db /abs/other.db --seed 1\n"
            " 901 python -m experiments.live_companion --db\n"
        )

    monkeypatch.setattr(db.subprocess, "run", lambda *a, **k: Completed())
    found = reader.live_processes()
    relative = str((reader.repo_root() / "results/live-companion/companion.db").resolve())
    assert found[relative] == 877
    assert found["/abs/other.db"] == 900
    assert len(found) == 2


def test_live_processes_without_ps_is_empty(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("no ps here")

    monkeypatch.setattr(db.subprocess, "run", boom)
    assert reader.live_processes() == {}


def test_run_summary_reports_process_liveness(tmp_path, monkeypatch):
    _store_with_history(tmp_path)
    ref = reader.find_runs(tmp_path)[0]
    monkeypatch.setattr(reader, "live_processes", lambda pattern="live_companion": {})
    summary = reader.run_summary(ref, now=ref.mtime, context_window=10)
    assert summary["process_up"] is False
    assert summary["pid"] is None
    monkeypatch.setattr(reader, "live_processes",
                        lambda pattern="live_companion": {str(ref.path.resolve()): 4242})
    assert reader.run_summary(ref, now=ref.mtime, context_window=10)["pid"] == 4242


def test_run_detail_assembles_every_panel(tmp_path):
    _store_with_history(tmp_path)
    ref = reader.find_runs(tmp_path)[0]
    detail = reader.run_detail(ref, context_window=1000)
    assert set(detail) == {"summary", "clock", "usage", "counters", "checks", "latest",
                           "calls", "events", "context"}
    assert detail["counters"]["messages"] == 2
    assert detail["context"]["call"]["id"] == 2
    trimmed = reader.run_detail(ref, context_window=1000, call_id=1, limit=1)
    assert trimmed["context"]["call"]["id"] == 1
    assert len(trimmed["calls"]) == 1


def test_run_detail_on_a_store_with_no_calls(tmp_path):
    (tmp_path / "fresh").mkdir(parents=True, exist_ok=True)
    make_store(tmp_path, "fresh/companion.db")
    ref = reader.find_runs(tmp_path)[0]
    detail = reader.run_detail(ref, context_window=1000)
    assert detail["summary"]["calls"] == 0
    assert detail["context"]["available"] is False
    assert detail["calls"] == []


# --------------------------------------------------------------------- server
@pytest.fixture()
def live_server(tmp_path):
    _store_with_history(tmp_path)
    app = server_mod.serve(host="127.0.0.1", port=0, root=tmp_path, context_window=1234,
                           announce=False)
    thread = threading.Thread(target=app.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{app.server_address[1]}"
    try:
        yield app, base, tmp_path
    finally:
        app.shutdown()
        app.server_close()
        thread.join(timeout=5)


def _get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _json(url: str) -> dict:
    status, body = _get(url)
    assert status == 200, body
    return json.loads(body)


def test_server_serves_the_page_and_the_run_list(live_server):
    app, base, tmp_path = live_server
    status, body = _get(f"{base}/")
    assert status == 200 and b"Harness observability" in body
    status, css = _get(f"{base}/static/app.css")
    assert status == 200 and css
    runs = _json(f"{base}/api/runs")
    assert runs["root"] == str(tmp_path)
    # A fixture database is nobody's deployment, so the default list hides it.
    assert runs["runs"] == [] and runs["total"] == 1 and runs["deployed"] == 0
    runs = _json(f"{base}/api/runs?all=1")
    assert runs["root"] == str(tmp_path)
    assert len(runs["runs"]) == 1
    assert runs["runs"][0]["label"] == "runs/companion"
    assert runs["runs"][0]["context_window"] == 1234
    assert runs["runs"][0]["active"] is True
    newest = app.state.resolve_run(None)
    assert newest is not None and str(newest.path) == runs["runs"][0]["path"]


def test_server_run_endpoints(live_server):
    app, base, tmp_path = live_server
    run_id = urllib.parse.quote(_json(f"{base}/api/runs?all=1")["runs"][0]["path"])
    quoted = urllib.parse.quote(run_id)
    detail = _json(f"{base}/api/run?id={quoted}")
    assert detail["summary"]["calls"] == 2
    events = _json(f"{base}/api/run/events?id={quoted}&limit=3")
    assert events["latest_seq"] > 0
    context = _json(f"{base}/api/run/context?id={quoted}&call=1")
    assert context["call"]["id"] == 1
    call = _json(f"{base}/api/run/call?id={quoted}&call=2")
    assert call["envelope"]["messages"][0]["content"] == "hi"
    assert _json(f"{base}/api/run?id={quoted}&limit=1")["summary"]["calls"] == 2


def test_server_rejects_unknown_endpoints_runs_and_paths(live_server):
    app, base, tmp_path = live_server
    status, _ = _get(f"{base}/api/nope")
    assert status == 404
    status, _ = _get(f"{base}/api/run?id={tmp_path}/runs/missing.db")
    assert status == 404
    status, _ = _get(f"{base}/api/run/call?id={urllib.parse.quote(str(tmp_path / 'runs' / 'companion.db'))}&call=99")
    assert status == 404
    status, _ = _get(f"{base}/static/../reader.py")
    assert status == 404
    status, _ = _get(f"{base}/nope")
    assert status == 404
    assert app.state.resolve_run(str(tmp_path / "nope.db")) is None


def test_server_params_survive_garbage(live_server):
    app, base, tmp_path = live_server
    runs = _json(f"{base}/api/runs")
    assert runs["runs"] == [] and runs["deployed"] == 0  # not deployed
    runs = _json(f"{base}/api/runs?all=1")
    run_id = urllib.parse.quote(runs["runs"][0]["path"])
    payload = _json(f"{base}/api/run/events?id={run_id}&after=abc&limit=xyz")
    assert payload["returned"] > 0


def test_study_endpoints_answer_from_the_run(live_server):
    """The study panels read the same run the rest of the app is showing."""
    app, base, tmp_path = live_server
    runs = _json(f"{base}/api/runs?all=1")
    run_id = urllib.parse.quote(runs["runs"][0]["path"])

    day = _json(f"{base}/api/study/day?id={run_id}")
    assert day["day"] >= 0
    assert len(day["circadian"]) == 49          # sampled every half hour
    assert {"agenda", "proactive", "messages", "cycle", "mood_series",
            "rhythm", "panels", "dates", "span"} <= set(day)
    assert set(day["panels"]) == {"proactive", "mode", "marks", "talks",
                                  "contact", "contact_days"}

    status, _ = _get(f"{base}/api/study/day?id={tmp_path}/nope.db")
    assert status == 404


def test_stream_emits_a_probe_frame(live_server):
    app, base, tmp_path = live_server
    runs = _json(f"{base}/api/runs")
    assert runs["runs"] == [] and runs["deployed"] == 0  # not deployed
    runs = _json(f"{base}/api/runs?all=1")
    run_id = urllib.parse.quote(runs["runs"][0]["path"])
    with urllib.request.urlopen(f"{base}/api/run/stream?id={run_id}", timeout=15) as stream:
        chunk = stream.readline() + stream.readline()
    assert b"data:" in chunk
    payload = json.loads(chunk.split(b"data: ", 1)[1].strip())
    assert payload["call_id"] == 2
    assert payload["size"] > 0
    assert "mtime" in payload and "call_id" in payload
    assert "now" not in payload  # the page ticks its own clock


def test_stream_rejects_an_unknown_run(live_server):
    app, base, tmp_path = live_server
    status, _ = _get(f"{base}/api/run/stream?id={tmp_path}/nope.db")
    assert status == 404


def test_main_runs_the_cli_and_parses_flags(monkeypatch, tmp_path):
    captured = {}

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            captured["closed"] = True

    def fake_serve(**kwargs):
        captured.update(kwargs)
        return FakeServer()

    monkeypatch.setattr("observability.__main__.serve", fake_serve)
    from observability.__main__ import main
    assert main(["--port", "9999", "--root", str(tmp_path), "--context-window", "77"]) == 0
    assert captured["port"] == 9999
    assert captured["context_window"] == 77
    assert captured["root"] == tmp_path
    assert captured["closed"] is True


def test_server_rejects_unknown_ids_on_every_run_endpoint(live_server):
    app, base, tmp_path = live_server
    missing = urllib.parse.quote(str(tmp_path / "nope.db"))
    for path in ("/api/run/events", "/api/run/context", "/api/run/call"):
        status, body = _get(f"{base}{path}?id={missing}")
        assert status == 404, (path, body)
    status, _ = _get(f"{base}/api/run/events")
    assert status == 200  # no id at all means "the newest run"


def test_server_closes_the_connection_when_the_client_vanishes(live_server, monkeypatch):
    app, base, tmp_path = live_server

    def boom(self, params):
        raise BrokenPipeError()

    monkeypatch.setattr(server_mod.Handler, "_runs", boom)
    with pytest.raises((urllib.error.URLError, ConnectionError, http.client.HTTPException)):
        _get(f"{base}/api/runs")


def test_system_rows_are_named_by_the_harness_openers():
    from harness.prompts import CLOSING_HEADER, TURN_STYLE

    envelope = {"messages": [
        {"role": "system", "content": TURN_STYLE},
        {"role": "system", "content": f"{CLOSING_HEADER} wrap up gently"},
        {"role": "system", "content": "Right now: at home"},
        {"role": "system", "content": "Sunday's plan:\n- gym (19:00\u201321:00)"},
        {"role": "system", "content": f"{AGENDA_HEADER}\n- read"},
        {"role": "system", "content": "STATE UPDATE \u2014 only what changed:\n- tired"},
    ]}
    labels = [node["label"] for node in context_mod.message_nodes(envelope)]
    assert labels == ["writing guidance", "closing guidance", "state card",
                      "day plan", "day plan", "card update"]


def test_a_calendar_block_is_named_by_its_source_not_its_description():
    """The week's blocks show a tag; the planner's long activity text is the
    pop-up. A routine that is a session of an interest takes the interest's
    name, by the harness' own ``routine_covers`` rule."""
    from observability.study import agenda_tag

    sources = {"arcs": {"arc_1": "pottery"},
               "interests": ["mathematics", "history", "baking"]}
    assert agenda_tag("interest", "baking", sources) == "baking"
    assert agenda_tag("routine", "math practice", sources) == "mathematics"
    assert agenda_tag("routine", "read history", sources) == "history"
    assert agenda_tag("routine", "evening walk", sources) == "evening walk"
    assert agenda_tag("arc", "arc_1", sources) == "pottery"
    assert agenda_tag("commitment", "school", sources) == "classes"
    assert agenda_tag("errand", "groceries", sources) == "errand"
    assert agenda_tag("self", "self", sources) == "her plan"
