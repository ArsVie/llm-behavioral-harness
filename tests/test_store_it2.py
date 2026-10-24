"""A7 persistence unit tests — proactive provenance, canonical L4 storage,
call-reproducibility audit (iteration-2 plan §5-A7)."""

from harness.domain import UserModelAssertion, UserModelCategory
from harness.store import SQLiteStore


# M1 — messages.intent_id (proactive provenance)

# M2 — canonical L4 categories stored directly

def test_upsert_assertion_legacy_prefix_derivation(tmp_path):
    """Callers that do not pass the enum (pre-slice memory.py shape) get the
    documented prefix derivation; the stored value is still canonical."""
    store = SQLiteStore(tmp_path / "s.db")
    store.upsert_assertion(
        UserModelAssertion("current_preferences:coffee", "espresso", 0.8, 1.0,
                           ("e1",), "current")
    )
    store.upsert_assertion(
        UserModelAssertion("identity", "Bruno's human", 0.9, 2.0, ("e2",),
                           "current")
    )
    store.upsert_assertion(
        UserModelAssertion("user:dog:name", "Bruno", 0.7, 3.0, ("e3",), "current")
    )
    store.upsert_assertion(
        UserModelAssertion("noprefix_thing", "odd key", 0.4, 4.0, (), "current")
    )
    assert store.get_assertion_category("current_preferences:coffee") is \
        UserModelCategory.CURRENT_PREFERENCE
    assert store.get_assertion_category("identity") is UserModelCategory.IDENTITY
    assert store.get_assertion_category("user:dog:name") is \
        UserModelCategory.IMPORTANT_ENTITY
    assert store.get_assertion_category("noprefix_thing") is \
        UserModelCategory.IMPORTANT_ENTITY
    assert store.get_assertion_category("missing") is None
    store.close()


# M3 — call reproducibility audit (eval mode)
