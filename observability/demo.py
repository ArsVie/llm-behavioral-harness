"""Demo mode: every JSON response scrubbed before it leaves the server.

``python -m observability --demo`` serves the Debug page alone, for showing the
panel to an audience. The read model runs on the real rows, so every number,
size, cache figure and ordering is the run's own; only strings are touched,
and the rule is default-deny:

- a string under a structural key (``kind``, ``role``, ``status`` ...) passes;
- a machine-written string (a snake_case name, ``key=value`` words, a date)
  passes;
- a plan item's name becomes a stable alias (``task 03``);
- everything else — prompts, messages, replies, reasons — becomes filler of
  the same shape, word for word.

A key this module has never heard of is therefore scrubbed, not shown.
"""

from __future__ import annotations

import json
import re
import zlib
from pathlib import PurePath
from typing import Any

#: Keys whose string values are schema or machine vocabulary, never prose.
PASS_KEYS: frozenset[str] = frozenset({
    "kind", "severity", "role", "lane", "model", "state", "status", "key",
    "code", "verdict_code", "type", "transport", "source", "source_type",
    "date", "weekday", "month", "stamp", "real", "real_now", "local_now",
    "scanned_at", "phase", "phase_label", "current", "shape", "boundary",
    "mode", "name", "enum", "required", "popup_kind", "reasoning_effort",
    "tool_calls", "finish_reason", "verdict", "tools_source", "error",
})

#: Keys naming a plan item: aliased, so the same item keeps one name.
ALIAS_KEYS: frozenset[str] = frozenset({"activity", "tag", "event", "event_label"})

#: The page's own display names, which are prose-shaped but not private.
DISPLAY_LABELS: frozenset[str] = frozenset({
    "Conversation", "System prompt", "Tool schemas", "day plan", "day plans",
    "state card", "state cards", "card update", "card updates",
    "writing guidance", "closing guidance", "arriving event", "arriving events",
    "voice call", "voice call start/end", "presence", "user message",
    "his messages", "companion reply", "her replies", "tool call", "tool calls",
    "tool result", "tool results",
})

#: Whole-phrase renames for strings that pass: the companion's vocabulary in
#: a general agent's words. Order matters: phrases before their own words.
RENAMES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(rf"\b{pattern}(?!\w)", re.IGNORECASE), word) for pattern, word in (
        ("his messages", "user messages"),
        ("her replies", "assistant replies"),
        ("companion reply", "assistant reply"),
        ("voice call start/end", "session start/end"),
        ("voice call", "live session"),
        ("card updates", "state updates"),
        ("card update", "state update"),
        ("state cards", "state snapshots"),
        ("state card", "state snapshot"),
        ("fiction frame", "framing"),
        ("persona voice", "persona"),
        ("affective bearing", "tone state"),
        ("behavioral bearing", "behavior state"),
        ("life arcs", "long-running goals"),
        ("mood brief", "state brief"),
        ("mood", "score"),
        ("M=", "score="),
        ("card:", "rule:"),
        ("your character", "the persona"),
        ("menstrual", "baseline"),
        ("follicular", "ramp_up"),
        ("ovulatory", "peak"),
        ("luteal_early", "steady"),
        ("luteal_late", "wind_down"),
        ("companion", "assistant"),
        ("she", "the agent"),
        ("her", "the agent's"),
        ("he", "the user"),
        ("him", "the user"),
        ("his", "the user's"),
    ))

#: Keys where one bare lowercase word is a machine verdict, not a name.
WORD_KEYS: frozenset[str] = frozenset({
    "label", "action", "resolved_action", "opened_by", "close_reason",
    "reason", "state_label", "parse_failure_mode", "detail", "raw",
})
_WORD = re.compile(r"^[a-z]+$")
#: A plan item's id ends in its name (``ag_3_i_<name>``): the id stays.
_ITEM_NAME = re.compile(r"\b(ag_\d+_i)_\w+")
_MACHINE = re.compile(
    r"^[a-z0-9]+(_[a-z0-9]+)+( \([a-z_ ]+\))?$"          # snake_case (status)
    r"|^(\S+=[\w.\-]*)( \S+=[\w.\-]*)*$"                 # key=value words
    r"|^\d+ ?chars$"
    r"|^[\d\-:T+. ]+$"                                   # dates, clocks, numbers
    r"|^unlabelled · \d+/\d+$"
    r"|^[\w.\-]+/[\w.\-]+$")                             # a run label
_LETTERS = re.compile(r"[^\W\d_]+")
_FINDING_SUBJECT = re.compile(r"^\S+( [^:]{0,40})?: ")
_FILLER = ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do "
           "eiusmod tempor incididunt ut labore et dolore magna aliqua enim "
           "ad minim veniam quis nostrud exercitation ullamco laboris nisi "
           "aliquip ex ea commodo consequat duis aute irure in reprehenderit "
           "voluptate velit esse cillum fugiat nulla pariatur").split()

#: Item name → alias, in first-seen order for the life of the process.
_aliases: dict[str, str] = {}


def _filler_word(match: re.Match[str]) -> str:
    word = match.group()
    pick = _FILLER[zlib.crc32(word.lower().encode("utf-8")) % len(_FILLER)]
    return pick.capitalize() if word[:1].isupper() else pick


def filler(text: str) -> str:
    """The same shape, none of the words: letters replaced run by run."""
    return _LETTERS.sub(_filler_word, text)


def rename(text: str) -> str:
    """A passing string in a general agent's vocabulary."""
    for pattern, word in RENAMES:
        text = pattern.sub(word, text)
    return _ITEM_NAME.sub(r"\1", text).replace("face_", "style_")


#: The engine's regime names, under neutral ones (the page aliases them back).
REGIMES: dict[str, str] = {
    "menstrual": "baseline", "follicular": "ramp_up", "ovulatory": "peak",
    "luteal_early": "steady", "luteal_late": "wind_down",
}


def _token(text: str) -> str:
    return REGIMES.get(text) or _ITEM_NAME.sub(r"\1", text).replace("face_", "style_")


def alias(text: str) -> str:
    """A stable stand-in for one plan item's name."""
    key = text.strip().lower()
    if key not in _aliases:
        _aliases[key] = f"task {len(_aliases) + 1:02d}"
    return _aliases[key]


def _string(text: str, key: str) -> str:
    if not text:
        return text
    if text.endswith(".db"):
        path = PurePath(text)
        return f"{path.parent.name}/{path.stem}"
    if key in ("tz",):
        # The run's own zone names a place; the offset in every stamp stays.
        return "Etc/GMT+6" if text != "UTC" else text
    if key in PASS_KEYS:
        # One bare token may be a key the page looks colours up by ("his",
        # "hers"): only the regime names and item ids change on it.
        return rename(text) if " " in text else _token(text)
    if key in ALIAS_KEYS:
        return alias(text)
    if key == "finding.message":
        # An invariant's own sentence is the harness' wording; its subject is
        # a plan item's id and name.
        return rename(_FINDING_SUBJECT.sub("item: ", text, count=1))
    if text[:1] in "{[":
        try:
            return json.dumps(scrub(json.loads(text)), ensure_ascii=False)
        except (ValueError, TypeError):
            pass
    if (text in DISPLAY_LABELS or _MACHINE.match(text)
            or (key in WORD_KEYS and _WORD.match(text))):
        return rename(text)
    return filler(text)


def scrub(value: Any, key: str = "") -> Any:
    """``value`` with every string decided by the key it sits under."""
    if isinstance(value, dict):
        # Only an invariant's finding carries a harness-written ``message``;
        # any other ``message`` is someone's words.
        finding = "code" in value and "severity" in value
        return {name: ("demo" if name == "root" and isinstance(item, str)
                       else scrub(item, "finding.message" if finding and name == "message"
                                  else str(name)))
                for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(item, key) for item in value]
    if isinstance(value, str):
        return _string(value, key)
    return value
