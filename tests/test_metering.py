"""Auxiliary calls reach the ledger without changing the call.

``MeteredClient`` records them; these tests pin the recording and the
non-interference: same result, same gates, same exceptions.
"""

from __future__ import annotations


from harness.bootstrap import ensure_companion_initialized
from harness.client import FakeClient
from harness.clock import VirtualClock
from harness.domain import UserProfile
from harness.metering import MeteredClient
from tests.helpers.store import make_session, make_store

SEED = 20260912

REPLY = "{\"source\": \"model\"}"


class _BareClient:
    """A client with no ``chat_with_meta``: a capability gate must see that."""

    supports_json = False
    model = "bare-model"

    def chat(self, messages, **kwargs):  # pragma: no cover - never called here
        return "bare"


def _rows(store):
    """Ledger rows as the SCHEMA actually stores them.

    There is no ``prompt`` column: the ledger keeps ``prompt_hash`` always and
    the payload only in ``repro_json`` under audit mode (privacy mode drops it),
    so a test asserts the hash, never the text.
    """
    return store.conn.execute(
        "SELECT day, t_h, role, prompt_hash, response FROM llm_calls ORDER BY id"
    ).fetchall()


def test_a_store_with_no_ledger_is_a_no_op():
    class _NoLedger:
        pass

    metered = MeteredClient(
        FakeClient(responses=["ok"]), _NoLedger(), VirtualClock(0.0), "aux_x"
    )
    assert metered.chat([{"role": "user", "content": "hi"}]) == "ok"


def test_a_broken_ledger_never_breaks_the_call():
    """The aux callers fall back to their heuristics on ANY client exception, so
    an unwritable ledger must degrade to a report, never to a raised error."""
    seen = []

    class _AngryStore:
        def log_llm_call(self, *args, **kwargs):
            raise RuntimeError("disk full")

    metered = MeteredClient(
        FakeClient(responses=["fine"]), _AngryStore(), VirtualClock(0.0),
        "aux_judge", logger=seen.append,
    )
    assert metered.chat([{"role": "user", "content": "x"}]) == "fine"
    assert seen and "ledger write failed" in seen[0]


# --- wiring: the four callers actually go through the proxy -------------------


def test_the_session_meters_its_judge_and_planner_clients(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    session = make_session(store, client=FakeClient())
    assert isinstance(session.judge_client, MeteredClient), (
        "the judge burns tokens every finalize"
    )
    assert session._planner_client() is None, "off by default: byte parity"

    monkeypatch.setenv("HARNESS_DAY_PLANNER", "1")
    assert isinstance(session._planner_client(), MeteredClient)
    store.close()


def test_onboarding_model_calls_land_in_the_ledger(tmp_path):
    """The extension and the routine catalog are the two onboarding callers."""
    store = make_store(tmp_path, "onboard.db")
    ensure_companion_initialized(
        store,
        seed=SEED,
        user=UserProfile(name="tx", interests=("quantum harmonica repair",)),
        client=FakeClient(responses=["{}", "{}"]),
    )
    roles = [row[2] for row in _rows(store)]
    store.close()
    assert "aux_interest_extension" in roles, (
        "an off-catalog interest asks the model — that call must be visible"
    )
    assert "aux_routine_setup" in roles
