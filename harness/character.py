"""A character as a directory: who she is and what she looks like, across runs.

A run owns its database, seed and channel; a character owns what stays true
when the run is reset, rewound or started a second time. So the record lives
outside any run DB, one directory per character under ``HARNESS_CHARACTERS_DIR``
(default ``~/.hermes/characters``)::

    <slug>/
      character.json   # the manifest: persona, faces, sprite rows, backgrounds
      card.json        # the persona source, a character card (harness.cards)
      faces.json       # the face vocabulary; absent -> harness.faces built-ins
      sprites/<name>/  # one sprite set per row: manifest.json + frames
      backgrounds/     # scene and page images, listed in the manifest

The card is the persona source (owner ruling 2026-10-24): her name and the
authored core both come from it, rendered by ``harness.cards``. Sprite sets
are arbitrary named rows, every one pickable; ``of`` names the set a row varies
and only groups them. Voice, provider, generation and scene naming are not part
of the record yet (open owner questions, docs/plans/setup-rehaul-2026-10-20.md).

Config: ``HARNESS_CHARACTER`` selects one by slug. Unset changes nothing: the
persona comes from ``HARNESS_PERSONA_CARD`` / ``HARNESS_PERSONA_FILE`` as before.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness.cards import CardError, load_card

#: Config key selecting the character by slug.
CHARACTER_ENV = "HARNESS_CHARACTER"

#: Config key for the directory that holds every character.
CHARACTERS_DIR_ENV = "HARNESS_CHARACTERS_DIR"

#: Where characters live when ``HARNESS_CHARACTERS_DIR`` is unset.
DEFAULT_CHARACTERS_DIR = Path.home() / ".hermes" / "characters"

#: The manifest's file name and the format version this module reads.
MANIFEST = "character.json"
FORMAT = 1

#: Background kinds: ``scene`` is what ``[bg:name]`` tags and the default room
#: resolve against; ``page`` is the backdrop behind the away stage.
BACKGROUND_KINDS = ("scene", "page")

#: A slug is a directory name and a URL segment, so it is kept boring.
_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

#: A sprite row or background name: also a URL segment.
_ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

#: A face name, as ``harness.faces`` reads it out of a ``[name]`` tag.
_FACE_NAME = re.compile(r"^[A-Za-z]+$")

#: An outfit or pose name, as ``harness.faces`` reads it out of an
#: ``[outfit:name]`` / ``[pose:name]`` tag (lower case: the tag is lowered).
_LOOK_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class CharacterError(ValueError):
    """The character directory or one of its files cannot be read."""


@dataclass(frozen=True)
class SpriteSet:
    """One pickable sprite row: a directory holding a ``manifest.json``."""

    name: str
    dir: Path
    of: str | None = None
    label: str = ""
    #: What she wears and how she stands in this row; a row with both is
    #: one she can switch to with ``[outfit:...]`` / ``[pose:...]``.
    outfit: str | None = None
    pose: str | None = None


@dataclass(frozen=True)
class Background:
    """One background image and the kind of place it is."""

    name: str
    file: Path
    kind: str


@dataclass(frozen=True)
class Character:
    """A loaded character record. Paths are absolute, not yet resolved."""

    slug: str
    name: str
    root: Path
    persona: Path
    faces_file: Path | None
    sprite_sets: tuple[SpriteSet, ...] = ()
    default_set: str | None = None
    backgrounds: tuple[Background, ...] = ()
    default_backgrounds: Mapping[str, str] = field(default_factory=dict)

    def sprite_set(self, name: str) -> SpriteSet | None:
        return next((s for s in self.sprite_sets if s.name == name), None)

    def background(self, name: str) -> Background | None:
        return next((b for b in self.backgrounds if b.name == name), None)

    def scene_names(self) -> tuple[str, ...]:
        """The ``[bg:name]`` names, in record order."""
        return tuple(b.name for b in self.backgrounds if b.kind == "scene")

    def wardrobe(self) -> dict[str, tuple[str, ...]]:
        """Outfit -> its poses, in record order, from the rows that name both."""
        out: dict[str, list[str]] = {}
        for row in self.sprite_sets:
            if row.outfit and row.pose:
                out.setdefault(row.outfit, []).append(row.pose)
        return {outfit: tuple(poses) for outfit, poses in out.items()}



def characters_dir() -> Path:
    """The configured characters directory."""
    raw = (os.environ.get(CHARACTERS_DIR_ENV) or "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_CHARACTERS_DIR


def valid_slug(slug: str) -> bool:
    return bool(_SLUG.match(slug or ""))


def _inside(root: Path, rel: Any, what: str) -> Path:
    """``root / rel`` for a relative path that stays lexically inside ``root``.

    Symlinks are allowed to point anywhere (the drawings stay in the amadeus
    tree); what is refused is a manifest entry that climbs out with ``..`` or
    names an absolute path.
    """
    if not isinstance(rel, str) or not rel.strip():
        raise CharacterError(f"{what}: expected a relative path, got {rel!r}")
    path = Path(rel)
    if path.is_absolute() or ".." in path.parts:
        raise CharacterError(f"{what}: {rel!r} leaves the character directory")
    return root / path


def load_faces(path: Path) -> tuple[tuple[str, str], ...]:
    """A ``faces.json`` as ``(name, description)`` pairs, in file order."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CharacterError(f"faces: cannot read {path} ({exc})") from exc
    rows = raw.get("faces") if isinstance(raw, Mapping) else None
    if not isinstance(rows, list) or not rows:
        raise CharacterError(f"faces: {path} has no faces list")
    faces: list[tuple[str, str]] = []
    for row in rows:
        name = row.get("name") if isinstance(row, Mapping) else None
        desc = row.get("description") if isinstance(row, Mapping) else None
        if not isinstance(name, str) or not _FACE_NAME.match(name):
            raise CharacterError(f"faces: {name!r} is not a face name (letters only)")
        if not isinstance(desc, str) or not desc.strip():
            raise CharacterError(f"faces: {name} has no description")
        if any(name == seen for seen, _ in faces):
            raise CharacterError(f"faces: {name} is listed twice")
        faces.append((name, desc.strip()))
    return tuple(faces)


def load_character(slug: str, *, root: Path | None = None) -> Character:
    """Read ``<root>/<slug>/character.json``. Raises :class:`CharacterError`."""
    if not valid_slug(slug):
        raise CharacterError(f"{slug!r} is not a character slug")
    base = (root if root is not None else characters_dir()) / slug
    try:
        manifest = json.loads((base / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CharacterError(f"{slug}: cannot read {base / MANIFEST} ({exc})") from exc
    if not isinstance(manifest, Mapping):
        raise CharacterError(f"{slug}: {MANIFEST} is not a JSON object")
    if manifest.get("format") != FORMAT:
        raise CharacterError(f"{slug}: format {manifest.get('format')!r}, expected {FORMAT}")

    persona = _inside(base, manifest.get("persona", "card.json"), f"{slug} persona")
    try:
        name = load_card(persona).name
    except CardError as exc:
        raise CharacterError(f"{slug}: persona card: {exc}") from exc

    faces_rel = manifest.get("faces")
    faces_file = _inside(base, faces_rel, f"{slug} faces") if faces_rel else None

    sprites = manifest.get("sprites") or {}
    sets: list[SpriteSet] = []
    for row in sprites.get("sets") or []:
        set_name = row.get("name") if isinstance(row, Mapping) else None
        if not isinstance(set_name, str) or not _ASSET_NAME.match(set_name):
            raise CharacterError(f"{slug}: sprite row name {set_name!r}")
        if any(s.name == set_name for s in sets):
            raise CharacterError(f"{slug}: sprite row {set_name} is listed twice")
        look = {}
        for key in ("outfit", "pose"):
            value = row.get(key)
            if value is not None and not (isinstance(value, str) and _LOOK_NAME.match(value)):
                raise CharacterError(f"{slug}: sprite row {set_name} {key} {value!r}")
            look[key] = value
        if bool(look["outfit"]) != bool(look["pose"]):
            raise CharacterError(f"{slug}: sprite row {set_name} needs both outfit and pose")
        if look["outfit"] and any((s.outfit, s.pose) == (look["outfit"], look["pose"]) for s in sets):
            raise CharacterError(f"{slug}: two sprite rows are {look['outfit']}/{look['pose']}")
        sets.append(SpriteSet(
            name=set_name,
            dir=_inside(base, row.get("dir", f"sprites/{set_name}"), f"{slug} sprites"),
            of=row.get("of") or None,
            label=str(row.get("label") or ""),
            **look,
        ))
    default_set = sprites.get("default") or (sets[0].name if sets else None)
    if default_set is not None and not any(s.name == default_set for s in sets):
        raise CharacterError(f"{slug}: default sprite row {default_set!r} is not listed")

    backgrounds: list[Background] = []
    for row in manifest.get("backgrounds") or []:
        bg_name = row.get("name") if isinstance(row, Mapping) else None
        kind = row.get("kind") if isinstance(row, Mapping) else None
        if not isinstance(bg_name, str) or not _ASSET_NAME.match(bg_name):
            raise CharacterError(f"{slug}: background name {bg_name!r}")
        if kind not in BACKGROUND_KINDS:
            raise CharacterError(f"{slug}: background {bg_name} has kind {kind!r}")
        if any(b.name == bg_name for b in backgrounds):
            raise CharacterError(f"{slug}: background {bg_name} is listed twice")
        backgrounds.append(Background(
            name=bg_name,
            file=_inside(base, row.get("file"), f"{slug} background {bg_name}"),
            kind=kind,
        ))
    defaults = dict(manifest.get("default_backgrounds") or {})
    for kind, bg_name in defaults.items():
        hit = next((b for b in backgrounds if b.name == bg_name), None)
        if kind not in BACKGROUND_KINDS or hit is None or hit.kind != kind:
            raise CharacterError(f"{slug}: default {kind} background {bg_name!r} is not listed")

    return Character(
        slug=slug, name=name, root=base, persona=persona, faces_file=faces_file,
        sprite_sets=tuple(sets), default_set=default_set,
        backgrounds=tuple(backgrounds), default_backgrounds=defaults,
    )


def list_characters(root: Path | None = None) -> tuple[list[Character], list[str]]:
    """Every readable character under ``root``, and one error line per broken one."""
    base = root if root is not None else characters_dir()
    found: list[Character] = []
    errors: list[str] = []
    if not base.is_dir():
        return found, errors
    for entry in sorted(base.iterdir()):
        if not (entry / MANIFEST).is_file():
            continue
        try:
            found.append(load_character(entry.name, root=base))
        except CharacterError as exc:
            errors.append(str(exc))
    return found, errors


def active_slug() -> str | None:
    """The configured slug, or None when no character is selected."""
    return (os.environ.get(CHARACTER_ENV) or "").strip() or None


def active_character(*, logger=None) -> Character | None:
    """The selected character, or None.

    Never raises: a selected-but-broken character logs and returns None, so
    the persona falls through to the card and file settings like a broken
    persona file does.
    """
    slug = active_slug()
    if slug is None:
        return None
    try:
        return load_character(slug)
    except CharacterError as exc:
        (logger or (lambda _msg: None))(f"character: {exc}; using the persona settings")
        return None


def active_faces() -> tuple[tuple[str, str], ...] | None:
    """The selected character's face vocabulary, or None for the built-ins."""
    character = active_character()
    if character is None or character.faces_file is None:
        return None
    try:
        return load_faces(character.faces_file)
    except CharacterError as exc:
        print(f"[character] {exc}; using the built-in faces", file=sys.stderr, flush=True)
        return None


def active_stage() -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]] | None:
    """The selected character's ``[bg:]`` scene names and wardrobe, or None
    when no character is selected (the built-in scene list then holds)."""
    character = active_character(
        logger=lambda msg: print(f"[character] {msg}", file=sys.stderr, flush=True))
    if character is None:
        return None
    return character.scene_names(), character.wardrobe()


# --------------------------------------------------------------------- CLI
def _link(target: Path, source: Path) -> None:
    """``target`` as a symlink to ``source``; an existing identical link is kept."""
    if target.is_symlink() and target.resolve() == source.resolve():
        return
    if target.exists() or target.is_symlink():
        raise CharacterError(f"{target} already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(source.resolve(), target_is_directory=source.is_dir())


def init_character(
    slug: str,
    *,
    root: Path,
    card: Path | None = None,
    persona_file: Path | None = None,
    name: str | None = None,
    sprite_dirs: list[Path] = (),
    default_set: str | None = None,
    scenes_manifest: Path | None = None,
    page_dir: Path | None = None,
    builtin_faces: bool = True,
) -> Character:
    """Write a character directory that links to existing assets, never copying them.

    The persona comes from ``card`` (copied as ``card.json``) or is built from
    ``persona_file`` as a card whose description is the file's cleaned core,
    which renders byte-identical to what the file gave before.
    """
    from harness.persona_file import clean_core

    if not valid_slug(slug):
        raise CharacterError(f"{slug!r} is not a character slug")
    base = root / slug
    if (base / MANIFEST).exists():
        raise CharacterError(f"{base / MANIFEST} already exists")
    base.mkdir(parents=True, exist_ok=True)

    if card is not None:
        payload = card.read_bytes() if card.suffix.lower() == ".json" else None
        if payload is None:
            parsed = load_card(card)  # a PNG card: keep its fields as JSON
            payload = json.dumps({"spec": "chara_card_v3", "spec_version": "3.0", "data": {
                "name": parsed.name, "description": parsed.description,
                "personality": parsed.personality, "scenario": parsed.scenario,
                "first_mes": parsed.first_mes, "mes_example": parsed.mes_example,
            }}, ensure_ascii=False, indent=2).encode("utf-8")
        (base / "card.json").write_bytes(payload)
    elif persona_file is not None:
        if not name:
            raise CharacterError("a persona file needs --name for the card")
        core = clean_core(persona_file.read_text(encoding="utf-8"))
        card_obj = {"spec": "chara_card_v3", "spec_version": "3.0",
                    "data": {"name": name, "description": core,
                             "creator_notes": f"Imported from {persona_file}."}}
        (base / "card.json").write_text(
            json.dumps(card_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        raise CharacterError("a character needs --card or --persona-file")

    manifest: dict[str, Any] = {"format": FORMAT, "persona": "card.json"}

    if builtin_faces:
        from harness.faces import BUILTIN_FACES

        faces = {"faces": [{"name": n, "description": d} for n, d in BUILTIN_FACES]}
        (base / "faces.json").write_text(
            json.dumps(faces, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        manifest["faces"] = "faces.json"

    sets = []
    for sprite_dir in sprite_dirs:
        if not (sprite_dir / "manifest.json").is_file():
            raise CharacterError(f"{sprite_dir} has no manifest.json")
        _link(base / "sprites" / sprite_dir.name, sprite_dir)
        sets.append({"name": sprite_dir.name, "dir": f"sprites/{sprite_dir.name}"})
    if sets:
        manifest["sprites"] = {"default": default_set or sets[0]["name"], "sets": sets}

    backgrounds: list[dict[str, str]] = []
    defaults: dict[str, str] = {}
    if scenes_manifest is not None:
        scenes = json.loads(scenes_manifest.read_text(encoding="utf-8")).get("scenes") or {}
        _link(base / "backgrounds" / "scene", scenes_manifest.parent)
        for scene, file_name in scenes.items():
            backgrounds.append({"name": scene, "kind": "scene",
                                "file": f"backgrounds/scene/{file_name}"})
        if "office" in scenes:  # the page's default room today (chat.js)
            defaults["scene"] = "office"
    if page_dir is not None and page_dir.is_dir():
        _link(base / "backgrounds" / "page", page_dir)
        for image in sorted(page_dir.iterdir()):
            if image.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                backgrounds.append({"name": image.stem, "kind": "page",
                                    "file": f"backgrounds/page/{image.name}"})
    if backgrounds:
        manifest["backgrounds"] = backgrounds
    if defaults:
        manifest["default_backgrounds"] = defaults

    (base / MANIFEST).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return load_character(slug, root=root)


def persona_parity(character: Character, persona_file: Path) -> str:
    """Whether the character's card renders the persona file's core byte for byte.

    The card renderer collapses runs of spaces, so a file that has them comes
    back different by whitespace; the report says so instead of assuming.
    """
    from harness.cards import render_core
    from harness.persona_file import load_authored_core

    before = load_authored_core(persona_file)
    after = render_core(load_card(character.persona)).core
    if before == after:
        return f"persona: the card renders {persona_file} byte for byte ({len(after)} chars)"
    return (f"persona: the card differs from {persona_file} "
            f"({len(before or '')} -> {len(after)} chars); check before switching")


def describe(character: Character) -> str:
    """A short human report of one character."""
    lines = [f"{character.slug}: {character.name}  ({character.root})",
             f"  persona  {character.persona.name}",
             f"  faces    {character.faces_file.name if character.faces_file else 'built-in'}"]
    for row in character.sprite_sets:
        mark = "*" if row.name == character.default_set else " "
        lines.append(f"  sprite {mark} {row.name}" + (f"  (of {row.of})" if row.of else ""))
    for kind in BACKGROUND_KINDS:
        names = [b.name for b in character.backgrounds if b.kind == kind]
        if names:
            lines.append(f"  {kind:<8} {', '.join(names)}"
                         f"  (default {character.default_backgrounds.get(kind, '-')})")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI: list, show or initialize characters."""
    parser = argparse.ArgumentParser(prog="python -m harness.character")
    parser.add_argument("--root", type=Path, default=None,
                        help=f"characters directory (default ${CHARACTERS_DIR_ENV} or {DEFAULT_CHARACTERS_DIR})")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    show = sub.add_parser("show")
    show.add_argument("slug")
    init = sub.add_parser("init", help="write a character that links to existing assets")
    init.add_argument("slug")
    source = init.add_mutually_exclusive_group(required=True)
    source.add_argument("--card", type=Path)
    source.add_argument("--persona-file", type=Path)
    init.add_argument("--name", help="her name, for a card built from a persona file")
    init.add_argument("--sprites", type=Path, action="append", default=[],
                      help="a sprite set directory (repeatable); linked, not copied")
    init.add_argument("--default-set")
    init.add_argument("--scenes-manifest", type=Path)
    init.add_argument("--page-backdrops", type=Path)
    init.add_argument("--no-faces", action="store_true",
                      help="no faces.json: the built-in vocabulary stays in force")
    args = parser.parse_args(argv)
    root = args.root if args.root is not None else characters_dir()
    try:
        if args.cmd == "list":
            found, errors = list_characters(root)
            for character in found:
                print(describe(character))
            for line in errors:
                print(f"broken: {line}", file=sys.stderr)
            return 1 if errors else 0
        if args.cmd == "show":
            print(describe(load_character(args.slug, root=root)))
            return 0
        character = init_character(
            args.slug, root=root, card=args.card, persona_file=args.persona_file,
            name=args.name, sprite_dirs=args.sprites, default_set=args.default_set,
            scenes_manifest=args.scenes_manifest, page_dir=args.page_backdrops,
            builtin_faces=not args.no_faces,
        )
        print(describe(character))
        if args.persona_file is not None:
            print(persona_parity(character, args.persona_file))
        return 0
    except (CharacterError, CardError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
