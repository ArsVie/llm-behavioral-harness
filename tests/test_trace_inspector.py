"""The run inspector: every check fires on the shape it names, and stays quiet
on a clean run.

The fixtures build the tables with raw SQL rather than through ``SQLiteStore``,
so the tests do not depend on the current schema either.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from harness import cache_audit, trace


def _db(tmp_path, name="run.db"):
    path = tmp_path / name
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        create table kv_store (key text primary key, value text);
        create table messages (
            id integer primary key, role text, content text, t_h real,
            day integer, proactive integer default 0, meta text,
            conversation_id text);
        create table conversations (
            id text primary key, opened_t_h real, closed_t_h real,
            opened_by text, close_reason text);
        create table agenda_items (
            id text primary key, day integer, start_t_h real, end_t_h real,
            activity text, source_type text, source_id text, salience real,
            status text);
        create table life_arcs (
            id text primary key, name text, interest text, progress real,
            status text, next_intention text);
        create table steering_queue (
            id integer primary key, day integer, t_h real, kind text,
            payload_json text, delivered_t_h real, boundary text,
            status text, seen_turn_id text, attempts integer default 0);
        create table decision_records (
            id integer primary key, day integer, t_h real, popup_kind text,
            event_id text, event_label text, state_label text, time text,
            inputs_json text, raw_reply text, verdict_json text,
            source text, transport text, delivered_t_h real,
            budget_consumed integer, replay_id text);
        create table state_events (
            id integer primary key, day integer, t_h real, event text,
            detail text);
        create table llm_calls (
            id integer primary key, day integer, t_h real, role text,
            model text, prompt_hash text, response text, meta text,
            repro_json text, prompt_tokens integer, completion_tokens integer,
            total_tokens integer, cached_tokens integer,
            cache_miss_tokens integer, lane text, raw_cost real);
        create table memory_episodes (
            id text primary key, summary text, category text,
            occurred_at_t_h real, importance real, affect_json text,
            verbatim_anchors_json text, tags_json text,
            source_turn_ids_json text);
        create table user_model_assertions (
            seq integer primary key, key text, value text, confidence real,
            updated_at_t_h real, status text, category text);
        """
    )
    return conn, path


def _ctx(path):
    conn = trace.open_db(path)
    return trace.Ctx(conn=conn, anchor=trace.load_anchor(conn))


def _codes(path):
    ctx = _ctx(path)
    try:
        found = [f for check in trace.CHECKS for f in check(ctx)]
    finally:
        ctx.conn.close()
    return {f.code: f for f in found}


def _call(env: dict, **kw) -> tuple:
    base = {"prompt": 1000, "cached": 900, "lane": "product", "cost": 0.01,
            "role": "chat", "model": "deepseek/deepseek-v4-flash"}
    base.update(kw)
    return (
        0, base.get("t", 1.0), base["role"], base["model"], "h", "r", None, json.dumps(env),
        base["prompt"], 10, base["prompt"] + 10, base["cached"], 0,
        base["lane"], base["cost"],
    )


# a clean run is quiet


def test_a_clean_run_reports_nothing(tmp_path):
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "user", "hi", 1.0, 0), (2, "assistant", "hey", 1.0, 0),
         (3, "user", "more", 2.0, 0), (4, "assistant", "sure", 2.0, 0)],
    )
    env1 = {"system": "PERSONA", "messages": [
        {"role": "user", "content": "hi"}, {"role": "system", "content": "c"}]}
    env2 = {"system": "PERSONA", "messages": [
        {"role": "user", "content": "hi"},
        {"role": "system", "content": "c"},
        {"role": "assistant", "content": "hey"},
        {"role": "system", "content": "c2"}]}
    conn.executemany(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [_call(env1), _call(env2)],
    )
    conn.commit()
    conn.close()
    assert _codes(path) == {}


def test_checks_exit_code_is_zero_on_a_clean_run(tmp_path):
    conn, path = _db(tmp_path)
    conn.commit()
    conn.close()
    assert trace.main(["checks", "--db", str(path)]) == 0


# the negotiation that never got its decision


def _informed_then_forced(conn, *, afk=21.88, resolved=23.0):
    snaps = [
        {"item_id": "ag1", "activity": "read history", "phase": "inform",
         "informed": False, "start_t_h": 21.84, "end_t_h": 22.59,
         "delay_count": 0, "afk_deadline_t_h": None,
         "resolved_action": None, "resolved_t_h": None},
        {"item_id": "ag1", "activity": "read history", "phase": "decide",
         "informed": True, "start_t_h": 21.84, "end_t_h": 22.59,
         "delay_count": 0, "afk_deadline_t_h": afk,
         "resolved_action": None, "resolved_t_h": None},
        {"item_id": "ag1", "activity": "read history",
         "phase": "resolved_forced", "informed": True, "start_t_h": 21.84,
         "end_t_h": 22.59, "delay_count": 0, "afk_deadline_t_h": afk,
         "resolved_action": "forced", "resolved_t_h": resolved},
    ]
    conn.executemany(
        "insert into state_events (day,t_h,event,detail) values (?,?,?,?)",
        [(0, 21.7 + i * 0.1, "negotiation_state", json.dumps(s))
         for i, s in enumerate(snaps)],
    )


def test_a_due_afk_leg_that_never_ran_is_an_error(tmp_path):
    conn, path = _db(tmp_path)
    _informed_then_forced(conn)
    conn.commit()
    conn.close()
    found = _codes(path)
    assert "afk-decide-never-ran" in found
    assert found["afk-decide-never-ran"].severity == trace.ERROR
    assert "informed-never-decided" in found


def test_an_afk_deadline_past_the_window_is_not_a_missed_leg(tmp_path):
    """A deadline outside the window is the backstop's business, not a
    missed decide leg — the check must not cry wolf on it."""
    conn, path = _db(tmp_path)
    _informed_then_forced(conn, afk=23.5, resolved=23.6)
    conn.commit()
    conn.close()
    assert "afk-decide-never-ran" not in _codes(path)


def test_a_model_decide_leg_clears_informed_never_decided(tmp_path):
    conn, path = _db(tmp_path)
    _informed_then_forced(conn)
    conn.execute(
        "insert into decision_records (day,t_h,popup_kind,event_id,"
        "state_label,source,verdict_json) values (?,?,?,?,?,?,?)",
        (0, 22.0, "tool_decide_event", "ag1", "decide", "model",
         json.dumps({"initiate": True})),
    )
    conn.commit()
    conn.close()
    assert "informed-never-decided" not in _codes(path)


# the decision lane


def test_prose_replies_are_counted_against_the_verdicts(tmp_path):
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into decision_records (day,t_h,popup_kind,event_id,"
        "state_label,source,verdict_json) values (?,?,?,?,?,?,?)",
        (0, 1.0, "tool_decide_event", "ag1", "start", "model", "{}"),
    )
    conn.executemany(
        "insert into state_events (day,t_h,event,detail) values (?,?,?,?)",
        [(0, 1.0, "decision_parse_failed", json.dumps(
            {"decision_id": "steer-1", "popup_kind": "tool_decide_event",
             "parse_failure_mode": "requeue", "raw_excerpt": "*giggles*"}))
         for _ in range(3)],
    )
    conn.commit()
    conn.close()
    found = _codes(path)
    assert found["decision-prose-reply"].severity == trace.ERROR
    assert "3 of 4" in found["decision-prose-reply"].message


def test_an_abandoned_boundary_steer_is_an_error(tmp_path):
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into steering_queue (id,day,t_h,kind,payload_json,status,"
        "attempts) values (?,?,?,?,?,?,?)",
        (1, 0, 7.92, "event_popup",
         json.dumps({"event": "math practice", "state": "start"}),
         "abandoned", 3),
    )
    conn.commit()
    conn.close()
    assert _codes(path)["steer-abandoned"].severity == trace.ERROR


def test_a_placeholder_event_name_is_flagged(tmp_path):
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into steering_queue (id,day,t_h,kind,payload_json,status) "
        "values (?,?,?,?,?,?)",
        (1, 0, 20.5, "user_message_mid_turn",
         json.dumps({"event": "?", "state": "in_progress"}), "delivered"),
    )
    conn.commit()
    conn.close()
    assert _codes(path)["steer-placeholder-event"].severity == trace.WARN


# the persisted stream


def test_two_system_messages_in_a_row_are_the_architecture(tmp_path):
    """The day block and the opening card are adjacent on every quiet
    day."""
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "system", "Sunday's plan:\n - gym", 1.0, 0),
         (2, "system", "AFFECTIVE BEARING:\nbright", 1.0, 0)],
    )
    conn.commit()
    conn.close()
    found = _codes(path)
    assert "adjacent-system-messages" not in found
    assert "superseded-state-cards" not in found


def test_a_pile_of_superseded_cards_is_reported(tmp_path):
    """Each card change appends a row and never retracts the last one."""
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(i, "system", f"AFFECTIVE BEARING:\nbright {i}", float(i), 0)
         for i in range(1, 6)],
    )
    conn.commit()
    conn.close()
    assert _codes(path)["superseded-state-cards"].severity == trace.WARN


def test_a_pile_of_superseded_updates_is_also_reported(tmp_path):
    """Mid-day UPDATE rows are card rows too: the pile still reads as
    superseded state."""
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "system", "AFFECTIVE BEARING:\nbright", 1.0, 0)]
        + [(i, "system",
            f"STATE UPDATE:\nAFFECTIVE BEARING:\nbright {i}",
            float(i), 0)
           for i in range(2, 5)]
        # One row in the lead an earlier build wrote: the check must read a
        # stream that spans the rename, because the live one does.
        + [(5, "system",
            "STATE UPDATE — only what changed:\nAFFECTIVE BEARING:\nbright 5",
            5.0, 0)],
    )
    conn.commit()
    conn.close()
    assert _codes(path)["superseded-state-cards"].severity == trace.WARN


def test_a_second_full_card_on_one_day_is_a_re_send(tmp_path):
    """One full card per day: a second one mid-day is the restart re-send
    (a missing memo read an already-carded day as the day's first)."""
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "system", "AFFECTIVE BEARING:\nbright", 24.2, 1),
         (2, "system", "AFFECTIVE BEARING:\nbright", 26.1, 1),
         (3, "system",
          "STATE UPDATE:\nAFFECTIVE BEARING:\nbright",
          27.0, 1)],
    )
    conn.commit()
    conn.close()
    finding = _codes(path)["day-card-resent"]
    assert finding.severity == trace.WARN
    assert "day 1" in finding.detail[0] and "#1" in finding.detail[0]

    # One full card plus updates is the healthy shape: no finding.
    conn, path = _db(tmp_path, "ok.db")
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "system", "AFFECTIVE BEARING:\nbright", 24.2, 1),
         (2, "system",
          "STATE UPDATE:\nAFFECTIVE BEARING:\nbright",
          26.1, 1)],
    )
    conn.commit()
    conn.close()
    assert "day-card-resent" not in _codes(path)


def test_full_bodied_second_cards_are_read_from_the_writer_events(tmp_path):
    """A second full-SHAPED card is not a defect by itself: the writer writes the
    full body when a section update would not be smaller. With the writer's own
    events the check counts FIRST-OF-DAY writes, and only a second one is the
    memo-loss re-send (2026-10-17: all four days flagged in the 2026-10-13 run
    were the by-design branch)."""
    # Two full-bodied cards, one first-of-day write each: by design, no finding.
    conn, path = _db(tmp_path, "by_design.db")
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "system", "AFFECTIVE BEARING:\nbright", 24.2, 1),
         (2, "system", "AFFECTIVE BEARING:\nbright, lively", 26.1, 1)],
    )
    conn.executemany(
        "insert into state_events (id,day,t_h,event,detail) values (?,?,?,?,?)",
        [(1, 1, 24.2, "state_card",
          json.dumps({"chars": 20, "day": 1, "first_of_day": True, "shape": "full"})),
         (2, 1, 26.1, "state_card",
          json.dumps({"chars": 28, "day": 1, "first_of_day": False, "shape": "full"}))],
    )
    conn.commit()
    conn.close()
    assert "day-card-resent" not in _codes(path)

    # Two first-of-day writes in one day: the memo lost the day. Finding.
    conn, path = _db(tmp_path, "memo_lost.db")
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "system", "AFFECTIVE BEARING:\nbright", 24.2, 1),
         (2, "system", "AFFECTIVE BEARING:\nbright, lively", 26.1, 1)],
    )
    conn.executemany(
        "insert into state_events (id,day,t_h,event,detail) values (?,?,?,?,?)",
        [(1, 1, 24.2, "state_card",
          json.dumps({"chars": 20, "day": 1, "first_of_day": True, "shape": "full"})),
         (2, 1, 26.1, "state_card",
          json.dumps({"chars": 28, "day": 1, "first_of_day": True, "shape": "full"}))],
    )
    conn.commit()
    conn.close()
    finding = _codes(path)["day-card-resent"]
    assert finding.severity == trace.WARN
    assert "first-of-day" in finding.message
    assert "day 1" in finding.detail[0]

    # No events to read (an older run) and the second card is not a repeat
    # byte for byte: indistinguishable from the by-design body, so quiet.
    conn, path = _db(tmp_path, "old_run.db")
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "system", "AFFECTIVE BEARING:\nbright", 24.2, 1),
         (2, "system", "AFFECTIVE BEARING:\nbright, lively", 26.1, 1)],
    )
    conn.commit()
    conn.close()
    assert "day-card-resent" not in _codes(path)


def test_a_system_message_between_turns_hides_nothing(tmp_path):
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "user", "hi", 1.0, 0), (2, "assistant", "hey", 1.0, 0),
         (3, "system", "day block", 2.0, 0), (4, "user", "more", 2.0, 0),
         (5, "assistant", "sure", 2.0, 0)],
    )
    conn.commit()
    conn.close()
    found = _codes(path)
    assert "superseded-state-cards" not in found
    assert "unanswered-user-turn" not in found


def test_an_unanswered_user_turn_is_found_across_a_system_row(tmp_path):
    """The leak cleanup left a user turn with no reply and a system row
    between it and the resend; neither may hide it."""
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "user", "same text", 1.0, 0), (2, "system", "day", 2.0, 0),
         (3, "user", "same text", 2.0, 0), (4, "assistant", "hey", 2.0, 0)],
    )
    conn.commit()
    conn.close()
    found = _codes(path)
    assert found["unanswered-user-turn"].severity == trace.ERROR
    assert found["duplicate-user-turn"].severity == trace.WARN


def test_call_lines_are_not_chat_turns(tmp_path):
    """His spoken lines are ordinary user rows; a call pairs them with her
    replies, so the check must not read the voice lane as an ignored chat."""
    conn, path = _db(tmp_path)
    call = json.dumps({"channel": "call"})
    conn.executemany(
        "insert into messages (id,role,content,t_h,day,meta) values (?,?,?,?,?,?)",
        [(1, "user", "you there?", 1.0, 0, None),
         (2, "assistant", "here", 1.0, 0, None),
         (3, "user", "hi", 2.0, 0, call),
         (4, "user", "can you hear me", 2.0, 0, call),
         (5, "user", "garbled", 2.0, 0, call),
         (6, "assistant", "yes", 2.1, 0, call)],
    )
    conn.commit()
    conn.close()
    assert "unanswered-user-turn" not in _codes(path)


def test_a_chat_turn_between_call_lines_is_still_found(tmp_path):
    """The marker narrows the check, it does not silence it."""
    conn, path = _db(tmp_path)
    call = json.dumps({"channel": "call"})
    conn.executemany(
        "insert into messages (id,role,content,t_h,day,meta) values (?,?,?,?,?,?)",
        [(1, "user", "hi", 1.0, 0, None),
         (2, "assistant", "hey", 1.0, 0, None),
         (3, "user", "left hanging", 2.0, 0, None),
         (4, "user", "hi again", 3.0, 0, None),
         (5, "assistant", "hey", 3.0, 0, None),
         (6, "user", "in a call", 4.0, 0, call),
         (7, "assistant", "yes", 4.1, 0, call)],
    )
    conn.commit()
    conn.close()
    found = _codes(path)
    assert found["unanswered-user-turn"].severity == trace.ERROR
    assert "#3" in found["unanswered-user-turn"].detail[0]


# the card, metering and the cache


def test_a_skipped_item_listed_as_done_is_an_error(tmp_path):
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into agenda_items (id,day,start_t_h,end_t_h,activity,"
        "source_type,source_id,salience,status) values (?,?,?,?,?,?,?,?,?)",
        ("ag1", 0, 21.8, 22.6, "read history", "routine", "read history",
         0.8, "skipped"),
    )
    env = {"system": "P", "messages": [{"role": "system", "content":
           "TEMPORAL FRAME:\nDone earlier:\n- read history (21:50-22:35)\n"}]}
    conn.execute(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _call(env),
    )
    conn.commit()
    conn.close()
    found = _codes(path)
    assert found["card-reports-skipped-as-done"].severity == trace.ERROR


def test_a_skipped_item_under_its_own_heading_is_not_reported(tmp_path):
    """The check reads the heading ("Did not happen"), not just whether the
    activity appears anywhere in the card."""
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into agenda_items (id,day,start_t_h,end_t_h,activity,"
        "source_type,source_id,salience,status) values (?,?,?,?,?,?,?,?,?)",
        ("ag1", 0, 21.8, 22.6, "read history", "routine", "read history",
         0.8, "skipped"),
    )
    env = {"system": "P", "messages": [{"role": "system", "content":
           "TEMPORAL FRAME:\nDone earlier:\n- math practice (07:55-08:40)\n"
           "Did not happen:\n- read history (21:50-22:35)\n"}]}
    conn.execute(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _call(env),
    )
    conn.commit()
    conn.close()
    assert "card-reports-skipped-as-done" not in _codes(path)


def test_unmetered_decision_calls_are_an_error(tmp_path):
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into decision_records (day,t_h,popup_kind,event_id,"
        "state_label,source,verdict_json) values (?,?,?,?,?,?,?)",
        (0, 1.0, "tool_decide_event", "ag1", "start", "model", "{}"),
    )
    conn.execute(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _call({}),
    )
    conn.commit()
    conn.close()
    found = _codes(path)["decision-calls-unmetered"]
    assert found.severity == trace.ERROR
    # It is the ROLE that tells the lanes apart: the decision calls are the
    # same model on the same lane as the mainline.
    assert "tool_decide_event" in found.message


def test_a_shared_prefix_the_provider_did_not_cache_is_an_error(tmp_path):
    conn, path = _db(tmp_path)
    body = [{"role": "user", "content": "x" * 4000}]
    env1 = {"system": "P", "messages": body + [
        {"role": "system", "content": "card"}]}
    env2 = {"system": "P", "messages": body + [
        {"role": "system", "content": "card"},
        {"role": "assistant", "content": "y"},
        {"role": "system", "content": "card2"}]}
    conn.executemany(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [_call(env1), _call(env2, prompt=1000, cached=100)],
    )
    conn.commit()
    conn.close()
    assert _codes(path)["prefix-shared-but-not-cached"].severity == trace.ERROR


def test_a_miss_after_the_provider_ttl_is_expiry_not_an_error(tmp_path):
    conn, path = _db(tmp_path)
    body = [{"role": "user", "content": "x" * 4000}]
    env1 = {"system": "P", "messages": body + [
        {"role": "system", "content": "card"}]}
    env2 = {"system": "P", "messages": body + [
        {"role": "system", "content": "card"},
        {"role": "assistant", "content": "y"},
        {"role": "system", "content": "card2"}]}
    conn.executemany(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [_call(env1, t=10.0), _call(env2, t=10.0 + trace.CACHE_TTL_H, prompt=1000, cached=100)],
    )
    conn.commit()
    conn.close()
    codes = _codes(path)
    assert "prefix-shared-but-not-cached" not in codes
    assert codes["cache-expired-after-idle"].severity == trace.INFO


def test_a_changed_system_prefix_is_an_error(tmp_path):
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [_call({"system": "PERSONA A", "messages": []}),
         _call({"system": "PERSONA B", "messages": []})],
    )
    conn.commit()
    conn.close()
    assert _codes(path)["stable-prefix-changed"].severity == trace.ERROR


def _calls(conn, *calls) -> None:
    conn.executemany(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        list(calls),
    )
    conn.commit()
    conn.close()


# append-only: the one invariant the whole context design rests on


def test_a_request_that_drops_a_row_the_model_already_read_is_an_error(
    tmp_path,
):
    """Divergence before the trailing transient slot is history
    rewritten, not an append."""
    conn, path = _db(tmp_path)
    head = [{"role": "system", "content": "plan"},
            {"role": "user", "content": "hi"}]
    long = [{"role": "assistant", "content": "", "tool_calls": [{"id": "t"}]},
            {"role": "tool", "content": "recorded"}]
    _calls(
        conn,
        _call({"system": "P", "messages": [
            *head, *long, {"role": "system", "content": "card"}]}),
        _call({"system": "P", "messages": [
            *head, {"role": "system", "content": "card"}]}),
    )
    found = _codes(path)["context-stream-rewritten"]
    assert found.severity == trace.ERROR
    assert "diverges at message 2" in found.detail[0]


def test_a_rewrite_right_after_a_logged_prune_is_sanctioned(tmp_path):
    """The cold prune rebuilds the stream on purpose (stale cards and old
    decision pairs shed once); the first call after it is cited as a design
    break and leaves the error list."""
    conn, path = _db(tmp_path)
    head = [{"role": "system", "content": "plan"},
            {"role": "user", "content": "hi"}]
    long = [{"role": "assistant", "content": "", "tool_calls": [{"id": "t"}]},
            {"role": "tool", "content": "recorded"}]
    conn.execute(
        "insert into state_events (day,t_h,event,detail) values (?,?,?,?)",
        (0, 23.0, "context_pruned",
         '{"cards": 3, "decisions": 1, "idle_h": 7.5}'),
    )
    _calls(
        conn,
        _call({"system": "P", "messages": [
            *head, *long, {"role": "system", "content": "card"}]}, t=20.0),
        _call({"system": "P", "messages": [
            *head, {"role": "system", "content": "card"}]}, t=24.0),
    )
    found = _codes(path)
    assert "context-stream-rewritten" not in found
    sanctioned = found["context-rebuilt-by-design"]
    assert sanctioned.severity == trace.INFO
    assert "cold prune, idle 7.5 h" in sanctioned.detail[0]


def test_a_rewrite_outside_any_prune_window_stays_an_error(tmp_path):
    """A prune nowhere near the pair does not explain it."""
    conn, path = _db(tmp_path)
    head = [{"role": "system", "content": "plan"},
            {"role": "user", "content": "hi"}]
    long = [{"role": "assistant", "content": "", "tool_calls": [{"id": "t"}]},
            {"role": "tool", "content": "recorded"}]
    conn.execute(
        "insert into state_events (day,t_h,event,detail) values (?,?,?,?)",
        (0, 10.0, "context_pruned", '{"cards": 1, "decisions": 0, "idle_h": 3.0}'),
    )
    _calls(
        conn,
        _call({"system": "P", "messages": [
            *head, *long, {"role": "system", "content": "card"}]}, t=20.0),
        _call({"system": "P", "messages": [
            *head, {"role": "system", "content": "card"}]}, t=24.0),
    )
    found = _codes(path)
    assert found["context-stream-rewritten"].severity == trace.ERROR
    assert "context-rebuilt-by-design" not in found


def test_a_cache_short_of_the_block_floor_is_flagged(tmp_path):
    """A warm pair matches 128 * floor(prev prompt / 128) exactly; a full
    block below it means an older backend re-billed already-sent tokens."""
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "user", "hi", 1.0, 0), (2, "assistant", "hey", 1.0, 0)],
    )
    env1 = {"system": "PERSONA", "messages": [
        {"role": "user", "content": "hi"}, {"role": "system", "content": "c"}]}
    env2 = {"system": "PERSONA", "messages": [
        {"role": "user", "content": "hi"},
        {"role": "system", "content": "c"},
        {"role": "assistant", "content": "hey"},
        {"role": "system", "content": "c2"}]}
    conn.executemany(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [_call(env1), _call(env2, prompt=1200, cached=720)],
    )
    conn.commit()
    conn.close()
    found = _codes(path)
    short = found["cache-rebilled-below-floor"]
    assert short.severity == trace.WARN
    assert "176 token(s) re-billed" in short.detail[0]
    assert "block floor 896" in short.detail[0]


def test_a_decide_round_may_drop_its_steer(tmp_path):
    """A round that records no decision re-queues its steer; everything the
    model already read is still there, in order."""
    conn, path = _db(tmp_path)
    head = [{"role": "system", "content": "plan"},
            {"role": "user", "content": "hi"}]
    _calls(
        conn,
        _call({"system": "P", "messages": [
            *head, {"role": "system", "content": "steer one"}]},
            role="tool_decide_event"),
        _call({"system": "P", "messages": [
            *head,
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t"}]},
            {"role": "tool", "content": "recorded"},
            {"role": "system", "content": "steer two"}]}),
    )
    assert "context-stream-rewritten" not in _codes(path)


def test_a_fork_is_not_measured_against_the_mainline(tmp_path):
    """A fork is neither predecessor nor successor to the mainline."""
    conn, path = _db(tmp_path)
    body = [{"role": "system", "content": "plan"}]
    _calls(
        conn,
        _call({"system": "P", "messages": body}),
        _call({"messages": [{"role": "user", "content": "plan her day"}],
               "kwargs": {"system": "P"}}, role="aux_day_planner"),
        _call({"system": "P", "messages": [
            *body, {"role": "system", "content": "card"}]}),
    )
    found = _codes(path)
    assert "stable-prefix-changed" not in found
    assert "context-stream-rewritten" not in found


def test_a_changed_tool_menu_is_a_prefix_break(tmp_path):
    """The provider banks the schemas between the system block and the
    conversation, so a different menu on the same system and stream breaks
    the prefix (the 2026-09-20 failure); the offline check sees it."""
    conn, path = _db(tmp_path)
    body = [{"role": "system", "content": "plan"},
            {"role": "user", "content": "hi"}]
    _calls(
        conn,
        _call({"system": "P", "messages": [
            *body, {"role": "system", "content": "card"}],
            "tools": [{"name": "tool_decide_reply"}]}),
        _call({"system": "P", "messages": [
            *body, {"role": "system", "content": "card"}],
            "tools": [{"name": "tool_decide_event"}]}),
    )
    found = _codes(path)["stable-prefix-changed"]
    assert "(tool menu)" in found.detail[0]


def test_the_aux_envelope_shape_is_normalized(tmp_path):
    """``MeteredClient`` persists ``{messages, kwargs}``, so ``system``
    sits one level down."""
    env = cache_audit.envelope_of({
        "repro_json": json.dumps(
            {"messages": [{"role": "user", "content": "x"}],
             "kwargs": {"system": "PERSONA", "temperature": 0.8}}
        )
    })
    assert env["system"] == "PERSONA"
    assert env["messages"] == [{"role": "user", "content": "x"}]


def test_a_run_with_no_pricable_model_is_only_a_warning(tmp_path):
    """A null raw_cost is normal (the gateway need not report one). Only a
    model with no rates at all makes the spend unreconstructable."""
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _call({}, cost=None, model=""),
    )
    conn.commit()
    conn.close()
    assert _codes(path)["no-cost-recorded"].severity == trace.WARN


def test_a_priced_run_with_no_reported_cost_is_quiet(tmp_path):
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _call({}, cost=None),
    )
    conn.commit()
    conn.close()
    assert "no-cost-recorded" not in _codes(path)   # spend derives from rates


def test_a_model_missing_from_the_rate_table_is_flagged(tmp_path):
    """A new model id is priced by the fallback tier, which over-states a
    cheap model instead of saying it does not know."""
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        _call({}, cost=None, model="deepseek/deepseek-v4.1-flash"),
    )
    conn.commit()
    conn.close()
    codes = _codes(path)
    assert codes["cost-rates-unknown"].severity == trace.WARN
    assert "deepseek/deepseek-v4.1-flash" in codes["cost-rates-unknown"].message


# memory


def test_a_forced_verdict_reason_stored_as_memory_is_flagged(tmp_path):
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into memory_episodes (id,summary,category,occurred_at_t_h,"
        "importance,verbatim_anchors_json,tags_json) values (?,?,?,?,?,?,?)",
        ("neg-ag1-FORCED-23.0", "missed it entirely — window closed",
         "companion_episode", 23.0, 0.8, "[]",
         json.dumps(["negotiation_forced"])),
    )
    conn.commit()
    conn.close()
    assert _codes(path)["machine-reason-stored-as-memory"].severity == trace.WARN


def test_a_keyword_shaped_user_fact_is_flagged(tmp_path):
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into memory_episodes (id,summary,category,occurred_at_t_h,"
        "importance,verbatim_anchors_json,tags_json) values (?,?,?,?,?,?,?)",
        ("ep-0", "user no longer has bloat", "user_fact", 18.2, 0.6,
         "[]", "[]"),
    )
    conn.commit()
    conn.close()
    assert _codes(path)["thin-user-fact"].severity == trace.WARN


# plumbing


def test_missing_tables_do_not_crash_any_view(tmp_path):
    """Old and half-written runs are exactly what this tool is for."""
    path = tmp_path / "bare.db"
    sqlite3.connect(path).close()
    for view in trace.VIEWS:
        assert trace.main([view, "--db", str(path)]) in (0, 1)


def test_a_missing_database_is_reported_not_created(tmp_path):
    missing = tmp_path / "nope.db"
    assert trace.main(["checks", "--db", str(missing)]) == 2
    assert not missing.exists()


def test_the_database_is_opened_read_only(tmp_path):
    conn, path = _db(tmp_path)
    conn.commit()
    conn.close()
    ro = trace.open_db(path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("insert into kv_store (key,value) values ('a','b')")
    finally:
        ro.close()


def test_virtual_hours_render_against_the_run_anchor(tmp_path):
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into kv_store (key,value) values (?,?)",
        [("anchor.epoch0_s", "1788910828.9251575"),
         ("anchor.t_h0", "17.674701432651943"),
         ("anchor.tz", "America/Chihuahua")],
    )
    conn.commit()
    conn.close()
    ctx = _ctx(path)
    try:
        assert ctx.anchor is not None
        # One virtual hour on is one real hour on.
        first = ctx.anchor.real(17.674701432651943)
        later = ctx.anchor.real(18.674701432651943)
        assert (later - first).total_seconds() == pytest.approx(3600.0)
        assert "t=  20.583" in ctx.when(20.583)
    finally:
        ctx.conn.close()


def test_an_unanchored_run_prints_the_virtual_coordinate_alone(tmp_path):
    conn, path = _db(tmp_path)
    conn.commit()
    conn.close()
    ctx = _ctx(path)
    try:
        assert ctx.anchor is None
        assert ctx.when(20.583).strip() == "t=  20.583"
    finally:
        ctx.conn.close()


def test_the_timeline_orders_a_replayed_decision_at_its_own_boundary(tmp_path):
    """A decision executed later is stamped at the ORIGINAL instant; the
    timeline must sort it there and name the instant it actually ran."""
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into decision_records (day,t_h,popup_kind,event_id,"
        "state_label,source,verdict_json,delivered_t_h) "
        "values (?,?,?,?,?,?,?,?)",
        (0, 17.0, "tool_decide_event", "ag1", "start", "model",
         json.dumps({"initiate": True}), 17.7),
    )
    conn.execute(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        (1, "user", "hi", 17.7, 0),
    )
    conn.commit()
    conn.close()
    ctx = _ctx(path)
    try:
        lines = trace.timeline(ctx)
    finally:
        ctx.conn.close()
    body = [ln for ln in lines if "DECIDE" in ln or "USER" in ln]
    assert "DECIDE" in body[0] and "ran at t=17.700" in body[0]
    assert "USER" in body[1]


def test_a_native_popup_metered_by_its_mainline_call_is_not_reported(tmp_path):
    """A native pop-up is metered by the mainline call's own ledger row; a row at
    the same instant must not be reported as missing."""
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into decision_records (day,t_h,popup_kind,event_id,"
        "state_label,source,transport,verdict_json) values (?,?,?,?,?,?,?,?)",
        (0, 1.0, "tool_decide_reply", "ag1", "decide", "model", "native", "{}"),
    )
    conn.execute(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _call({}),
    )
    conn.commit()
    conn.close()
    assert "decision-calls-unmetered" not in _codes(path)


def test_a_native_popup_with_no_call_at_its_instant_is_still_reported(tmp_path):
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into decision_records (day,t_h,popup_kind,event_id,"
        "state_label,source,transport,verdict_json) values (?,?,?,?,?,?,?,?)",
        (0, 9.5, "tool_decide_reply", "ag1", "decide", "model", "native", "{}"),
    )
    conn.execute(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _call({}),
    )
    conn.commit()
    conn.close()
    found = _codes(path)["decision-calls-unmetered"]
    assert found.severity == trace.ERROR
    assert "1 of 1 model decision call" in found.message
    assert "1" in found.detail[1] or "ids: [1]" in found.detail[1]


def test_a_textual_popup_needs_its_own_ledger_row(tmp_path):
    """A marker-transport verdict is a model call of its own, so it must be
    its own ledger row even when a mainline call shares its instant."""
    conn, path = _db(tmp_path)
    conn.execute(
        "insert into decision_records (day,t_h,popup_kind,event_id,"
        "state_label,source,transport,verdict_json) values (?,?,?,?,?,?,?,?)",
        (0, 1.0, "tool_decide_reply", "ag1", "decide", "model", "text", "{}"),
    )
    conn.execute(
        "insert into llm_calls (day,t_h,role,model,prompt_hash,response,meta,"
        "repro_json,prompt_tokens,completion_tokens,total_tokens,"
        "cached_tokens,cache_miss_tokens,lane,raw_cost) "
        "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _call({}),
    )
    conn.commit()
    conn.close()
    found = _codes(path)["decision-calls-unmetered"]
    assert found.severity == trace.ERROR and "tool_decide_reply" in found.message


def test_call_windows_from_the_events_cover_markerless_runs(tmp_path):
    """Old runs have no meta marker, but they logged the call's start and end:
    a user row inside that window is a spoken line."""
    conn, path = _db(tmp_path)
    conn.executemany(
        "insert into messages (id,role,content,t_h,day) values (?,?,?,?,?)",
        [(1, "user", "hi", 1.0, 0), (2, "assistant", "hey", 1.0, 0),
         (3, "user", "you there?", 2.0, 0),
         (4, "user", "garbled", 2.05, 0),
         (5, "assistant", "yes", 2.1, 0)],
    )
    conn.executemany(
        "insert into state_events (id,day,t_h,event,detail) values (?,?,?,?,?)",
        [(1, 0, 2.0, "call_started", "call=abc"),
         (2, 0, 2.1, "call_ended", "call=abc minutes=6")],
    )
    conn.commit()
    conn.close()
    assert "unanswered-user-turn" not in _codes(path)
