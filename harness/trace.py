"""Run inspector: one read-only view over a live or archived run DB.

Views: timeline (default), checks, negotiations, decisions, steers, agenda,
cache, memory, all. ``checks`` exits 1 when any ERROR finding stands, so it
works as a post-run gate as well as an inspection tool. The DB is opened
READ-ONLY (``mode=ro``), so it is safe to point at a database a live bot is
currently writing; raw SQL on purpose, so old or half-written runs still read.

Virtual hours are an engine coordinate; every line also renders the real
local clock when the run persisted a time anchor.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from harness import images
from harness.assembler import STATE_UPDATE_LEADS
from harness.cache_audit import divergence, envelope_of, provider_prefix_share
from harness.pricing import DEFAULT_MODEL_PRICING, MODELS, price_for

VIEWS = (
    "timeline", "checks", "negotiations", "decisions", "steers",
    "agenda", "cache", "memory", "all",
)

#: Severities, worst first. Only ERROR fails the ``checks`` gate.
ERROR = "ERROR"
WARN = "WARN"
INFO = "INFO"
_RANK = {ERROR: 0, WARN: 1, INFO: 2}

#: A prompt whose predecessor is a proven byte-prefix should cache at least
#: this fraction of its tokens.
CACHE_FLOOR = 0.6

#: The provider drops a cached prefix after 105-135 idle minutes (probed
#: 2026-09-29). A miss after an idle gap this long is expiry, not a break.
CACHE_TTL_H = 1.75

#: First bytes of a rendered state card (``assembler.AFFECTIVE_HEADER``).
_CARD_HEADER = "AFFECTIVE BEARING:"

#: Cards in the stream before the superseded copies are worth reporting.
_CARD_COPIES_WARN = 3

#: state_events that are per-turn bookkeeping rather than run history.
_NOISY_EVENTS = frozenset({"popup_boundary_check", "assistant_reply"})


# ---------------------------------------------------------------- plumbing


def open_db(path: str | Path) -> sqlite3.Connection:
    """Open ``path`` read-only; raises when the file does not exist."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"no such run database: {p}")
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _tables(conn: sqlite3.Connection) -> frozenset[str]:
    return frozenset(
        r[0] for r in conn.execute(
            "select name from sqlite_master where type='table'"
        )
    )


def rows(conn: sqlite3.Connection, table: str, sql: str = "",
         params: tuple = ()) -> list[sqlite3.Row]:
    """Query ``table`` when it exists, else return nothing. Old and partial
    runs are missing tables; an inspector must read them anyway."""
    if table not in _tables(conn):
        return []
    return list(conn.execute(f"select * from {table} {sql}", params))


def _call_windows(conn) -> list[tuple[float, float]]:
    """``(start, end)`` virtual hours of the voice calls a run logged.

    The ``meta.channel`` marker only exists on runs written after 2026-10-17.
    Older runs still logged ``call_started``/``call_ended``, and a user row
    inside such a window is a spoken line, not a chat turn.
    """
    spans: list[tuple[float, float]] = []
    start: float | None = None
    for r in rows(conn, "state_events"):
        event = str(r["event"])
        if event == "call_started":
            start = float(r["t_h"])
        elif event == "call_ended" and start is not None:
            spans.append((start, float(r["t_h"])))
            start = None
    return spans


def _in_windows(t_h: float, windows: list[tuple[float, float]]) -> bool:
    """Include both edges: the opening line lands on the start stamp."""
    return any(lo - 0.01 <= t_h <= hi + 0.01 for lo, hi in windows)


def _is_call_row(r) -> bool:
    """A row the voice-call lane wrote (``meta.channel == "call"``).

    Call rows are his spoken lines and her spoken replies: they alternate inside
    the call and answer each other, so they are not chat turns. Runs older than
    the marker have no rows marked, which is why this check over-reports on
    them by exactly the call lines.
    """
    try:
        meta = _loads(r["meta"])
    except (IndexError, KeyError):
        return False
    return isinstance(meta, dict) and meta.get("channel") == "call"


def _loads(text: str | None) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


class Anchor:
    """The run's virtual-hour -> real-local-clock mapping."""

    def __init__(self, epoch0_s: float, t_h0: float, tz: str) -> None:
        self.epoch0_s = epoch0_s
        self.t_h0 = t_h0
        try:
            self.tz = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):   # unknown tz in the row
            self.tz = UTC

    def real(self, t_h: float) -> datetime:
        epoch = self.epoch0_s + (t_h - self.t_h0) * 3600.0
        return datetime.fromtimestamp(epoch, self.tz)

    def stamp(self, t_h: float) -> str:
        return self.real(t_h).strftime("%a %H:%M:%S")


def load_anchor(conn: sqlite3.Connection) -> Anchor | None:
    kv = {r["key"]: r["value"] for r in rows(conn, "kv_store")}
    try:
        return Anchor(
            float(kv["anchor.epoch0_s"]),
            float(kv["anchor.t_h0"]),
            kv.get("anchor.tz", "UTC"),
        )
    except (KeyError, TypeError, ValueError):
        return None


@dataclass
class Ctx:
    """Everything a view needs: the connection, the anchor, the filters."""

    conn: sqlite3.Connection
    anchor: Anchor | None
    day: int | None = None
    t_from: float | None = None
    t_to: float | None = None
    width: int = 96

    def when(self, t_h: float | None) -> str:
        if t_h is None:
            return " " * 22
        if self.anchor is None:
            return f"t={t_h:8.3f}         "
        return f"t={t_h:8.3f} {self.anchor.stamp(t_h)}"

    def keep(self, t_h: float | None, day: int | None = None) -> bool:
        if self.day is not None and day is not None and day != self.day:
            return False
        if t_h is None:
            return True
        if self.t_from is not None and t_h < self.t_from:
            return False
        return not (self.t_to is not None and t_h > self.t_to)

    def clip(self, text: str | None) -> str:
        flat = " ".join((text or "").split())
        if self.width <= 0 or len(flat) <= self.width:
            return flat
        return flat[: self.width - 1] + "…"


@dataclass
class Finding:
    severity: str
    code: str
    message: str
    detail: list[str] = field(default_factory=list)

    def render(self) -> str:
        head = f"  [{self.severity:5}] {self.code}: {self.message}"
        return "\n".join([head] + [f"           - {d}" for d in self.detail])


def _head(title: str) -> str:
    return f"\n{'=' * 78}\n{title}\n{'=' * 78}"


def _ran_late(r: sqlite3.Row) -> bool:
    """The row was delivered at another instant than its boundary."""
    return r["delivered_t_h"] is not None and abs(
        float(r["delivered_t_h"]) - float(r["t_h"])) > 1e-6


# ---------------------------------------------------------------- timeline


def timeline(ctx: Ctx) -> list[str]:
    """Every recorded happening in one chronological stream.

    Ordering is by virtual instant, so a decision or steer stamped at its
    ORIGINAL boundary sorts there; the delivery instant is printed alongside
    rather than substituted.
    """
    conn = ctx.conn
    out: list[tuple[float, int, str]] = []

    def add(t_h: float | None, rank: int, text: str) -> None:
        if t_h is None or not ctx.keep(t_h):
            return
        out.append((t_h, rank, text))

    for r in rows(conn, "conversations"):
        add(r["opened_t_h"], 0,
            f"CONV   opened  {r['id']} by={r['opened_by']}")
        if r["closed_t_h"] is not None:
            add(r["closed_t_h"], 9,
                f"CONV   closed  {r['id']} reason={r['close_reason']}")

    for r in rows(conn, "messages"):
        if not ctx.keep(r["t_h"], r["day"]):
            continue
        tag = {"user": "USER  ", "assistant": "LILY  ",
               "system": "SYSTEM"}.get(r["role"], r["role"][:6].upper())
        flag = " (proactive)" if r["proactive"] else ""
        add(r["t_h"], 4,
            f"{tag} #{r['id']}{flag} {ctx.clip(r['content'])}")

    for r in rows(conn, "steering_queue"):
        pay = _loads(r["payload_json"]) or {}
        what = pay.get("event") or pay.get("message") or ""
        add(r["t_h"], 2,
            f"STEER  {r['kind']} #{r['id']} state={pay.get('state', '-')} "
            f"status={r['status']} attempts={r['attempts']} "
            f"[{ctx.clip(what)}]")
        if _ran_late(r):
            add(r["delivered_t_h"], 3,
                f"STEER  delivered #{r['id']} "
                f"(boundary t={float(r['t_h']):.3f}) turn={r['seen_turn_id']}")

    for r in rows(conn, "decision_records"):
        verdict = _loads(r["verdict_json"]) or {}
        keys = ", ".join(f"{k}={verdict[k]}" for k in sorted(verdict))
        late = (f" (ran at t={float(r['delivered_t_h']):.3f})"
                if _ran_late(r) else "")
        add(r["t_h"], 5,
            f"DECIDE {r['popup_kind']} #{r['id']} state={r['state_label']} "
            f"src={r['source']}{late} {{{ctx.clip(keys)}}}")

    for r in rows(conn, "state_events"):
        if r["event"] in _NOISY_EVENTS:
            continue
        add(r["t_h"], 6,
            f"EVENT  {r['event']} {ctx.clip(r['detail'])}")

    for r in rows(conn, "agenda_items"):
        add(r["start_t_h"], 1,
            f"AGENDA start   {r['id']} [{r['activity']}] status={r['status']}")
        add(r["end_t_h"], 8,
            f"AGENDA end     {r['id']} status={r['status']}")

    for r in rows(conn, "llm_calls"):
        add(r["t_h"], 7,
            f"CALL   #{r['id']} lane={r['lane']} "
            f"prompt={r['prompt_tokens']} cached={r['cached_tokens']} "
            f"completion={r['completion_tokens']}")

    out.sort(key=lambda x: (x[0], x[1]))
    return [_head("TIMELINE")] + [
        f"{ctx.when(t)}  {text}" for t, _, text in out
    ]


# ------------------------------------------------------------ negotiations


def _negotiation_snapshots(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """Every persisted ``negotiation_state`` snapshot, per item, in order."""
    per: dict[str, list[dict]] = {}
    for r in rows(conn, "state_events",
                  "where event='negotiation_state' order by id"):
        snap = _loads(r["detail"])
        if not isinstance(snap, dict):
            continue
        snap["_t_h"] = r["t_h"]
        per.setdefault(str(snap.get("item_id")), []).append(snap)
    return per


def negotiations(ctx: Ctx) -> list[str]:
    """Per-item availability negotiation: who was told, who decided, and
    whether the model or the backstop ended it."""
    lines = [_head("NEGOTIATIONS")]
    per = _negotiation_snapshots(ctx.conn)
    if not per:
        return lines + ["  (none)"]
    decisions = rows(ctx.conn, "decision_records", "order by id")
    for item_id, snaps in per.items():
        last = snaps[-1]
        legs = [
            d for d in decisions
            if d["event_id"] == item_id
            and d["popup_kind"] == "tool_decide_event"
        ]
        window = f"{last.get('start_t_h')}..{last.get('end_t_h')}"
        lines.append(
            f"\n  {item_id}  [{last.get('activity')}]  window {window}"
        )
        lines.append(
            f"    phase={last.get('phase')} informed={last.get('informed')} "
            f"delays={last.get('delay_count')} "
            f"outcome={last.get('resolved_action')} "
            f"at={last.get('resolved_t_h')}"
        )
        lines.append(
            f"    afk_deadline={last.get('afk_deadline_t_h')} "
            f"last_decide_at={last.get('last_decide_at_t_h')} "
            f"turns_to_decide={last.get('turns_to_decide')}"
        )
        for d in legs:
            verdict = _loads(d["verdict_json"]) or {}
            lines.append(
                f"    leg  {ctx.when(d['t_h'])}  state={d['state_label']:8} "
                f"src={d['source']:8} {ctx.clip(json.dumps(verdict))}"
            )
        for snap in snaps:
            lines.append(
                f"    snap {ctx.when(snap['_t_h'])}  phase={snap.get('phase')}"
            )
    return lines


# --------------------------------------------------------------- decisions


def decisions(ctx: Ctx) -> list[str]:
    """The decision lane: every verdict plus the parse-failure rate."""
    lines = [_head("DECISIONS")]
    recs = [r for r in rows(ctx.conn, "decision_records", "order by id")
            if ctx.keep(r["t_h"], r["day"])]
    fails = [r for r in rows(ctx.conn, "state_events",
                             "where event='decision_parse_failed' order by id")
             if ctx.keep(r["t_h"], r["day"])]

    by_kind: dict[str, list[int]] = {}
    for r in recs:
        by_kind.setdefault(r["popup_kind"], [0, 0])[0] += 1
    for r in fails:
        d = _loads(r["detail"]) or {}
        by_kind.setdefault(str(d.get("popup_kind")), [0, 0])[1] += 1

    lines.append("  kind                        verdicts  parse-fails  rate")
    for kind, (ok, bad) in sorted(by_kind.items()):
        total = ok + bad
        rate = (bad / total * 100.0) if total else 0.0
        lines.append(f"  {kind:28} {ok:8} {bad:12} {rate:5.1f}%")

    lines.append("")
    for r in recs:
        verdict = _loads(r["verdict_json"]) or {}
        lines.append(
            f"  {ctx.when(r['t_h'])}  #{r['id']:3} {r['popup_kind']:20} "
            f"{r['state_label']!s:9} src={r['source']:8} "
            f"{ctx.clip(json.dumps(verdict, ensure_ascii=False))}"
        )
    if fails:
        lines.append("\n  parse failures (the model replied in prose):")
        for r in fails:
            d = _loads(r["detail"]) or {}
            lines.append(
                f"  {ctx.when(r['t_h'])}  {d.get('decision_id')} "
                f"{d.get('popup_kind')} mode={d.get('parse_failure_mode')} "
                f"{ctx.clip(str(d.get('raw_excerpt')))}"
            )
    return lines


# ------------------------------------------------------------------ steers


def steers(ctx: Ctx) -> list[str]:
    lines = [_head("STEERING QUEUE")]
    for r in rows(ctx.conn, "steering_queue", "order by id"):
        if not ctx.keep(r["t_h"], r["day"]):
            continue
        pay = _loads(r["payload_json"]) or {}
        lines.append(
            f"  #{r['id']:3} {ctx.when(r['t_h'])}  {r['kind']:24} "
            f"state={pay.get('state')!s:12} status={r['status']:10} "
            f"attempts={r['attempts']} delivered={r['delivered_t_h']}"
        )
        lines.append(
            f"        event={pay.get('event')!r} "
            f"{ctx.clip(pay.get('message'))}"
        )
    return lines


# ------------------------------------------------------------------ agenda


def agenda(ctx: Ctx) -> list[str]:
    lines = [_head("AGENDA")]
    for r in rows(ctx.conn, "agenda_items", "order by day, start_t_h"):
        if ctx.day is not None and r["day"] != ctx.day:
            continue
        lines.append(
            f"  day {r['day']}  {r['start_t_h']:6.2f}-{r['end_t_h']:6.2f}  "
            f"{r['status']:10} sal={r['salience']:.3f} "
            f"{r['source_type']:8} {r['id']:22} {r['activity']}"
        )
    arcs = rows(ctx.conn, "life_arcs", "order by id")
    if arcs:
        lines.append("\n  life arcs:")
        for r in arcs:
            lines.append(
                f"    {r['id']:8} {r['status']:8} progress={r['progress']:.3f} "
                f"{r['name']} -> {r['next_intention']}"
            )
    return lines


# ------------------------------------------------------------------- cache


#: Role prefix of the calls that FORK the context (judge, day planner,
#: onboarding) rather than extend it. Everything else is one mainline lane.
_FORK_PREFIX = "aux_"


def _is_fork(row: sqlite3.Row) -> bool:
    return str(row["role"] or "").startswith(_FORK_PREFIX)


def cache(ctx: Ctx) -> list[str]:
    """Prefix-cache accounting per call; the shared prefix is measured from
    the persisted envelopes rather than assumed."""
    lines = [_head("PREFIX CACHE")]
    calls = rows(ctx.conn, "llm_calls", "order by id")
    if not calls:
        return lines + ["  (no llm_calls rows)"]

    lanes: dict[str, list[int]] = {}
    for r in calls:
        acc = lanes.setdefault(str(r["lane"]), [0, 0, 0, 0])
        acc[0] += 1
        acc[1] += r["prompt_tokens"] or 0
        acc[2] += r["cached_tokens"] or 0
        acc[3] += r["completion_tokens"] or 0
    lines.append("  lane          calls   prompt   cached  completion  hit%")
    for lane, (n, p, c, comp) in sorted(lanes.items()):
        lines.append(
            f"  {lane:12} {n:6} {p:8} {c:8} {comp:11} "
            f"{(c / p * 100.0) if p else 0.0:5.1f}%"
        )

    lines.append(
        "\n  call  role                prompt  cached   hit%   "
        "shared-prefix  system  append  verdict"
    )
    # A fork is skipped as a predecessor, never compared against.
    prev_env: dict | None = None
    prev_t = 0.0
    for r in calls:
        env = envelope_of(r)
        prompt = r["prompt_tokens"] or 0
        cached = r["cached_tokens"] or 0
        hit = (cached / prompt * 100.0) if prompt else 0.0
        share_s, stable, grow = "        -", "  -", "     -"
        verdict = ""
        fork = _is_fork(r)
        if fork:
            verdict = "fork (not a stream extension)"
        elif env is not None and prev_env is not None:
            frac, sys_stable, break_at = provider_prefix_share(prev_env, env)
            share_s = f"{frac * 100:8.1f}%"
            stable = " ok" if sys_stable else " !!"
            kept = len(prev_env.get("messages") or []) - 1
            at = divergence(prev_env, env)
            grow = "    ok" if at >= kept else f"  @{at}/{kept}"
            if not sys_stable:
                verdict = "stable prefix CHANGED"
            elif break_at == "tools":
                verdict = "tool menu CHANGED"
            elif at < kept:
                verdict = f"stream REWRITTEN at message {at}"
            elif frac >= CACHE_FLOOR and hit / 100.0 < CACHE_FLOOR:
                idle = (r["t_h"] or 0.0) - prev_t
                verdict = (f"cache expired after {idle:.1f} h idle"
                           if idle >= CACHE_TTL_H else "prefix shared but not cached")
        elif env is None:
            share_s, verdict = "  no repro", "envelope not persisted"
        lines.append(
            f"  #{r['id']:3} {r['role'] or ''!s:18} {prompt:7} {cached:7} "
            f"{hit:5.1f}% {share_s} {stable}  {grow}  {verdict}"
        )
        if env is not None and not fork:
            prev_env = env
            prev_t = r["t_h"] or 0.0
    return lines


# ------------------------------------------------------------------ memory


def memory(ctx: Ctx) -> list[str]:
    lines = [_head("MEMORY")]
    for r in rows(ctx.conn, "memory_episodes", "order by occurred_at_t_h"):
        anchors = _loads(r["verbatim_anchors_json"]) or []
        lines.append(
            f"  {ctx.when(r['occurred_at_t_h'])}  {r['category']:18} "
            f"imp={r['importance']:.2f}  {ctx.clip(r['summary'])}"
        )
        lines.append(f"        id={r['id']} tags={_loads(r['tags_json'])}")
        for a in anchors:
            lines.append(f"        anchor: {ctx.clip(a)}")
    facts = rows(ctx.conn, "user_model_assertions", "order by seq")
    if facts:
        lines.append("\n  user model:")
        for r in facts:
            lines.append(
                f"    {r['key']:20} conf={r['confidence']:.2f} "
                f"{r['status']:8} {r['category']:10} {r['value']}"
            )
    return lines


# ------------------------------------------------------------------ checks


def _check_decision_lane(ctx: Ctx) -> list[Finding]:
    found: list[Finding] = []
    fails = rows(ctx.conn, "state_events",
                 "where event='decision_parse_failed'")
    recs = rows(ctx.conn, "decision_records")
    total = len(fails) + len(recs)
    if fails:
        rate = len(fails) / total * 100.0 if total else 0.0
        sev = ERROR if rate >= 25.0 else WARN
        by_id = Counter(str((_loads(r["detail"]) or {}).get("decision_id"))
                        for r in fails)
        found.append(Finding(
            sev, "decision-prose-reply",
            f"{len(fails)} of {total} decision calls came back as prose "
            f"instead of a tool call ({rate:.0f}%)",
            [f"{k}: {v} attempt(s)" for k, v in sorted(by_id.items())],
        ))
    abandoned = [r for r in rows(ctx.conn, "steering_queue")
                 if r["status"] == "abandoned"]
    if abandoned:
        found.append(Finding(
            ERROR, "steer-abandoned",
            f"{len(abandoned)} event boundary steer(s) exhausted their "
            "retries and were dropped without a decision",
            [f"#{r['id']} t={r['t_h']:.3f} {r['kind']} "
             f"attempts={r['attempts']} "
             f"{(_loads(r['payload_json']) or {}).get('event')}"
             for r in abandoned],
        ))
    placeholder = [
        r for r in rows(ctx.conn, "steering_queue")
        if (_loads(r["payload_json"]) or {}).get("event") == "?"
    ]
    if placeholder:
        found.append(Finding(
            WARN, "steer-placeholder-event",
            f"{len(placeholder)} steer(s) carry the literal event name '?' "
            "— they were enqueued with no active event to name",
            [f"#{r['id']} t={r['t_h']:.3f} {r['kind']}"
             for r in placeholder[:6]],
        ))
    return found


def _check_negotiations(ctx: Ctx) -> list[Finding]:
    found: list[Finding] = []
    for item_id, snaps in _negotiation_snapshots(ctx.conn).items():
        last = snaps[-1]
        if last.get("resolved_action") != "forced":
            continue
        afk = last.get("afk_deadline_t_h")
        end_t = last.get("end_t_h")
        resolved = last.get("resolved_t_h")
        if (
            afk is not None and end_t is not None and resolved is not None
            and afk < end_t and afk < resolved
        ):
            found.append(Finding(
                ERROR, "afk-decide-never-ran",
                f"{item_id}: the AFK decide leg was due at t={afk:.3f}, "
                f"inside the window, but nothing woke the runtime — the "
                f"backstop force-skipped it at t={resolved:.3f}",
                [(f"window {last.get('start_t_h')}..{end_t}, "
                  f"delays={last.get('delay_count')}, "
                  f"informed={last.get('informed')}")],
            ))
        if last.get("informed") is True and not last.get("delay_count"):
            legs = [
                d for d in rows(ctx.conn, "decision_records")
                if d["event_id"] == item_id
                and d["state_label"] == "decide"
                and d["source"] == "model"
            ]
            if not legs:
                found.append(Finding(
                    ERROR, "informed-never-decided",
                    f"{item_id}: she was told the event was coming and then "
                    "never got to decide on it — no model decide leg ran",
                ))
    return found


def _check_stream(ctx: Ctx) -> list[Finding]:
    found: list[Finding] = []
    stream = rows(ctx.conn, "messages", "order by id")
    # Adjacent system rows are the architecture since the card became a
    # stream row. What is worth reporting is how many are superseded copies.
    cards = [r for r in stream
             if r["role"] == "system"
             and str(r["content"] or "").startswith(
                 (_CARD_HEADER, *STATE_UPDATE_LEADS))]
    if len(cards) > _CARD_COPIES_WARN:
        fulls = [i for i, r in enumerate(cards)
                 if str(r["content"] or "").startswith(_CARD_HEADER)]
        superseded = fulls[-1] if fulls else 0
        found.append(Finding(
            WARN, "superseded-state-cards",
            f"{len(cards)} state card rows are in the record ({superseded} "
            "superseded copies). A request carries the newest full card and the "
            "updates after it — a cold prune drops the older cards — so this counts "
            "the record, not the context load",
            [f"#{r['id']} t={float(r['t_h']):.2f} "
             f"{len(str(r['content'] or ''))} chars" for r in cards[:6]],
        ))
    # A day's first card is the FULL one, and the day's first card is the only
    # one the memo allows. A second full-SHAPED card is NOT by itself a defect:
    # the writer falls back to the full body when a section update would not be
    # smaller (verified against the 2026-10-13 run — all four flagged days are
    # that branch, none sits near a restart). So when the writer logged its
    # cards, count first-of-day writes: two in one day is the memo-loss re-send.
    # Runs from before those events existed are read by shape, and only a
    # byte-identical second full card counts — a memo loss with a moved-on state
    # is indistinguishable from the by-design full body in text.
    card_writes = [r for r in rows(ctx.conn, "state_events")
                   if str(r["event"]) == "state_card"]
    day_firsts: dict[int, list] = {}
    for r in card_writes:
        detail = _loads(r["detail"]) or {}
        if detail.get("first_of_day"):
            day_firsts.setdefault(int(detail.get("day", 0)), []).append(r)
    if card_writes:
        resent_days = {day: writes for day, writes in day_firsts.items()
                       if len(writes) > 1}
        why = ("a first-of-day card was written twice — a restart read an "
               "already-carded day as its first and re-sent it")
    else:
        by_day: dict[int, list] = {}
        for r in stream:
            if r["role"] == "system" and str(r["content"] or "").startswith(_CARD_HEADER):
                by_day.setdefault(int(r["day"] or 0), []).append(r)
        resent_days = {}
        for day, rs in by_day.items():
            texts = [str(x["content"] or "") for x in rs]
            if len(rs) > 1 and len(set(texts)) < len(texts):
                resent_days[day] = rs
        why = ("a day holds a repeated FULL card (no card events to read: this "
               "run predates them), so a mid-day re-send is only certain where "
               "the card repeats byte for byte")
    if resent_days:
        found.append(Finding(
            WARN, "day-card-resent",
            f"{len(resent_days)} day(s) wrote a first-of-day card more than once — "
            f"{why}",
            [f"day {day}: " + ", ".join(
                f"#{r['id']} t={float(r['t_h']):.2f}" for r in rs)
             for day, rs in sorted(resent_days.items())[:4]],
        ))
    convo = [r for r in stream if r["role"] in ("user", "assistant")]
    # Chat turns only: a call's rows alternate inside the call window and answer
    # each other, so counting them as chat claims he was ignored when she was in
    # fact talking to him (14 of the 15 findings on the 2026-10-13-15 run were
    # call lines). The marker ships 2026-10-17; older runs have none.
    windows = _call_windows(ctx.conn)
    chat = [r for r in convo if not _is_call_row(r)
            and not _in_windows(float(r["t_h"]), windows)]
    unanswered = [
        (a["id"], b["id"]) for a, b in itertools.pairwise(chat)
        if a["role"] == "user" and b["role"] == "user"
    ]
    if unanswered:
        found.append(Finding(
            ERROR, "unanswered-user-turn",
            f"{len(unanswered)} user turn(s) with no reply between them and "
            "the next user turn",
            [f"#{a} never answered (next user turn #{b})"
             for a, b in unanswered[:6]],
        ))
    dupes = [
        (a["id"], b["id"]) for a, b in itertools.pairwise(convo)
        if a["role"] == b["role"] == "user"
        and (a["content"] or "").strip() == (b["content"] or "").strip()
        and images.of(a) == images.of(b)
    ]
    if dupes:
        found.append(Finding(
            WARN, "duplicate-user-turn",
            f"{len(dupes)} identical consecutive user turn(s) — a resend or "
            "manual row surgery left the same text in context twice",
            [f"#{a} == #{b}" for a, b in dupes[:6]],
        ))
    return found


def _check_agenda(ctx: Ctx) -> list[Finding]:
    found: list[Finding] = []
    items = rows(ctx.conn, "agenda_items")
    if not items:
        return found
    clock = max(
        [float(r["t_h"]) for r in rows(ctx.conn, "state_events")] or [0.0]
    )
    stale = [r for r in items
             if r["status"] == "planned" and float(r["end_t_h"]) < clock]
    if stale:
        found.append(Finding(
            WARN, "agenda-window-passed-unresolved",
            f"{len(stale)} agenda item(s) are still 'planned' after their "
            "window closed",
            [f"{r['id']} {r['start_t_h']:.2f}-{r['end_t_h']:.2f} "
             f"{r['activity']}" for r in stale[:6]],
        ))

    calls = rows(ctx.conn, "llm_calls", "order by id desc")
    tail = ""
    for r in calls:
        env = envelope_of(r)
        msgs = (env or {}).get("messages") or []
        if msgs and msgs[-1].get("role") == "system":
            tail = msgs[-1].get("content") or ""
            break
    done_block = _card_section(tail, "Done earlier")
    if done_block:
        misreported = [
            r for r in items
            if r["status"] in ("skipped", "abandoned")
            and str(r["activity"]) in done_block
        ]
        if misreported:
            found.append(Finding(
                ERROR, "card-reports-skipped-as-done",
                "the per-turn card lists item(s) she did NOT do under "
                "'Done earlier'",
                [f"{r['id']} status={r['status']} {r['activity']}"
                 for r in misreported],
            ))
    return found


#: The per-turn card's TEMPORAL FRAME buckets, in render order.
_CARD_SECTIONS = ("Done earlier", "Did not happen", "Happening now",
                  "Later today")


def _card_section(card: str, name: str) -> str:
    """One labelled block of a rendered state card, or "" when absent.

    The block runs from its own header to the next section header or blank
    line.
    """
    marker = f"{name}:"
    if marker not in card:
        return ""
    rest = card.split(marker, 1)[1]
    cuts = [rest.index(f"{s}:") for s in _CARD_SECTIONS if f"{s}:" in rest]
    if "\n\n" in rest:
        cuts.append(rest.index("\n\n"))
    return rest[: min(cuts)] if cuts else rest


def _check_metering(ctx: Ctx) -> list[Finding]:
    found: list[Finding] = []
    calls = rows(ctx.conn, "llm_calls")
    recs = rows(ctx.conn, "decision_records")
    if not calls:
        return [Finding(WARN, "no-call-metering",
                        "no llm_calls rows: nothing about token use or cost "
                        "was recorded for this run")]
    # The decision lane is the same model on the same lane as the mainline;
    # the row's role (the pop-up kind) tells them apart in the ledger.
    metered = {str(r["role"]) for r in calls}
    instants = [float(r["t_h"]) for r in calls if r["t_h"] is not None]
    model_recs = [r for r in recs if r["source"] == "model"]
    unmet: list[Any] = []
    for rec in model_recs:
        if str(rec["popup_kind"]) in metered:
            continue
        # A native pop-up rides INSIDE the mainline call, metered under
        # ``role='chat'`` at the same instant; a textual verdict is its own row.
        native = ("transport" in rec.keys()
                  and str(rec["transport"] or "").startswith("native"))
        if native and any(abs(t - float(rec["t_h"])) < 1e-9 for t in instants):
            continue
        unmet.append(rec)
    if unmet:
        kinds = sorted({str(r["popup_kind"]) for r in unmet})
        found.append(Finding(
            ERROR, "decision-calls-unmetered",
            f"{len(unmet)} of {len(model_recs)} model decision call(s) have "
            f"neither a ledger row of their own nor a mainline call at their "
            f"instant ({kinds}) — those tokens and that cost are not recorded",
            [f"llm_calls roles present: {sorted(metered)}",
             f"unmetered decision ids: "
             f"{[r['id'] for r in unmet][:12]}"],
        ))
    # ``raw_cost`` can be an absent column on old runs; a null raw_cost is
    # normal — spend is reconstructed from the token counts and pricing below.
    if all(("raw_cost" not in r.keys()) or (r["raw_cost"] is None) for r in calls):
        if all(price_for(_model_of(r)) is None for r in calls):
            found.append(Finding(
                WARN, "no-cost-recorded",
                "no call names a model with rates and raw_cost is null on "
                "every call: spend cannot be reconstructed from this run",
            ))
    unknown = sorted({_model_of(r) for r in calls
                      if _model_of(r) and _model_of(r) not in MODELS})
    if unknown:
        found.append(Finding(
            WARN, "cost-rates-unknown",
            f"{len(unknown)} model id(s) are missing from harness.pricing, so "
            f"their cost comes from the fallback tier: {unknown}",
            [f"fallback rates: {DEFAULT_MODEL_PRICING} per 1M tokens"],
        ))
    return found


def _model_of(row: Any) -> str:
    """The row's model id, or "" when the column is absent (old runs)."""
    if "model" not in row.keys():
        return ""
    return str(row["model"] or "").strip()


#: Trailing blocks a call may legitimately not have persisted. A decide
#: round carries the steer and, on a second ask, the re-ask; both become rows
#: with the decision it records, and a round that records nothing re-queues.
_DECIDE_TRANSIENTS = 2


def _transient_slots(role: str) -> int:
    """How many trailing messages the NEXT request may drop."""
    return _DECIDE_TRANSIENTS if role.startswith("tool_decide") else 0


#: Events that sanction a stream rebuild: the stream sheds stale cards and
#: old decision pairs once when the provider's cache went cold, and the day
#: boundary compacts it. Both break the byte chain on purpose, both are
#: logged with what they did.
_REBUILD_EVENTS = ("context_pruned", "context_compacted")


def stream_rebuilds(conn: sqlite3.Connection) -> list[tuple[float, str, str]]:
    """Logged sanctioned rebuilds, oldest first: ``(t_h, event, note)``.

    ``note`` names the sanction for a reader: "cold prune, idle 7.8 h" (the
    prune's own idle figure) or "context compaction".
    """
    out: list[tuple[float, str, str]] = []
    for row in rows(conn, "state_events",
                    "where event in ('context_pruned', 'context_compacted') "
                    "order by t_h"):
        event = str(row["event"])
        detail = _loads(row["detail"])
        if event == "context_pruned":
            idle = detail.get("idle_h") if isinstance(detail, dict) else None
            note = (f"cold prune, idle {float(idle):.1f} h"
                    if isinstance(idle, (int, float)) else "cold prune")
        else:
            note = "context compaction"
        out.append((float(row["t_h"] or 0.0), event, note))
    return out


def rebuild_note(events: list[tuple[float, str, str]],
                 t0: float, t1: float) -> str | None:
    """The sanction note for a rebuild logged in ``(t0, t1]``, or None."""
    for t_h, _event, note in events:
        if t0 < t_h <= t1:
            return note
    return None


def _check_cache(ctx: Ctx) -> list[Finding]:
    """The append-only invariant, over the mainline chain only.

    A generation must be repeated WHOLE: every block it carried is a stream
    row. A decide round may drop its trailing steer and re-ask, which become
    rows only once the round records a decision — a round that never parsed
    records nothing and re-queues. An earlier divergence means a row the
    model already read changed or vanished.
    """
    found: list[Finding] = []
    calls = [r for r in rows(ctx.conn, "llm_calls", "order by id")
             if not _is_fork(r)]
    rebuilds = stream_rebuilds(ctx.conn)
    prev_env: dict | None = None
    prev_id = 0
    prev_role = ""
    drift: list[str] = []
    wasted: list[str] = []
    short: list[str] = []
    expired: list[str] = []
    rewritten: list[str] = []
    sanctioned: list[str] = []
    prev_t = 0.0
    prev_prompt = 0
    for r in calls:
        env = envelope_of(r)
        if env is None:
            continue
        if prev_env is not None:
            frac, sys_stable, break_at = provider_prefix_share(prev_env, env)
            prompt = r["prompt_tokens"] or 0
            hit = ((r["cached_tokens"] or 0) / prompt) if prompt else 0.0
            sent = len(prev_env.get("messages") or [])
            kept = sent - _transient_slots(prev_role)
            at = divergence(prev_env, env)
            if not sys_stable:
                drift.append(f"#{r['id']}")
            elif break_at == "tools":
                drift.append(f"#{r['id']} (tool menu)")
            elif at < kept:
                note = rebuild_note(rebuilds, prev_t, float(r["t_h"] or 0.0))
                if note:
                    sanctioned.append(
                        f"#{prev_id} -> #{r['id']}: diverges at message {at} "
                        f"— {note}"
                    )
                else:
                    rewritten.append(
                        f"#{prev_id} -> #{r['id']}: diverges at message {at}, "
                        f"but #{prev_id} sent {sent} and a {prev_role} call may "
                        f"drop only its last {sent - kept}"
                    )
            elif prompt and frac >= CACHE_FLOOR and hit < CACHE_FLOOR:
                idle = (r["t_h"] or 0.0) - prev_t
                line = (f"#{r['id']} shared={frac * 100:.0f}% "
                        f"cached={hit * 100:.0f}% ({prompt} prompt tokens)")
                if idle >= CACHE_TTL_H:
                    expired.append(f"{line} after {idle:.1f} h idle")
                else:
                    wasted.append(line)
            elif (prev_prompt and prev_role == "chat" and r["role"] == "chat"
                  and at >= kept and hit >= CACHE_FLOOR):
                # The warm law holds exactly for chat-to-chat full carries:
                # cached is ``128 * floor(previous prompt / 128)``. A full
                # block or more below it means an older backend re-billed
                # tokens the provider had already seen (#131). Decide rounds
                # drop their trailing steer, so the banked floor can sit a
                # block or two lower on purpose — not flagged here.
                expected = 128 * (prev_prompt // 128)
                cached = int(r["cached_tokens"] or 0)
                if expected >= 128 and cached <= expected - 128:
                    short.append(
                        f"#{r['id']} cached {cached:,} vs block floor "
                        f"{expected:,} (from #{prev_id}'s prompt) — "
                        f"{(expected - cached) // 128} block(s), "
                        f"{expected - cached:,} token(s) re-billed"
                    )
        prev_env = env
        prev_t = r["t_h"] or 0.0
        prev_prompt = r["prompt_tokens"] or 0
        prev_id = int(r["id"])
        prev_role = str(r["role"] or "")
    if drift:
        found.append(Finding(
            ERROR, "stable-prefix-changed",
            "the persona/system prefix or the tool menu is not byte-identical "
            "across calls",
            drift[:8],
        ))
    if rewritten:
        found.append(Finding(
            ERROR, "context-stream-rewritten",
            f"{len(rewritten)} mainline call(s) did not extend the previous "
            "request: something the model already read changed or was "
            "dropped, so it re-read a different history and the cache is "
            "lost from that message on",
            rewritten[:8],
        ))
    if sanctioned:
        found.append(Finding(
            INFO, "context-rebuilt-by-design",
            f"{len(sanctioned)} mainline call(s) diverged right after a "
            "logged stream rebuild (cold prune / compaction) — the prune "
            "sheds stale cards and old decision pairs once, and the "
            "provider's cache was cold anyway: the rebuild is paid for, "
            "not a lost cache",
            sanctioned[:8],
        ))
    if wasted:
        found.append(Finding(
            ERROR, "prefix-shared-but-not-cached",
            f"{len(wasted)} call(s) re-sent a proven byte-identical prefix "
            "that the provider did not serve from cache — the request landed "
            "on a backend holding none of it (routing / cold start), so the "
            "whole prompt was re-billed",
            wasted[:8],
        ))
    if short:
        found.append(Finding(
            WARN, "cache-rebilled-below-floor",
            f"{len(short)} call(s) cached fewer blocks than the previous "
            "request had banked — a warm pair matches the 128-token block "
            "floor exactly, so an older backend re-billed tokens that were "
            "already sent",
            short[:8],
        ))
    if expired:
        found.append(Finding(
            INFO, "cache-expired-after-idle",
            f"{len(expired)} call(s) came after the provider's cache had "
            f"expired (idle >= {CACHE_TTL_H} h): the prefix was sound, the "
            "provider no longer held it",
            expired[:8],
        ))
    return found


def _check_memory(ctx: Ctx) -> list[Finding]:
    found: list[Finding] = []
    eps = rows(ctx.conn, "memory_episodes")
    machine = [r for r in eps
               if "negotiation_forced" in (r["tags_json"] or "")]
    if machine:
        found.append(Finding(
            WARN, "machine-reason-stored-as-memory",
            f"{len(machine)} memory episode(s) hold a server-generated "
            "verdict reason as their summary — machine rationale is audit "
            "data, and it now reaches the prompt as recalled experience",
            [f"{r['id']}: {r['summary']}" for r in machine[:6]],
        ))
    thin = [r for r in eps
            if r["category"] == "user_fact" and len(r["summary"].split()) <= 5]
    if thin:
        found.append(Finding(
            WARN, "thin-user-fact",
            f"{len(thin)} extracted user fact(s) are five words or fewer — "
            "keyword-shaped rather than a stated fact",
            [f"{r['id']}: {r['summary']!r}" for r in thin[:6]],
        ))
    return found


CHECKS = (
    _check_decision_lane,
    _check_negotiations,
    _check_stream,
    _check_agenda,
    _check_metering,
    _check_cache,
    _check_memory,
)


def collect_findings(ctx: Ctx) -> list[Finding]:
    """Every invariant finding, sorted worst-first.

    The single source for the ``checks`` view and for any other reader.
    """
    found: list[Finding] = []
    for check in CHECKS:
        found.extend(check(ctx))
    found.sort(key=lambda f: (_RANK[f.severity], f.code))
    return found


def run_checks(ctx: Ctx) -> tuple[list[str], int]:
    """Every invariant check. Returns ``(lines, exit_code)``; the code is 1
    when an ERROR finding stands, so this doubles as a post-run gate."""
    found = collect_findings(ctx)
    lines = [_head("CHECKS")]
    if not found:
        return lines + ["  all clear"], 0
    counts = Counter(f.severity for f in found)
    lines.append(
        "  " + ", ".join(f"{counts.get(s, 0)} {s}"
                         for s in (ERROR, WARN, INFO) if counts.get(s))
    )
    lines.append("")
    lines.extend(f.render() for f in found)
    return lines, (1 if counts.get(ERROR) else 0)


# --------------------------------------------------------------------- CLI


def render(ctx: Ctx, view: str) -> tuple[str, int]:
    if view == "checks":
        lines, code = run_checks(ctx)
        return "\n".join(lines), code
    views = {
        "timeline": timeline, "negotiations": negotiations,
        "decisions": decisions, "steers": steers, "agenda": agenda,
        "cache": cache, "memory": memory,
    }
    if view == "all":
        out: list[str] = []
        for name in ("agenda", "timeline", "negotiations", "decisions",
                     "steers", "cache", "memory"):
            out.extend(views[name](ctx))
        lines, code = run_checks(ctx)
        out.extend(lines)
        return "\n".join(out), code
    return "\n".join(views[view](ctx)), 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m harness.trace",
        description="Read-only inspection of a harness run database: what "
                    "happened, and which invariants it broke.",
    )
    parser.add_argument("view", nargs="?", default="timeline", choices=VIEWS)
    parser.add_argument("--db", "--store", dest="db", required=True,
                        help="path to the run's SQLite database")
    parser.add_argument("--day", type=int, default=None,
                        help="restrict to one day index")
    parser.add_argument("--from", dest="t_from", type=float, default=None,
                        help="earliest virtual hour to include")
    parser.add_argument("--to", dest="t_to", type=float, default=None,
                        help="latest virtual hour to include")
    parser.add_argument("--width", type=int, default=96,
                        help="text clip width; 0 for no clipping")
    parser.add_argument("--out", default=None,
                        help="write to this file instead of stdout")
    args = parser.parse_args(argv)

    try:
        conn = open_db(args.db)
    except (FileNotFoundError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        ctx = Ctx(
            conn=conn, anchor=load_anchor(conn), day=args.day,
            t_from=args.t_from, t_to=args.t_to, width=args.width,
        )
        text, code = render(ctx, args.view)
    finally:
        conn.close()

    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
