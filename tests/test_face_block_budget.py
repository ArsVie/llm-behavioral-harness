"""The face block is prompt real estate: keep it lean, keep every cue.

Owner (2026-10-18): the expression descriptions carried a lot of fluff. The
trim keeps what earns its place — the drawn-face cues, which is what fixed
the 2026-10-03 distribution (65 of 109 tags had collapsed onto the two
full-blush faces when the rubrics named situations instead of looks) — and
cuts the rest. These tests hold the line: the block stays inside a budget,
every name stays taggable, and every description still says what the face
shows, not just how it feels.
"""

from __future__ import annotations

from harness.faces import FACES, FACE_INSTRUCTION, NAMES

#: 1975 chars before the 2026-10-18 trim, 1450 after; the ceiling leaves a
#: little room for a new face without reopening the door to prose.
BUDGET = 1500

#: A drawn-face cue: at least one of these has to appear in the description.
LOOK_CUES = ("eye", "brow", "mouth", "smile", "lip", "cheek", "blush",
             "face", "teeth")


def test_the_block_stays_inside_its_budget():
    assert len(FACE_INSTRUCTION) <= BUDGET, (
        f"the face block grew to {len(FACE_INSTRUCTION)} chars "
        f"(budget {BUDGET}): trim the prose, not the cues"
    )


def test_every_face_is_named_once_with_a_look_cue():
    assert len(FACES) == len(NAMES), "duplicate face name"
    for name, desc in FACES:
        line = f"- {name}: {desc}"
        assert line in FACE_INSTRUCTION, f"{name} is missing from the prompt"
        assert any(cue in desc for cue in LOOK_CUES), (
            f"{name} describes a feeling with no drawn-face cue: {desc!r}"
        )


def test_the_room_vocabulary_survives_the_trim():
    for room in ("bedroom", "bedroom_morning", "cafe", "night_city",
                 "city_day", "gym", "school", "office", "off"):
        assert room in FACE_INSTRUCTION, f"room {room} fell out of the prompt"
