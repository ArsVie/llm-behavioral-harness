"""She knows his name: identity rides the stable prefix, never a recall.

The name is not a memory: it is one line in the pinned prefix. No name stored ->
no line, which keeps every existing prompt byte-identical.
"""

from __future__ import annotations

from harness.assembler import build_context_messages, stable_system
from harness.domain import CompanionSnapshot, MemoryContext, UserProfile
from harness.prompts import (
    FICTION_FRAME,
    FREE_WILL,
    SYSTEM_CORE_WITH_TOOLS,
    USER_NAME_LINE,
    user_name_line,
)
from tests.helpers.domain_builders import nova_persona
from tests.helpers.store import make_session, make_store

MINE = ("mathematics", "lifting")


def _snapshot() -> CompanionSnapshot:
    return CompanionSnapshot(
        persona=nova_persona(),
        current_behavior=None,
        current_activity=None,
        agenda=(),
        life_arcs=(),
        memory_context=MemoryContext(
            recent_turns=(), session_context=(), episodes=(), user_model=None,
            evidence_anchors=(),
        ),
        recent_conversation=(),
        proactive_intent=None,
    )


# the line itself


def test_a_name_renders_as_one_sentence():
    assert user_name_line("Ars") == USER_NAME_LINE.format(name="Ars")


def test_no_name_and_a_blank_name_both_render_nothing():
    assert user_name_line(None) == ""
    assert user_name_line("") == ""
    assert user_name_line("   ") == ""


def test_the_name_is_stripped():
    assert user_name_line("  Ars  ") == "His name is Ars."


# the stable prefix


def test_without_a_name_the_prompt_is_byte_identical():
    prompt = stable_system("the core")
    assert prompt == "\n\n".join(
        [FREE_WILL, "the core", FICTION_FRAME, SYSTEM_CORE_WITH_TOOLS]
    )


def test_the_name_rides_after_the_free_will_line():
    parts = stable_system("the core", user_name="Ars").split("\n\n")
    assert parts[0] == FREE_WILL
    assert parts[1] == "His name is Ars."
    assert parts[2] == "the core"


def test_the_name_is_read_from_the_snapshot_path_too():
    prompt = stable_system(None, _snapshot(), user_name="Ars")
    assert "His name is Ars." in prompt
    assert prompt.startswith(FREE_WILL)


def test_the_context_pair_forwards_the_name():
    stable, messages = build_context_messages(
        _snapshot(), [], None, day_block="the core", user_name="Ars",
    )
    assert "His name is Ars." in stable
    assert messages == []


# the session reads the stored profile


def test_the_session_reads_the_stored_name(tmp_path):
    store = make_store(tmp_path)
    store.save_user_profile(UserProfile(name="Ars", interests=MINE))
    session = make_session(store)
    assert session.user_name == "Ars"
    assert "His name is Ars." in session._stable_system_now()


def test_an_empty_store_names_nobody(tmp_path):
    session = make_session(make_store(tmp_path))
    assert session.user_name == ""
    assert "His name is" not in session._stable_system_now()


def test_the_name_is_read_once_per_run(tmp_path):
    store = make_store(tmp_path)
    store.save_user_profile(UserProfile(name="Ars", interests=MINE))
    session = make_session(store)
    assert session.user_name == "Ars"
    store.save_user_profile(UserProfile(name="Someone", interests=MINE))
    assert session.user_name == "Ars"


def test_the_turn_the_session_sends_carries_the_name(tmp_path):
    """The mainline request's stable half, as the client would receive it."""
    store = make_store(tmp_path)
    store.save_user_profile(UserProfile(name="Ars", interests=MINE))
    session = make_session(store)
    assert "His name is Ars." in session._stable_system_now()
    assert session._stable_system_now() == session._stable_system_now()
