"""SQLite store tests (W-E1) — extended with the vertical-slice §15 seam (A2)."""

from harness.domain import (
    LifeArc,
    ProactiveIntent,
)
from harness.store import SQLiteStore


# Vertical-slice seam

def test_life_arc_crud(tmp_path):
    store = SQLiteStore(tmp_path / "s.db")
    arc = LifeArc("a1", "photography", "photography", 4, 0.37, "active",
                  "practice portraits")
    store.upsert_life_arc(arc)
    store.upsert_life_arc(LifeArc("a2", "novel", "reading", 1, 0.5, "active",
                                  "read chapter 12"))
    got = store.get_life_arc("a1")
    assert got is not None and got.progress == 0.37
    assert [a.id for a in store.list_life_arcs()] == ["a2", "a1"]
    store.upsert_life_arc(
        LifeArc("a1", "photography", "photography", 4, 0.5, "active",
                "practice portraits")
    )
    arc = store.get_life_arc("a1")
    assert arc is not None and arc.progress == 0.5
    store.update_life_arc_status("a1", "completed")
    assert [a.id for a in store.list_life_arcs(status="completed")] == ["a1"]
    assert [a.id for a in store.list_life_arcs(status="active")] == ["a2"]
    store.close()


def test_proactive_intent_crud_and_resolve(tmp_path):
    store = SQLiteStore(tmp_path / "s.db")
    intent = ProactiveIntent(
        "p1", "arc progress", "life_arc", "a1", "progress",
        100.0, 104.0, 0.7, "arc a1 at progress 0.37",
    )
    store.save_proactive_intent(intent)
    loaded = store.load_proactive_intent("p1")
    assert loaded is not None and loaded.hook == "progress"
    assert [i.id for i in store.list_proactive_intents()] == ["p1"]
    assert [i.id for i in store.list_proactive_intents(status="active")] == ["p1"]
    store.update_proactive_intent_status("p1", "superseded")
    assert [i.id for i in store.list_proactive_intents(status="active")] == []
    # unresolved before the source exists; resolvable after
    assert store.resolve_intent_source(intent) is None
    store.upsert_life_arc(
        LifeArc("a1", "photography", "photography", 4, 0.37, "active",
                "practice portraits")
    )
    resolved = store.resolve_intent_source(intent)
    assert resolved is not None and resolved.id == "a1"
    # Unknown source types do not resolve.
    alien = ProactiveIntent("p2", "x", "universe", "u1", "h", 1.0, 2.0, 0.1, "e")
    assert store.resolve_intent_source(alien) is None
    store.close()


def test_a_repeated_system_block_is_not_stored_twice(tmp_path):
    store = SQLiteStore(tmp_path / "s.db")
    store.add_message("system", "card", t_h=1.0, day=0)
    store.add_message("system", "card", t_h=1.1, day=0)
    rows = store.messages_since(0)
    assert len(rows) == 1 and rows[0]["content"] == "card"
    store.close()


def test_an_empty_system_block_is_dropped(tmp_path):
    store = SQLiteStore(tmp_path / "s.db")
    store.add_message("system", "card", t_h=1.0, day=0)
    store.add_message("system", "   \n ", t_h=1.1, day=0)
    rows = store.messages_since(0)
    assert len(rows) == 1 and rows[0]["content"] == "card"
    store.close()
