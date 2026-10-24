"""A character card fills the persona-core slot, and reports what it costs.

The card is a foreign format: it carries a scene, openings, example dialogue,
a card-level system prompt and a keyed lorebook. The harness has one slot for
it, so the importer renders the core and names every field it dropped.
"""

from __future__ import annotations

import base64
import json
import struct
import zlib

import pytest

from harness.cards import (
    CARD_ENV,
    CardError,
    card_core,
    card_from_json,
    card_from_png,
    load_card,
    main,
    parse_card,
    png_text_chunks,
    render_core,
    render_report,
)
from harness.persona_file import MAX_CORE_CHARS

V2 = {
    "spec": "chara_card_v2",
    "spec_version": "2.0",
    "data": {
        "name": "Aiko",
        "description": "{{char}} is a barista. {{user}} is a regular.",
        "personality": "Sarcastic, quietly protective.",
        "scenario": "Closing time at the cafe.",
        "first_mes": "\"You again?\"",
        "mes_example": "<START>\n{{user}}: Rough day?\n{{char}}: Define rough.",
        "creator_notes": "slow burn",
        "system_prompt": "Write in third person.",
        "post_history_instructions": "Stay in character.",
        "alternate_greetings": ["\"We're closed.\"", "\"Back again?\""],
        "tags": ["original", "slice-of-life"],
        "character_book": {
            "name": "Cafe lore",
            "entries": [{"keys": ["late"], "content": "The cafe closes at 2am."}],
        },
        "extensions": {},
    },
}


def _chunk(kind: bytes, body: bytes) -> bytes:
    return (
        struct.pack(">I", len(body))
        + kind
        + body
        + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    )


def _png(*texts: tuple[str, str]) -> bytes:
    """A 1x1 grey PNG carrying the given ``tEXt`` chunks."""
    out = b"\x89PNG\r\n\x1a\n"
    out += _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
    for keyword, value in texts:
        out += _chunk(b"tEXt", keyword.encode("latin-1") + b"\x00" + value.encode("latin-1"))
    out += _chunk(b"IDAT", zlib.compress(b"\x00\x00")) + _chunk(b"IEND", b"")
    return out


def _payload(obj) -> str:
    return base64.b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")


def _write(tmp_path, payload: bytes, name="card.png"):
    path = tmp_path / name
    path.write_bytes(payload)
    return path


# parsing


def test_a_v1_card_is_the_flat_object():
    card = parse_card({"name": "Alice", "description": "Curious.", "personality": "Bold."})
    assert card.name == "Alice"
    assert card.description == "Curious."
    assert card.spec == ""
    assert card.book_entries == 0


def test_a_v2_card_reads_through_its_data_block():
    card = parse_card(V2, source="aiko.png")
    assert card.name == "Aiko"
    assert card.spec == "chara_card_v2"
    assert card.source == "aiko.png"
    assert card.alternate_greetings == ("\"We're closed.\"", "\"Back again?\"")
    assert card.tags == ("original", "slice-of-life")
    assert card.book_entries == 1


def test_a_v3_card_reads_like_v2():
    v3 = json.loads(json.dumps(V2))
    v3["spec"], v3["spec_version"] = "chara_card_v3", "3.0"
    card = parse_card(v3)
    assert card.spec == "chara_card_v3"
    assert card.name == "Aiko"


def test_a_card_without_a_name_is_refused():
    with pytest.raises(CardError, match="name"):
        parse_card({"description": "nameless"})


def test_a_non_object_is_refused():
    with pytest.raises(CardError, match="JSON object"):
        parse_card(["not", "a", "card"])


def test_a_json_card_reads_from_disk(tmp_path):
    path = tmp_path / "aiko.json"
    path.write_text(json.dumps(V2), encoding="utf-8")
    assert card_from_json(path).name == "Aiko"


def test_broken_json_names_the_file(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(CardError, match="not valid JSON"):
        card_from_json(path)


# the PNG container


def test_the_png_reader_takes_only_text_chunks():
    data = _png(("chara", _payload(V2)), ("Software", "SillyTavern"))
    assert png_text_chunks(data)["Software"] == "SillyTavern"
    assert set(png_text_chunks(data)) == {"chara", "Software"}


def test_a_png_card_is_base64_json_in_a_text_chunk(tmp_path):
    card = card_from_png(_write(tmp_path, _png(("chara", _payload(V2)))))
    assert card.name == "Aiko"
    assert card.description.startswith("{{char}} is a barista")


def test_v3_outranks_v2_in_the_same_file(tmp_path):
    v3 = json.loads(json.dumps(V2))
    v3["spec"] = "chara_card_v3"
    v3["data"]["name"] = "V3 Aiko"
    data = _png(("chara", _payload(V2)), ("ccv3", _payload(v3)))
    assert card_from_png(_write(tmp_path, data)).name == "V3 Aiko"


def test_a_raw_json_payload_is_accepted_too(tmp_path):
    data = _png(("chara", json.dumps(V2)))
    assert card_from_png(_write(tmp_path, data)).name == "Aiko"


def test_a_png_without_a_card_chunk_is_refused(tmp_path):
    with pytest.raises(CardError, match="no character card chunk"):
        card_from_png(_write(tmp_path, _png(("Software", "x"))))


def test_a_png_payload_that_is_not_json_is_refused(tmp_path):
    with pytest.raises(CardError, match="not decodable"):
        card_from_png(_write(tmp_path, _png(("chara", "Zm9v"))))


def test_a_packaged_card_archive_is_named_as_unsupported(tmp_path):
    path = tmp_path / "card.charx"
    path.write_bytes(b"PK\x03\x04")
    with pytest.raises(CardError, match="unsupported"):
        load_card(path)


# rendering the core


def test_the_core_is_description_then_personality():
    rendered = render_core(parse_card(V2))
    assert rendered.core.startswith("Aiko is a barista. him is a regular.")
    assert rendered.core.endswith("Sarcastic, quietly protective.")
    assert rendered.used_fields == ("description", "personality")


def test_the_placeholders_never_reach_the_prompt():
    core = render_core(parse_card(V2)).core
    assert "{{char}}" not in core and "{{user}}" not in core


def test_the_harness_owned_fields_are_dropped_by_default():
    rendered = render_core(parse_card(V2))
    assert {"scenario", "first_mes", "alternate_greetings", "mes_example",
            "system_prompt", "post_history_instructions", "character_book",
            "creator_notes", "tags"} <= set(rendered.dropped_fields)
    assert "Closing time" not in rendered.core
    assert "Define rough" not in rendered.core


def test_the_scenario_is_opt_in():
    core = render_core(parse_card(V2), include_scenario=True).core
    assert "The situation right now: Closing time at the cafe." in core


def test_the_examples_are_opt_in_and_capped():
    rendered = render_core(parse_card(V2), include_examples=True)
    assert "How she talks" in rendered.core
    assert "Define rough." in rendered.core
    assert "mes_example" in rendered.used_fields


def test_an_oversized_core_is_cut_at_a_sentence_and_reported():
    long_card = parse_card({
        "name": "Long",
        "description": " ".join(["This sentence is short."] * 400),
    })
    rendered = render_core(long_card, max_chars=200)
    assert len(rendered.core) <= 200
    assert rendered.core.endswith("short.")
    assert rendered.truncated_chars > 0


def test_a_card_that_renders_nothing_is_refused():
    with pytest.raises(CardError, match="empty persona core"):
        render_core(parse_card({"name": "Empty"}))


def test_the_report_names_every_field_it_dropped():
    card = parse_card(V2, source="aiko.png")
    text = render_report(card, render_core(card))
    assert "card: Aiko" in text
    assert "drop character_book" in text
    assert "used description" in text


# the configured voice


def test_no_card_configured_means_the_persona_file_still_decides(monkeypatch):
    monkeypatch.delenv(CARD_ENV, raising=False)
    assert card_core() is None


def test_a_configured_card_renders_the_core(tmp_path, monkeypatch):
    path = _write(tmp_path, _png(("chara", _payload(V2))))
    monkeypatch.setenv(CARD_ENV, str(path))
    core = card_core()
    assert core is not None
    assert core.startswith("Aiko is a barista")


def test_a_broken_card_falls_back_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv(CARD_ENV, str(_write(tmp_path, _png(("Software", "x")))))
    lines = []
    assert card_core(logger=lines.append) is None
    assert lines and "persona card" in lines[0]


def test_the_core_cap_is_the_persona_file_cap():
    assert MAX_CORE_CHARS == 4000


# the edges a real card hits


def test_an_unreadable_json_card_names_the_file(tmp_path):
    with pytest.raises(CardError, match="cannot read"):
        card_from_json(tmp_path / "gone.json")


def test_an_unreadable_png_names_the_file(tmp_path):
    with pytest.raises(CardError, match="cannot read"):
        card_from_png(tmp_path / "gone.png")


def test_bytes_that_are_not_a_png_hold_no_chunks():
    assert png_text_chunks(b"not a png at all") == {}


def test_load_card_dispatches_a_json_file(tmp_path):
    path = tmp_path / "aiko.json"
    path.write_text(json.dumps(V2), encoding="utf-8")
    assert load_card(path).name == "Aiko"


def test_a_core_with_no_sentence_end_is_cut_at_the_cap():
    card = parse_card({"name": "Run", "description": "x" * 500})
    rendered = render_core(card, max_chars=100)
    assert len(rendered.core) == 100
    assert rendered.truncated_chars == 400


def test_examples_asked_for_but_absent_add_nothing():
    rendered = render_core(parse_card({"name": "Quiet", "description": "Calm."}),
                           include_examples=True)
    assert rendered.core == "Calm."
    assert "mes_example" in rendered.dropped_fields


# the CLI


def test_the_cli_prints_the_report_and_writes_the_core(tmp_path):
    path = tmp_path / "card.json"
    path.write_text(json.dumps(V2), encoding="utf-8")
    out = tmp_path / "nested" / "core.txt"
    assert main([str(path), "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8").startswith("Aiko is a barista")


def test_the_cli_prints_the_core_when_no_file_is_asked_for(tmp_path, capsys):
    path = tmp_path / "card.json"
    path.write_text(json.dumps(V2), encoding="utf-8")
    assert main([str(path), "--include-scenario", "--max-chars", "4000"]) == 0
    assert "The situation right now" in capsys.readouterr().out


def test_the_cli_reports_a_broken_card_without_raising(tmp_path, capsys):
    path = tmp_path / "card.charx"
    path.write_bytes(b"PK\x03\x04")
    assert main([str(path)]) == 2
    assert "unsupported" in capsys.readouterr().out


# the {{user}} slot is a name slot


def test_a_card_user_slot_takes_his_name():
    card = parse_card({"name": "Lily", "description": "{{user}} is her favourite."})
    assert render_core(card, user_ref="Ars").core == "Ars is her favourite."


def test_without_a_name_a_card_falls_back_to_the_pronoun():
    card = parse_card({"name": "Lily", "description": "{{user}} is her favourite."})
    assert render_core(card).core == "him is her favourite."


def test_card_core_passes_the_name_through(tmp_path, monkeypatch):
    path = tmp_path / "card.json"
    path.write_text('{"name": "Lily", "description": "{{user}} is here."}',
                    encoding="utf-8")
    monkeypatch.setenv(CARD_ENV, str(path))
    lines = []
    assert card_core(logger=lines.append, user_ref="Ars") == "Ars is here."
    assert "'Ars'" in lines[0]


def test_the_cli_takes_a_user_name(tmp_path, capsys):
    path = tmp_path / "card.json"
    path.write_text('{"name": "Lily", "description": "{{user}} is here."}',
                    encoding="utf-8")
    assert main([str(path), "--user-name", "Ars"]) == 0
    assert "Ars is here." in capsys.readouterr().out


def test_a_card_voice_renders_his_name_at_cold_start(tmp_path, monkeypatch):
    """The wiring: the stored profile is read before the voice is rendered."""
    from harness.bootstrap import ensure_companion_initialized
    from harness.domain import UserProfile
    from harness.persona_file import PERSONA_FILE_ENV
    from tests.helpers.store import make_store

    monkeypatch.delenv(PERSONA_FILE_ENV, raising=False)
    path = tmp_path / "card.json"
    path.write_text(
        '{"name": "Lily", "description": "{{char}} is smug. {{user}} is hers."}',
        encoding="utf-8",
    )
    monkeypatch.setenv(CARD_ENV, str(path))
    store = make_store(tmp_path, "name.db")
    try:
        boot = ensure_companion_initialized(
            store, seed=8001,
            user=UserProfile(name="Ars", interests=("mathematics",)), day=0,
        )
        assert boot.persona.core == "Lily is smug. Ars is hers."
    finally:
        store.close()
