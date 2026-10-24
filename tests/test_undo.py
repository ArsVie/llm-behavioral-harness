"""Tests for harness.undo: rewind a run to an earlier message."""

from __future__ import annotations

import sqlite3

import pytest

import harness.undo as undo_mod
from harness.store import SQLiteStore
from harness.undo import UndoRefused, apply_undo, plan_undo


def _seed(tmp_path):
    """Six messages (u/a alternating), one closed conv-1 + one conv-2 opened
    at the very end, bookkeeping rows straddling the frontier."""
    db = tmp_path / "run" / "companion.db"
    db.parent.mkdir()
    SQLiteStore(db)
    conn = sqlite3.connect(db)
    with conn:
        conn.executemany(
            "insert into messages (id, role, content, t_h, day, sent_at, "
            "conversation_id) values (?,?,?,?,?,?,?)",
            [
                (1, "user", "first", 1.0, 0, 1000.0, "conv-1"),
                (2, "assistant", "a1", 1.1, 0, None, "conv-1"),
                (3, "user", "second", 2.0, 0, 2000.0, "conv-1"),
                (4, "assistant", "a2", 2.1, 0, None, "conv-1"),
                (5, "user", "third", 3.0, 0, 3000.0, "conv-1"),
                (6, "assistant", "a3", 3.2, 0, None, "conv-1"),
            ])
        conn.execute("insert into conversations (id, opened_t_h, opened_by, "
                     "opened_at) values ('conv-1', 0.9, 'user', 900.0)")
        conn.execute("insert into conversations (id, opened_t_h, opened_by, "
                     "opened_at) values ('conv-2', 3.0, 'user', 3000.0)")
        for idx, (msg_id, speaker) in enumerate(
                [(1, "user"), (2, "companion"), (3, "user"), (4, "companion"),
                 (5, "user"), (6, "companion")]):
            conn.execute(
                "insert into conversation_turns (id, conversation_id, "
                "speaker, text, t_h, turn_index, message_id) "
                "values (?, 'conv-1', ?, ?, ?, ?, ?)",
                (idx + 1, speaker, f"t{idx}", 1.0 + idx * 0.4, idx, msg_id))
        conn.execute("insert into conversation_turns (id, conversation_id, "
                     "speaker, text, t_h, turn_index, message_id) "
                     "values (7, 'conv-2', 'companion', 'late', 3.0, 0, null)")
        conn.executemany(
            "insert into state_events (day, t_h, event, detail) values "
            "(0, ?, ?, '')",
            [(0.5, "x"), (1.0, "at-first"), (2.0, "at-second"),
             (2.5, "mid"), (3.0, "at-third"), (3.2, "tail")])
        conn.executemany(
            "insert into steering_queue (day, t_h, kind) values (0, ?, 'popup')",
            [(1.5,), (3.0,)])
        conn.executemany(
            "insert into decision_records (day, t_h, popup_kind, source, "
            "transport) values (0, ?, 'tool_decide_reply', 'model', 'native')",
            [(1.0,), (2.5,)])
        conn.executemany(
            "insert into proactive_intents (id, reason, source_type, "
            "source_id, hook, created_t_h, valid_until_t_h, salience, "
            "evidence, created_at) values (?, 'r', 's', 's', 'h', ?, 9.0, "
            "0.5, 'e', ?)",
            [("p1", 1.5, 1500.0), ("p2", 2.5, 2500.0)])
        conn.executemany(
            "insert into memory_sessions (session_id, started_at_t_h) values "
            "(?, ?)", [("day-0", 0.5), ("day-1", 2.5), ("day-2", 3.2)])
        conn.execute("insert into memory_session_summaries (session_id, "
                     "started_at_t_h, ended_at_t_h, summary) values "
                     "('day-1', 2.5, 3.0, 'sum')")
        conn.executemany(
            "insert into memory_episodes (id, summary, category, "
            "occurred_at_t_h, created_at_t_h, importance, source_session_id) "
            "values (?, 's', 'c', ?, ?, 0.5, 'day-0')",
            [("e1", 1.0, 1.0), ("e2", 3.2, 3.2)])
        conn.executemany(
            "insert into memory_episode_sources (episode_id, turn_id) values "
            "(?, ?)", [("e1", 1), ("e2", 6)])
    conn.close()
    return db


def _count(db, table):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(f"select count(*) from {table}").fetchone()[0]
    finally:
        conn.close()


def test_undo_n_drops_whole_turns(tmp_path):
    db = _seed(tmp_path)
    plan = plan_undo(db, undo=2)
    assert plan.keep_id == 2                     # the row before the 2nd-from-last user msg
    assert [r["id"] for r in plan.deletes["messages"]] == [3, 4, 5, 6]


def test_undo_n_beyond_the_run_is_refused(tmp_path):
    db = _seed(tmp_path)
    with pytest.raises(UndoRefused, match="user message"):
        plan_undo(db, undo=4)


def test_selectors_are_exclusive_and_validated(tmp_path):
    db = _seed(tmp_path)
    with pytest.raises(UndoRefused, match="exactly one"):
        plan_undo(db, to_user=1, undo=1)
    with pytest.raises(UndoRefused, match="exactly one"):
        plan_undo(db)
    with pytest.raises(UndoRefused, match="user message"):
        plan_undo(db, to_user=99)
    with pytest.raises(UndoRefused, match="no message"):
        plan_undo(db, to_message=99)


def test_a_live_writer_is_refused_unless_forced(tmp_path, monkeypatch):
    db = _seed(tmp_path)
    monkeypatch.setattr(undo_mod, "active_writer", lambda _db: "1234 fake-bot")
    plan = plan_undo(db, to_user=2)
    assert plan.writer == "1234 fake-bot"
    with pytest.raises(UndoRefused, match="live process"):
        apply_undo(plan)
    assert _count(db, "messages") == 6
    report = apply_undo(plan, force=True)
    assert report["deleted"]["messages"] == 3
    assert _count(db, "messages") == 3
