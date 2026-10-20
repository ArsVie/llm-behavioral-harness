"""SillyTavern character cards as an authored persona core.

A card is a character spec written for the RP frontends (SillyTavern, Agnai,
RisuAI): identity prose, a personality summary, a frozen scene, greetings,
example dialogue, an optional keyed lorebook. The harness has exactly ONE slot
a card can fill: the authored persona core (``persona.core``), the stable-prefix
paragraph after the free-will line. Everything else the card carries is already
owned by the harness — the scene by the clock and the agenda, her openings by
the day-0 plan and the proactive lane, the register by ``TURN_STYLE``, her
knowledge by interests, memory and the state card.

So the importer RENDERS a core and REPORTS every field it dropped and why. It
never pastes a field where the field does not belong: a card-level
``system_prompt`` would displace the owner-pinned stable prefix, and a
``mes_example`` block would import the RP formatting the writing row exists to
keep out.

Config: ``HARNESS_PERSONA_CARD`` names a card to read as the voice, ahead of
``HARNESS_PERSONA_FILE``. Unset (the default) changes nothing.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from harness.persona_file import MAX_CORE_CHARS

#: Config key naming a character card to read as the authored voice.
CARD_ENV = "HARNESS_PERSONA_CARD"

#: ``tEXt`` chunk keywords, in lookup order: V3 first, then the V2 slot.
PNG_KEYWORDS = ("ccv3", "chara")

#: What ``{{user}}`` becomes when no name is known. A card's ``{{user}}`` is a
#: name slot: the harness passes his stored display name when it has one, and
#: this pronoun is the fallback (it is also the register everything else in the
#: prompt uses about him).
USER_REF = "him"

_WS = re.compile(r"[ \t]+")
_BLANK_RUN = re.compile(r"\n{3,}")
#: Sentence end, used to cut an oversized core without chopping a word.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


class CardError(ValueError):
    """The card cannot be read as a character card at all."""


@dataclass(frozen=True)
class StCard:
    """One character card, normalized across the V1/V2/V3 layouts."""

    name: str
    description: str = ""
    personality: str = ""
    scenario: str = ""
    first_mes: str = ""
    mes_example: str = ""
    system_prompt: str = ""
    post_history_instructions: str = ""
    alternate_greetings: tuple[str, ...] = ()
    character_book: Mapping[str, Any] | None = None
    tags: tuple[str, ...] = ()
    creator_notes: str = ""
    spec: str = ""
    spec_version: str = ""
    source: str = ""

    @property
    def book_entries(self) -> int:
        """How many keyed lorebook entries the card carries (0 when none)."""
        book = self.character_book or {}
        entries = book.get("entries") if isinstance(book, Mapping) else None
        return len(entries) if isinstance(entries, (list, tuple)) else 0


@dataclass(frozen=True)
class FieldNote:
    """What the importer did with one card field, and why."""

    field_name: str
    chars: int
    used: bool
    reason: str


@dataclass(frozen=True)
class CardCore:
    """A rendered persona core plus the report of what it cost."""

    core: str
    notes: tuple[FieldNote, ...] = ()
    truncated_chars: int = 0

    @property
    def used_fields(self) -> tuple[str, ...]:
        return tuple(n.field_name for n in self.notes if n.used)

    @property
    def dropped_fields(self) -> tuple[str, ...]:
        return tuple(n.field_name for n in self.notes if not n.used)


def _text(value: Any) -> str:
    """A card string field as stripped text (missing/None -> "")."""
    return value.strip() if isinstance(value, str) else ""


def _strings(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(s for s in (_text(v) for v in value) if s)


def parse_card(obj: Any, *, source: str = "") -> StCard:
    """Normalize a decoded card object (V1 flat, V2/V3 ``data``) into ``StCard``.

    Raises :class:`CardError` when the object carries no character name at all,
    which is the only field every layout requires.
    """
    if not isinstance(obj, Mapping):
        raise CardError(f"card is not a JSON object ({type(obj).__name__})")
    spec = _text(obj.get("spec"))
    spec_version = _text(obj.get("spec_version"))
    data: Mapping[str, Any] = obj
    nested = obj.get("data")
    if isinstance(nested, Mapping):
        data = nested
    name = _text(data.get("name"))
    if not name:
        raise CardError("card has no name")
    book = data.get("character_book")
    return StCard(
        name=name,
        description=_text(data.get("description")),
        personality=_text(data.get("personality")),
        scenario=_text(data.get("scenario")),
        first_mes=_text(data.get("first_mes")),
        mes_example=_text(data.get("mes_example")),
        system_prompt=_text(data.get("system_prompt")),
        post_history_instructions=_text(data.get("post_history_instructions")),
        alternate_greetings=_strings(data.get("alternate_greetings")),
        character_book=book if isinstance(book, Mapping) else None,
        tags=_strings(data.get("tags")),
        creator_notes=_text(data.get("creator_notes")),
        spec=spec,
        spec_version=spec_version,
        source=source,
    )


def card_from_json(path: str | Path) -> StCard:
    """Read a ``.json`` card (the plain export)."""
    target = Path(path).expanduser()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CardError(f"cannot read {target} ({exc})") from exc
    except json.JSONDecodeError as exc:
        raise CardError(f"{target} is not valid JSON ({exc})") from exc
    return parse_card(raw, source=str(target))


def png_text_chunks(data: bytes) -> dict[str, str]:
    """Uncompressed ``tEXt`` chunks of a PNG, keyed by their keyword.

    A malformed or non-PNG stream returns whatever was read before the damage:
    the card lookup treats missing keywords as "no card in this file".
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return {}
    chunks: dict[str, str] = {}
    offset = 8
    while offset + 8 <= len(data):
        try:
            length = struct.unpack(">I", data[offset:offset + 4])[0]
        except struct.error:  # pragma: no cover - length slice is 4 bytes
            break
        kind = data[offset + 4:offset + 8]
        body = data[offset + 8:offset + 8 + length]
        offset += 12 + length
        if kind == b"IEND":
            break
        if kind != b"tEXt" or b"\x00" not in body:
            continue
        keyword, _, value = body.partition(b"\x00")
        chunks[keyword.decode("latin-1", "replace")] = value.decode(
            "latin-1", "replace"
        )
    return chunks


def _decode_payload(payload: str) -> Any:
    """Card payload as JSON: base64 (SillyTavern) or, failing that, raw JSON."""
    text = payload.strip()
    if text.startswith("{"):
        return json.loads(text)
    try:
        return json.loads(base64.b64decode(text, validate=False).decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CardError(f"PNG card payload is not decodable ({exc})") from exc


def card_from_png(path: str | Path) -> StCard:
    """Read a card embedded in a PNG's ``tEXt`` chunk (``ccv3``, else ``chara``)."""
    target = Path(path).expanduser()
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise CardError(f"cannot read {target} ({exc})") from exc
    chunks = png_text_chunks(data)
    for keyword in PNG_KEYWORDS:
        payload = chunks.get(keyword)
        if payload:
            return parse_card(_decode_payload(payload), source=str(target))
    raise CardError(f"{target} carries no character card chunk (ccv3/chara)")


def load_card(path: str | Path) -> StCard:
    """Read a card by file type: ``.png`` (embedded) or ``.json`` (plain)."""
    target = Path(path).expanduser()
    suffix = target.suffix.lower()
    if suffix == ".png":
        return card_from_png(target)
    if suffix == ".json":
        return card_from_json(target)
    raise CardError(
        f"unsupported card file {target.name!r}: expected .png or .json "
        "(packaged .charx/.byaf archives are not read)"
    )


def _template(text: str, name: str, user_ref: str) -> str:
    """Card placeholders to plain words; ``<START>`` markers are separators."""
    out = text.replace("{{char}}", name).replace("{{user}}", user_ref)
    out = out.replace("<START>", "\n")
    return _BLANK_RUN.sub("\n\n", _WS.sub(" ", out)).strip()


def _user_ref(user_ref: str | None) -> str:
    """The name a card's ``{{user}}`` renders as: his, or the pronoun fallback."""
    clean = (user_ref or "").strip()
    return clean or USER_REF


def _cut(text: str, max_chars: int) -> tuple[str, int]:
    """``text`` cut at a sentence end within ``max_chars``; the loss in chars."""
    if len(text) <= max_chars:
        return text, 0
    head = text[:max_chars]
    ends = [m.end() for m in _SENTENCE_END.finditer(head)]
    cut_at = ends[-1] if ends else head.rfind(" ")
    if cut_at <= 0:
        cut_at = max_chars
    return head[:cut_at].rstrip(), len(text) - cut_at


def _example_block(card: StCard, name: str, user_ref: str) -> str:
    """The card's example dialogue as a compact calibration note.

    Kept out of the default render: examples carry the RP frontends' formatting
    (asterisk actions, long turns) and the harness owns the register.
    """
    body = _template(card.mes_example, name, user_ref)
    if not body:
        return ""
    turns = [line.strip() for line in body.splitlines() if line.strip()]
    return "\n".join(turns[-8:])


def render_core(
    card: StCard,
    *,
    max_chars: int = MAX_CORE_CHARS,
    include_scenario: bool = False,
    include_examples: bool = False,
    user_ref: str | None = None,
) -> CardCore:
    """Render the card as a persona core plus the field-by-field report.

    ``description`` + ``personality`` are the core. ``scenario`` and
    ``mes_example`` are opt-in calibrations, because both collide with state the
    harness owns; every other field is reported as dropped. ``user_ref`` is the
    name a card's ``{{user}}`` renders as — his display name when the caller
    knows it, the pronoun fallback otherwise.
    """
    name = card.name
    ref = _user_ref(user_ref)
    notes: list[FieldNote] = []

    identity = _template(card.description, name, ref)
    traits = _template(card.personality, name, ref)
    parts = [p for p in (identity, traits) if p]
    notes.append(
        FieldNote("description", len(card.description), bool(identity),
                  "who she is")
    )
    notes.append(
        FieldNote("personality", len(card.personality), bool(traits),
                  "traits summary, appended to the description")
    )

    scenario = _template(card.scenario, name, ref)
    if include_scenario and scenario:
        parts.append(f"The situation right now: {scenario}")
    notes.append(
        FieldNote(
            "scenario", len(card.scenario), include_scenario and bool(scenario),
            "the harness owns the situation (day block, agenda, state card, "
            "presence); opt in with include_scenario",
        )
    )

    examples = _example_block(card, name, ref) if include_examples else ""
    if examples:
        parts.append("How she talks, from her own scenes:\n" + examples)
    notes.append(
        FieldNote(
            "mes_example", len(card.mes_example), bool(examples),
            "example dialogue imports the RP register TURN_STYLE keeps out; "
            "opt in with include_examples",
        )
    )

    for field_name, chars, reason in (
        ("first_mes", len(card.first_mes),
         "her openings come from the day plan and the proactive lane"),
        ("alternate_greetings", sum(len(g) for g in card.alternate_greetings),
         "same slot as first_mes; the harness opens the conversation itself"),
        ("system_prompt", len(card.system_prompt),
         "the stable prefix is owner-pinned (free will, core, fiction frame, "
         "tool protocol); a card override would displace it"),
        ("post_history_instructions", len(card.post_history_instructions),
         "no post-history slot; the register rides TURN_STYLE in the stream"),
        ("character_book", sum(len(str(e)) for e in (card.character_book or {}).get("entries", []) or []),
         "no keyed injection; her knowledge arrives through interests, memory "
         "and the state card"),
        ("creator_notes", len(card.creator_notes), "notes for a human, never prompted"),
        ("tags", sum(len(t) for t in card.tags), "organizational metadata"),
    ):
        notes.append(FieldNote(field_name, chars, False, reason))

    core = "\n\n".join(parts).strip()
    if not core:
        raise CardError(f"card {name!r} renders an empty persona core")
    core, lost = _cut(core, max_chars)
    return CardCore(core=core, notes=tuple(notes), truncated_chars=lost)


def render_report(card: StCard, rendered: CardCore) -> str:
    """The ingest report a human reads before trusting the core."""
    lines = [
        f"card: {card.name}"
        + (f"  (spec {card.spec} {card.spec_version})" if card.spec else "  (V1)"),
        f"source: {card.source or 'in memory'}",
        f"core: {len(rendered.core)} chars"
        + (f"  ({rendered.truncated_chars} cut)" if rendered.truncated_chars else ""),
        "fields:",
    ]
    for note in rendered.notes:
        mark = "used " if note.used else "drop "
        lines.append(f"  {mark}{note.field_name:<24}{note.chars:>6}c  {note.reason}")
    return "\n".join(lines)


def card_path() -> Path | None:
    """The configured card, or None when none is configured."""
    raw = (os.environ.get(CARD_ENV) or "").strip()
    return Path(raw).expanduser() if raw else None


def card_core(
    path: str | Path | None = None, *, logger=None, user_ref: str | None = None
) -> str | None:
    """The configured card rendered as a persona core, or None.

    Never raises: an unreadable, empty or oversized-but-empty card logs and
    falls back to the persona file, exactly like a broken persona file does.
    ``user_ref`` is his display name for the card's ``{{user}}`` slots.
    """
    target = path if path is not None else card_path()
    if target is None:
        return None
    log = logger or (lambda _msg: None)
    try:
        card = load_card(target)
        rendered = render_core(card, user_ref=user_ref)
    except CardError as exc:
        log(f"persona card: {exc}; using the next voice source")
        return None
    log(
        f"persona card: {card.name} -> {len(rendered.core)} chars "
        f"(used {', '.join(rendered.used_fields) or 'nothing'}; "
        f"dropped {', '.join(rendered.dropped_fields)}; "
        f"user slot {_user_ref(user_ref)!r})"
    )
    return rendered.core


def main(argv: list[str] | None = None) -> int:
    """CLI: report a card, or write its rendered core for HARNESS_PERSONA_FILE."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m harness.cards",
        description="Render a SillyTavern character card as a persona core.",
    )
    parser.add_argument("card", help="path to a .png or .json character card")
    parser.add_argument("--out", help="write the rendered core to this file")
    parser.add_argument("--include-scenario", action="store_true",
                        help="append the card's scenario line to the core")
    parser.add_argument("--include-examples", action="store_true",
                        help="append a calibration block from mes_example")
    parser.add_argument("--max-chars", type=int, default=MAX_CORE_CHARS,
                        help=f"core size cap (default {MAX_CORE_CHARS})")
    parser.add_argument("--user-name", default=None,
                        help="the name {{user}} renders as (default: the "
                             "pronoun fallback)")
    args = parser.parse_args(argv)

    try:
        card = load_card(args.card)
        rendered = render_core(
            card,
            max_chars=args.max_chars,
            include_scenario=args.include_scenario,
            include_examples=args.include_examples,
            user_ref=args.user_name,
        )
    except CardError as exc:
        print(f"error: {exc}")
        return 2
    print(render_report(card, rendered))
    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered.core + "\n", encoding="utf-8")
        print(f"core written: {out}")
    else:
        print("\n--- core ---\n" + rendered.core)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())
