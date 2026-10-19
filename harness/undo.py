"""Rewind a run: undo the last N turns, back to an earlier message.

The mirror of :mod:`harness.reset` (which starts over). This one goes back:
everything up to and including the frontier message stays; what happened
after it is removed, so repeated experiments can replay from the same point.

    python -m harness.undo --db results/live-companion-2/companion.db --to-user 9
    python -m harness.undo --db <db> --to-message 35 --apply
    python -m harness.undo --db <db> --undo 2 --apply

Selectors (exactly one):
    --to-user K      the K-th message from him (1-based) is the frontier
    --to-message ID  an exact ``messages.id`` is the frontier
    --undo N         drop the last N turns: the last N user messages and
                     everything after the message just before the earliest
                     of them

Dry-run by default; ``--apply`` executes. Safety: a live writer is refused
unless ``--force`` (stop the service first), the full database is copied to
``<db_dir>/archive/undo-<stamp>/companion.db`` (sqlite backup API, WAL
included) and every removed row is dumped to ``removed-rows.jsonl`` beside
it BEFORE anything is deleted.

What "after" means, per table:
- ``messages``: id > frontier id (every role).
- ``conversation_turns``: the frontier's conversation drops turns past the
  frontier's turn_index; turns pointing at any removed message also go.
- ``state_events`` / ``steering_queue`` / ``decision_records``: (day, t_h)
  at or after the frontier's instant (a turn and its bookkeeping share one).
- ``proactive_intents`` / ``conversations``: created or opened at or after
  the frontier's wall time.
- ``memory_sessions`` / ``memory_session_summaries`` / ``memory_episodes``:
  started or created at or after the frontier instant; episode sources of
  removed turns.
- ``llm_calls``: the removed span's calls (``t_h`` past the frontier AND
  ``called_at`` at or before the plan). A ledger that lists requests from a
  thread nobody can reach is noise, not audit; the rows are dumped to
  ``removed-rows.jsonl`` like every other removal.
- the wire dumps of that span are MOVED into the archive (``wire/`` beside the
  db copy, index rewritten on both sides). The boundary is the newest KEPT
  call, not the frontier's ``sent_at``: a turn's decide leg is written seconds
  before its reply lands and belongs to the exchange that stays.
- the presence mode is restored to the one the frontier had (kv only — a flip
  row would read as a flip happening now).
Kept on purpose (listed in the plan): ``judgements``, ``schedule_events``
(armed wakes), ``agenda_items``, ``tool_records``.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from harness.prompts import PRESENCE_END_OPENER, PRESENCE_START_OPENER
from harness.reset import active_writer
from harness.store import SQLiteStore

__all__ = [
    "UndoPlan",
    "UndoRefused",
    "apply_undo",
    "plan_undo",
    "render_plan",
    "render_result",
    "main",
]

#: (table, day column, t_h column) for the turn-instant rule.
_INSTANT_RULES = (
    ("state_events", "day", "t_h"),
    ("steering_queue", "day", "t_h"),
    ("decision_records", "day", "t_h"),
)

#: Tables whose primary key is not ``id``.
_PK = {
    "memory_sessions": "session_id",
    "memory_session_summaries": "session_id",
}

#: Tables this tool never touches, noted in the plan.
_KEPT = ("judgements", "schedule_events", "agenda_items", "tool_records")

#: Presence kv key + modes (``Session.PRESENCE_KEY``); the flip rows carry
#: these openers (``harness.prompts``).
_PRESENCE_KEY = "life.presence"
_PRESENCE_APART = "apart"
_PRESENCE_TOGETHER = "together"


def _frontier_presence(conn: sqlite3.Connection, keep_id: int) -> str:
    """The presence mode the frontier had: its newest flip row, else apart.

    Every /here or /leave writes a flip row into the stream, so the newest row
    at or before the frontier IS the mode the customer of the rewind expects
    to come back to.
    """
    mode = _PRESENCE_APART
    try:
        rows = conn.execute(
            "select content from messages where id <= ? and role = 'system' "
            "order by id", (keep_id,)).fetchall()
    except sqlite3.DatabaseError:
        return mode
    for row in rows:
        text = (row[0] or "")
        if text.startswith(PRESENCE_START_OPENER):
            mode = _PRESENCE_TOGETHER
        elif text.startswith(PRESENCE_END_OPENER):
            mode = _PRESENCE_APART
    return mode


class UndoRefused(RuntimeError):
    """The undo cannot be planned or applied as asked."""


@dataclass
class UndoPlan:
    db: Path
    keep_id: int
    frontier: dict[str, Any]
    deletes: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    writer: str | None = None
    archive_dir: Path | None = None
    wire_dir: Path | None = None
    wire_moves: list[dict[str, Any]] = field(default_factory=list)
    calls_cut_ts: float | None = None
    presence_from: str | None = None
    presence_to: str | None = None

    @property
    def total_rows(self) -> int:
        return sum(len(rows) for rows in self.deletes.values())


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute(
        "select name from sqlite_master where type = 'table'")}


def plan_undo(
    db_path: str | Path,
    *,
    to_message: int | None = None,
    to_user: int | None = None,
    undo: int | None = None,
    when: str | None = None,
    archive_dir: str | Path | None = None,
) -> UndoPlan:
    """Resolve the frontier and collect every row that would be removed."""
    db = Path(db_path)
    if not db.is_file():
        raise UndoRefused(f"no database at {db}")
    given = [name for name, value in
             (("--to-message", to_message), ("--to-user", to_user),
              ("--undo", undo)) if value is not None]
    if len(given) != 1:
        detail = f" (got {', '.join(given)})" if given else ""
        raise UndoRefused("pass exactly one of --to-message / --to-user / "
                          f"--undo{detail}")
    when = when or datetime.now().strftime("%Y%m%d-%H%M%S")

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        users = [row[0] for row in conn.execute(
            "select id from messages where role = 'user' order by id")]
        if to_user is not None:
            if not 1 <= to_user <= len(users):
                raise UndoRefused(f"--to-user {to_user}: the run has "
                                  f"{len(users)} user message(s)")
            keep_id = int(users[to_user - 1])
        elif undo is not None:
            if not 1 <= undo <= len(users):
                raise UndoRefused(f"--undo {undo}: the run has "
                                  f"{len(users)} user message(s)")
            before = conn.execute("select max(id) from messages where id < ?",
                                  (users[-undo],)).fetchone()[0]
            if before is None:
                raise UndoRefused(f"--undo {undo}: there is nothing before "
                                  f"user message #{len(users) - undo + 1}")
            keep_id = int(before)
        else:
            keep_id = int(to_message)  # type: ignore[arg-type]

        row = conn.execute("select * from messages where id = ?",
                           (keep_id,)).fetchone()
        if row is None:
            raise UndoRefused(f"no message with id {keep_id}")
        frontier = dict(row)
        f_day, f_t = frontier["day"], frontier["t_h"]
        f_wall = frontier.get("sent_at")

        plan = UndoPlan(
            db=db, keep_id=keep_id, frontier=frontier,
            archive_dir=(Path(archive_dir) if archive_dir
                         else db.parent / "archive" / f"undo-{when}"),
            writer=active_writer(db))
        tables = _tables(conn)

        def cap(table: str, sql: str, params: tuple) -> list[dict[str, Any]]:
            rows = [dict(r) for r in conn.execute(sql, params)]
            if rows:
                plan.deletes[table] = rows
            return rows

        if "messages" in tables:
            cap("messages", "select * from messages where id > ? order by id",
                (keep_id,))

        turns: list[dict[str, Any]] = []
        if "conversation_turns" in tables:
            here = conn.execute(
                "select conversation_id, turn_index from conversation_turns "
                "where message_id = ?", (keep_id,)).fetchone()
            if here is not None:
                turns = cap(
                    "conversation_turns",
                    "select * from conversation_turns where "
                    "(conversation_id = ? and turn_index > ?) or message_id > ? "
                    "order by id",
                    (here["conversation_id"], here["turn_index"], keep_id))
            else:
                turns = cap("conversation_turns",
                            "select * from conversation_turns where "
                            "message_id > ? order by id", (keep_id,))

        for table, day_col, t_col in _INSTANT_RULES:
            if table in tables:
                cap(table,
                    f"select * from {table} where {day_col} > ? or "
                    f"({day_col} = ? and {t_col} >= ?) order by id",
                    (f_day, f_day, f_t))

        if "proactive_intents" in tables:
            if f_wall is not None:
                cap("proactive_intents",
                    "select * from proactive_intents where created_at is not "
                    "null and created_at >= ?", (f_wall,))
            else:
                plan.notes.append("proactive_intents: frontier has no "
                                  "sent_at, left alone")
        if "conversations" in tables:
            if f_wall is not None:
                cap("conversations",
                    "select * from conversations where opened_at is not null "
                    "and opened_at >= ?", (f_wall,))
            else:
                plan.notes.append("conversations: frontier has no sent_at, "
                                  "left alone")
        if "memory_sessions" in tables:
            cap("memory_sessions",
                "select * from memory_sessions where started_at_t_h >= ?",
                (f_t,))
        if "memory_session_summaries" in tables:
            cap("memory_session_summaries",
                "select * from memory_session_summaries where "
                "started_at_t_h >= ?", (f_t,))
        if "memory_episodes" in tables:
            cap("memory_episodes",
                "select * from memory_episodes where created_at_t_h >= ?",
                (f_t,))
        if "memory_episode_sources" in tables and turns:
            marks = ",".join("?" * len(turns))
            cap("memory_episode_sources",
                f"select * from memory_episode_sources where turn_id in "
                f"({marks})", tuple(t["id"] for t in turns))

        # Telemetry of the removed span goes with it (owner, 2026-10-18: a
        # ledger or wire tab listing requests from a thread nobody can reach
        # is noise, not audit). The window is closed at PLAN time: a call that
        # lands between the plan and the apply belongs to the live state.
        now = datetime.now().timestamp()
        if "llm_calls" in tables:
            cap("llm_calls",
                "select * from llm_calls where t_h > ? and called_at <= ? "
                "order by id", (f_t, now))
        boundary = conn.execute(
            "select max(called_at) from llm_calls where t_h <= ?",
            (f_t,)).fetchone()[0]
        plan.calls_cut_ts = float(boundary) if boundary is not None else None
        wire_dir = db.parent / "wire"
        if wire_dir.is_dir():
            try:
                entries = [json.loads(line) for line in
                           (wire_dir / "index.jsonl").read_text(
                               encoding="utf-8").splitlines() if line.strip()]
            except (OSError, ValueError):
                entries = []
            for row in entries:
                ts = float(row.get("ts") or 0)
                after_kept = plan.calls_cut_ts is None or ts > plan.calls_cut_ts
                if after_kept and ts <= now:
                    plan.wire_moves.append(row)
            if plan.wire_moves:
                plan.wire_dir = wire_dir
        if "kv_store" in tables:
            current = conn.execute("select value from kv_store where key = ?",
                                   (_PRESENCE_KEY,)).fetchone()
            plan.presence_from = current[0] if current else None
            plan.presence_to = _frontier_presence(conn, keep_id)

        kept = [t for t in _KEPT if t in tables]
        if kept:
            plan.notes.append("kept on purpose: " + ", ".join(kept)
                              + " (audit/future state; wire dumps stay on disk)")
        if f_day != conn.execute("select max(day) from messages").fetchone()[0]:
            plan.notes.append("warning: the frontier is not on the run's "
                              "latest day; t_h-based rules (memory, "
                              "conversations) are same-day approximations")
        return plan
    finally:
        conn.close()


def _snapshot(db: Path, target: Path) -> None:
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dst = sqlite3.connect(str(target))
    try:
        with dst:
            src.backup(dst)
    finally:
        dst.close()
        src.close()


def apply_undo(plan: UndoPlan, *, force: bool = False) -> dict[str, Any]:
    """Snapshot, dump, then delete exactly the planned rows."""
    writer = active_writer(plan.db)
    if writer and not force:
        raise UndoRefused(
            "a live process has this database open:\n"
            f"  {writer}\nstop it first (kill the MainPID; the service "
            "restarts by itself), or pass --force")
    assert plan.archive_dir is not None
    if plan.archive_dir.exists():
        raise UndoRefused(f"archive target already exists: {plan.archive_dir}")
    plan.archive_dir.mkdir(parents=True, exist_ok=False)
    _snapshot(plan.db, plan.archive_dir / "companion.db")
    with open(plan.archive_dir / "removed-rows.jsonl", "w") as fh:
        for table, rows in plan.deletes.items():
            for row in rows:
                fh.write(json.dumps({"table": table, "row": row},
                                    default=str) + "\n")

    conn = sqlite3.connect(plan.db)
    deleted: dict[str, int] = {}
    try:
        with conn:
            for table, rows in plan.deletes.items():
                if table == "memory_episode_sources":
                    for row in rows:
                        conn.execute(
                            "delete from memory_episode_sources where "
                            "episode_id = ? and turn_id = ?",
                            (row["episode_id"], row["turn_id"]))
                else:
                    pk = _PK.get(table, "id")
                    keys = [row[pk] for row in rows]
                    marks = ",".join("?" * len(keys))
                    conn.execute(f"delete from {table} where {pk} in ({marks})",
                                 keys)
                deleted[table] = len(rows)
    finally:
        conn.close()

    wire_moved = 0
    if plan.wire_moves and plan.wire_dir is not None:
        dest = plan.archive_dir / "wire"
        dest.mkdir(exist_ok=True)
        moved = {str(row.get("file")) for row in plan.wire_moves}
        try:
            entries = [json.loads(line) for line in
                       (plan.wire_dir / "index.jsonl").read_text(
                           encoding="utf-8").splitlines() if line.strip()]
        except (OSError, ValueError):
            entries = []
        for row in plan.wire_moves:
            src = plan.wire_dir / str(row.get("file"))
            try:
                if src.exists():
                    shutil.move(str(src), str(dest / src.name))
                    wire_moved += 1
            except OSError:  # a dump that cannot move must not fail the rewind
                continue
        (dest / "index.jsonl").write_text(
            "".join(json.dumps(r, default=str) + "\n" for r in plan.wire_moves),
            encoding="utf-8")
        (plan.wire_dir / "index.jsonl").write_text(
            "".join(json.dumps(r, default=str) + "\n"
                    for r in entries if str(r.get("file")) not in moved),
            encoding="utf-8")

    presence_set = None
    if plan.presence_to and plan.presence_from != plan.presence_to:
        SQLiteStore(plan.db).set_kv(_PRESENCE_KEY, plan.presence_to)
        presence_set = plan.presence_to

    return {"archive_dir": str(plan.archive_dir), "deleted": deleted,
            "wire_moved": wire_moved, "presence": presence_set}


def render_plan(plan: UndoPlan) -> str:
    """The dry-run text: the frontier, the rows that would go, the archive."""
    f = plan.frontier
    snippet = (f.get("content") or "").replace("\n", " ")[:60]
    lines = [
        f"database      {plan.db}",
        f"frontier      #{plan.keep_id} {f.get('role')} (day {f.get('day')}, "
        f"t={f.get('t_h'):.2f}): {snippet}",
        f"archive to    {plan.archive_dir}   (a full copy, made before any "
        "delete)",
        "",
    ]
    if plan.total_rows:
        lines.append("rows to remove:")
        for table, rows in sorted(plan.deletes.items()):
            first = rows[0]
            sample = (str(first.get("content", "")) or
                      str(first.get("summary", "")) or
                      str(first.get("event", "")) or
                      str(first.get("response", "")) or
                      str(first.get("role", "")))[:44]
            lines.append(f"  {table:<26} {len(rows):>4}  e.g. {sample}")
    else:
        lines.append("rows to remove: none (the frontier is already the "
                     "last message)")
    if plan.wire_moves:
        lines.append(f"  {'wire dumps (moved)':<26} {len(plan.wire_moves):>4}"
                     "  e.g. into the archive, index rewritten")
    if plan.presence_to is not None and plan.presence_from != plan.presence_to:
        lines.append(f"  {'presence (kv)':<26} {1:>4}  e.g. "
                     f"{plan.presence_from} -> {plan.presence_to} "
                     "(the mode the frontier had)")
    for note in plan.notes:
        lines.append(f"note: {note}")
    if plan.writer:
        lines.append("a live process holds this database; --apply would "
                     "refuse until it stops:")
        lines.append(f"  {plan.writer}")
    else:
        lines.append("no live process holds this database")
    return "\n".join(lines)


def render_result(report: dict[str, Any]) -> str:
    lines = ["undone. removed rows:"]
    for table, n in sorted(report["deleted"].items()):
        lines.append(f"  {table:<26} {n:>4}")
    if report.get("wire_moved"):
        lines.append(f"  {'wire dumps moved':<26} {report['wire_moved']:>4}")
    if report.get("presence"):
        lines.append(f"  presence restored to         {report['presence']}")
    lines.append(f"archive (copy + removed-rows.jsonl): {report['archive_dir']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m harness.undo",
        description="Rewind a run to an earlier message (undo the turns "
                    "after it). Dry run unless --apply.")
    parser.add_argument("--db", required=True,
                        help="the run database to rewind")
    parser.add_argument("--to-message", type=int, default=None,
                        help="keep messages.id <= this")
    parser.add_argument("--to-user", type=int, default=None,
                        help="the K-th message from him (1-based) is the "
                             "frontier")
    parser.add_argument("--undo", type=int, default=None,
                        help="drop the last N turns")
    parser.add_argument("--apply", action="store_true",
                        help="execute (default: plan only)")
    parser.add_argument("--force", action="store_true",
                        help="apply even while a live process holds the db")
    parser.add_argument("--archive-dir", default=None,
                        help="override the archive target")
    args = parser.parse_args(argv)
    try:
        plan = plan_undo(args.db, to_message=args.to_message,
                         to_user=args.to_user, undo=args.undo,
                         archive_dir=args.archive_dir)
    except UndoRefused as exc:
        print(f"refused: {exc}")
        return 2
    print(render_plan(plan))
    if not args.apply:
        print("\ndry run: nothing was changed; pass --apply to execute")
        return 0
    try:
        report = apply_undo(plan, force=args.force)
    except UndoRefused as exc:
        print(f"\nrefused: {exc}")
        return 2
    print("\n" + render_result(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
