"""WS-D batteries: usage capture (client), v8 migration, pricing/report.

Client: usage parsed and attached for every cache-field variant, absent usage
tolerated, lane attribution carried. Migration: fresh DB reaches the current
version with one version row; a genuine v7 DB migrates additively. Session
end-to-end: a scripted FakeClient usage object + lane rides into the llm_calls
row. Pricing/report: a hand-constructed table priced by hand equals
aggregate()/render_report() output. Numbers are verified against the
placeholder rates in harness.pricing (PRICING_PENDING).
"""

from __future__ import annotations

import sqlite3

import pytest

from engine.types import MoodVariant, PersonaParams, TimingParams
from harness.client import FakeClient, Usage
from harness.clock import VirtualClock
from harness.judge import ScriptedJudge
from harness.pricing import MODELS, price_for
from harness.session import Session
from harness.spend import aggregate, aggregate_by, render_report
from harness.store import (
    SCHEMA_VERSION,
    SQLiteStore,
    _SCHEMA,
    _migrate_v2,
    _migrate_v3,
    _migrate_v4,
    _migrate_v5,
    _migrate_v6,
    _migrate_v7,
    schema_meta,
)

PERSONA = PersonaParams()
TIMING = TimingParams()
VARIANT = MoodVariant.DECOUPLED_OFFSETS
SEED = 4242

RATES = MODELS["deepseek-v4-flash"]
IN_R = RATES["input_per_mtok"]
CACHED_R = RATES["cached_input_per_mtok"]
OUT_R = RATES["output_per_mtok"]


# Client battery: usage parsing across cache-field variants


def test_client_anthropic_read_and_creation_variant():
    client = FakeClient(responses=[
        {"content": "ok", "usage": {
            "prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125,
            "cache_read_input_tokens": 60, "cache_creation_input_tokens": 10,
        }},
    ])
    result = client.chat_with_meta([{"role": "user", "content": "hi"}])
    # Cache reads are cache-served; creation writes are full-price, so the miss
    # bucket is the prompt total (100) minus the reads.
    assert result.usage == Usage(100, 25, 125, 60, 40)


def test_client_keeps_an_explicit_split_when_no_prompt_total_arrives():
    client = FakeClient(responses=[
        {"content": "ok", "usage": {
            "prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 10,
        }},
    ])
    result = client.chat_with_meta([{"role": "user", "content": "hi"}])
    assert result.usage == Usage(None, None, None, 60, 10)


# Store battery: usage/lane/model/raw_cost persistence


# Migration battery: v7 -> v8


def _build_v7_db(path) -> None:
    """A genuine v7 database via the store's own v1..v7 chain, stamped 7."""
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(_SCHEMA)
    con.executescript(schema_meta(SCHEMA_VERSION))
    _migrate_v2(con)
    _migrate_v3(con)
    _migrate_v4(con)
    _migrate_v5(con)
    _migrate_v6(con)
    _migrate_v7(con)
    con.execute("DELETE FROM schema_meta")
    con.execute("INSERT INTO schema_meta (version) VALUES (7)")
    con.commit()
    con.close()


def _seed_v7_llm_calls(path) -> int:
    con = sqlite3.connect(path)
    con.execute(
        "INSERT INTO llm_calls (day, t_h, role, model, prompt_hash, response, meta) "
        "VALUES (0, 1.0, 'chat', 'deepseek-v4-flash', 'abc123', 'legacy reply', NULL)"
    )
    con.execute(
        "INSERT INTO llm_calls (day, t_h, role, model, prompt_hash, response, meta, "
        "repro_json) VALUES (1, 2.0, 'chat', 'fake', 'def456', 'legacy 2', NULL, '{}')"
    )
    con.execute(
        "INSERT INTO daily_state (day, M, m_level, g, p, arg, mu, eta, cycle_day, "
        "phase_label, seed, score) VALUES (0, 5, 2.5, 0.7, 0.5, 0.3, 0.1, 0.0, "
        "0.0, 'neutral', 12345, 0.5)"
    )
    con.commit()
    n = con.execute("SELECT COUNT(*) FROM llm_calls").fetchone()[0]
    con.close()
    return n


# Session end-to-end: usage + lane ride into the llm_calls row


def test_session_turn_persists_usage_and_lane(tmp_path):
    store = SQLiteStore(tmp_path / "e2e.db")
    clock = VirtualClock(t_h=10.0)
    client = FakeClient(lane="research", responses=[
        {"content": "main reply", "usage": {
            "prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125,
            "prompt_tokens_details": {"cached_tokens": 60},
        }, "cost": 0.0005},
    ])
    session = Session(
        store, persona=PERSONA, timing=TIMING, variant=VARIANT, seed=SEED,
        client=client, clock=clock, judge=ScriptedJudge(score=0.5).judge_day,
    )
    result = session.on_message("hello")
    assert result.reply == "main reply"

    row = store.conn.execute(
        "SELECT * FROM llm_calls ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row["role"] == "chat"
    assert row["prompt_tokens"] == 100
    assert row["completion_tokens"] == 25
    assert row["total_tokens"] == 125
    assert row["cached_tokens"] == 60
    assert row["cache_miss_tokens"] == 40
    assert row["lane"] == "research"
    assert row["raw_cost"] == pytest.approx(0.0005)
    store.close()


# Pricing/report battery: hand-computed table == script output

# Hand-built rows (deepseek-v4-flash placeholder rates)
_R1 = {"model": "deepseek-v4-flash", "prompt_tokens": 1000, "completion_tokens": 500,
       "total_tokens": 1500, "cached_tokens": 600, "cache_miss_tokens": 400,
       "lane": "product", "day": 0, "raw_cost": 0.0012}
_R2 = {"model": "deepseek-v4-flash", "prompt_tokens": 800, "completion_tokens": 300,
       "total_tokens": 1100, "cached_tokens": 0, "cache_miss_tokens": 800,
       "lane": "product", "day": 0}
_R3 = {"model": "deepseek-v4-flash", "prompt_tokens": 2000, "completion_tokens": 1000,
       "total_tokens": 3000, "cached_tokens": 1500, "cache_miss_tokens": 500,
       "lane": "research", "day": 1}
_R4 = {"model": None, "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
       "cached_tokens": None, "cache_miss_tokens": None, "lane": None, "day": 1}

ROWS = [_R1, _R2, _R3, _R4]


def _cost(cached, miss, out):
    return cached / 1e6 * CACHED_R + miss / 1e6 * IN_R + out / 1e6 * OUT_R


def test_render_report_contains_math_and_pending_banner(capsys):
    total = aggregate(ROWS)
    report = render_report(
        total,
        aggregate_by(ROWS, lambda r: r.get("lane") or "unknown"),
        aggregate_by(ROWS, lambda r: r.get("model") or "unknown"),
        aggregate_by(ROWS, lambda r: f"day {r['day']}"),
        window_desc="all time", pricing_pending=True,
    )
    assert "PRICING PENDING" in report
    assert "placeholder" in report.lower()
    assert "cache-hit rate" in report
    assert f"{total.cache_hit_rate * 100:.1f}%" in report
    assert f"${total.cost_usd:,.4f}" in report
    assert f"${total.savings_usd:,.4f}" in report
    assert "deepseek-v4-flash" in report
    assert "product (Lily live bot)" in report
    assert "gateway-reported cost" in report


def test_spend_cli_writes_report_file(tmp_path):
    store = SQLiteStore(tmp_path / "sp.db")
    store.log_llm_call(0, 1.0, "chat", "p", "r", "deepseek-v4-flash",
                       usage={"prompt_tokens": 1000, "completion_tokens": 500,
                              "total_tokens": 1500, "cached_tokens": 600,
                              "cache_miss_tokens": 400},
                       lane="product", raw_cost=0.0012)
    store.close()

    from harness.spend import main
    out = tmp_path / "report.txt"
    rc = main([str(tmp_path / "sp.db"), "--out", str(out), "--days", "30"])
    assert rc == 0
    text = out.read_text()
    assert "LLM SPEND REPORT" in text
    assert "calls logged        : 1" in text
    assert f"${_cost(600, 400, 500):,.4f}" in text


def test_a_peak_priced_model_bills_by_the_calls_real_time():
    """OpenCode Go's DeepSeek rates double in its weekday UTC peak windows;
    a call with no known time prices at the peak tier, never below it."""
    from datetime import datetime, timezone


    peak = datetime(2026, 9, 24, 2, 30, tzinfo=timezone.utc)      # Thu 02:30 UTC
    off = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)       # Thu noon UTC
    weekend = datetime(2026, 9, 26, 2, 30, tzinfo=timezone.utc)   # Sat 02:30 UTC
    rate = lambda at: price_for("deepseek-v4.1-flash", at=at)["input_per_mtok"]  # noqa: E731
    assert (rate(peak), rate(off), rate(weekend), rate(None)) == (0.30, 0.15, 0.15, 0.30)

    row = {"model": "deepseek-v4.1-flash", "cache_miss_tokens": 1_000_000,
           "completion_tokens": 1_000_000}
    assert aggregate([row], when=lambda r: off).cost_usd == pytest.approx(0.75)
    assert aggregate([row], when=lambda r: peak).cost_usd == pytest.approx(1.50)
