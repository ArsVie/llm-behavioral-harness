"""A rewind carries the run's state, not just its messages.

Owner (2026-10-18): a calls ledger or wire tab listing requests from a thread
nobody can reach is noise, and the presence mode must come back with the
conversation. Scope is exact and testable:

- ``llm_calls`` rows of the removed span go (``t_h`` past the frontier AND
  ``called_at`` at or before the plan) and land in ``removed-rows.jsonl``;
  a call recorded after the plan belongs to the live state and stays.
- the wire dumps of that span are MOVED into the archive and both indexes are
  rewritten; the boundary is the newest KEPT call, so a turn's decide leg
  written seconds before its reply stays with the exchange that stays.
- the presence kv row is restored to the mode the frontier had (the newest
  flip row at or before it, else apart) — kv only, never a flip row.
"""

from __future__ import annotations

import json
import sqlite3
import time

from harness.prompts import PRESENCE_START_ROW
from harness.store import SQLiteStore
from harness.undo import apply_undo, plan_undo, render_plan

FRONTIER = 3


def _seed(tmp_path, *, presence_row_after_frontier=True):
    db = tmp_path / "run" / "companion.db"
    db.parent.mkdir()
    store = SQLiteStore(db)
    now = time.time()
    presence_row = (PRESENCE_START_ROW.format(time="19:09")
                    if presence_row_after_frontier
                    else PRESENCE_START_ROW.format(time="09:00"))
    # The frontier is messages.id 3 in both shapes; the flip row sits after it
    # (a /here inside the removed span) or before it (a /here the rewind keeps).
    if presence_row_after_frontier:
        rows = [("user", "first", 1.0, now - 3600),
                ("assistant", "a1", 1.1, None),
                ("user", "frontier", 2.0, now - 1800),
                ("assistant", "a2", 2.1, None),
                ("system", presence_row, 2.5, now - 1500),
                ("user", "after", 3.0, now - 600)]
    else:
        rows = [("system", presence_row, 0.5, now - 3600),
                ("user", "first", 1.0, now - 3500),
                ("user", "frontier", 2.0, now - 1800),
                ("assistant", "a2", 2.1, None),
                ("user", "after", 3.0, now - 600)]
    conn = sqlite3.connect(db)
    with conn:
        conn.executemany(
            "insert into messages (id, role, content, t_h, day, sent_at) "
            "values (?,?,?,?,0,?)",
            [(i + 1, role, content, t_h, sent)
             for i, (role, content, t_h, sent) in enumerate(rows)])
        # A kept call, the frontier's own call, the removed span's call, and a
        # call recorded AFTER the plan (the live state).
        conn.executemany(
            "insert into llm_calls (id, day, t_h, role, called_at) "
            "values (?, 0, ?, ?, ?)",
            [(1, 1.0, "chat", now - 3500),
             (2, 2.0, "chat", now - 1750),
             (3, 3.0, "chat", now - 500),
             (4, 3.0, "chat", now + 500)])
    conn.close()
    store.set_kv("life.presence", "together")

    wire = db.parent / "wire"
    wire.mkdir()
    rows = [
        {"file": "00001_keep.json", "ts": now - 3500, "model": "m",
         "messages": 3, "tools": ["tool_decide"]},
        {"file": "00002_frontier_leg.json", "ts": now - 1800, "model": "m",
         "messages": 4, "tools": ["tool_decide"]},
        {"file": "00003_gone.json", "ts": now - 500, "model": "m",
         "messages": 6, "tools": ["tool_decide"]},
        {"file": "00004_unplanned.json", "ts": now + 500, "model": "m",
         "messages": 7, "tools": ["tool_decide"]},
    ]
    for row in rows:
        (wire / row["file"]).write_text("{}")
    (wire / "index.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows))
    return db, wire, rows


def test_removed_span_calls_are_dropped_and_dumped(tmp_path):
    db, _, _ = _seed(tmp_path)
    plan = plan_undo(db, to_message=FRONTIER)
    assert [row["id"] for row in plan.deletes.get("llm_calls", [])] == [3], (
        "only the removed span's call: the frontier's own call and a call "
        "recorded after the plan stay"
    )
    apply_undo(plan)
    conn = sqlite3.connect(db)
    kept = [r[0] for r in conn.execute("select id from llm_calls order by id")]
    conn.close()
    assert kept == [1, 2, 4], "the live state keeps its own calls"
    assert plan.archive_dir is not None
    dumped = [json.loads(line) for line in
              (plan.archive_dir / "removed-rows.jsonl").read_text().splitlines()]
    assert any(d["table"] == "llm_calls" and d["row"]["id"] == 3
               for d in dumped), "the removed call is recorded, not vaporised"


def test_wire_dumps_move_and_both_indexes_are_rewritten(tmp_path):
    db, wire, rows = _seed(tmp_path)
    plan = plan_undo(db, to_message=FRONTIER)
    assert [r["file"] for r in plan.wire_moves] == ["00003_gone.json"], (
        "only the removed span's dump moves"
    )
    apply_undo(plan)
    assert plan.archive_dir is not None
    assert not (wire / "00003_gone.json").exists()
    assert (plan.archive_dir / "wire" / "00003_gone.json").exists()
    live_idx = [json.loads(line) for line in
                (wire / "index.jsonl").read_text().splitlines()]
    assert [r["file"] for r in live_idx] == [r["file"] for r in rows
                                             if r["file"] != "00003_gone.json"]
    arch_idx = [json.loads(line) for line in
                (plan.archive_dir / "wire" / "index.jsonl").read_text()
                .splitlines()]
    assert [r["file"] for r in arch_idx] == ["00003_gone.json"]


def test_presence_comes_back_to_the_frontiers_mode(tmp_path):
    """The stale kv (a /here inside the removed span) reverts to apart."""
    db, _, _ = _seed(tmp_path, presence_row_after_frontier=True)
    plan = plan_undo(db, to_message=FRONTIER)
    assert plan.presence_from == "together"
    assert plan.presence_to == "apart", "the flip sits after the frontier"
    assert "presence" in render_plan(plan), "the plan says so before it acts"
    report = apply_undo(plan)
    assert report["presence"] == "apart"
    conn = sqlite3.connect(db)
    value = conn.execute("select value from kv_store where key = "
                         "'life.presence'").fetchone()[0]
    conn.close()
    assert value == "apart"


def test_a_flip_before_the_frontier_leaves_presence_alone(tmp_path):
    """A /here the rewind keeps is the mode that comes back."""
    db, _, _ = _seed(tmp_path, presence_row_after_frontier=False)
    plan = plan_undo(db, to_message=FRONTIER)
    assert plan.presence_to == "together"
    report = apply_undo(plan)
    assert report["presence"] is None, "already the frontier's mode: no write"
