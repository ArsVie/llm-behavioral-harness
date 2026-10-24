"""A character is a directory that outlives any run: card, faces, sprites, backgrounds.

P1 of the setup rehaul (docs/plans/setup-rehaul-2026-10-20.md): the record
exists and is read, with no visible change for a run that selects nothing. The
card is the persona source; sprite rows are arbitrary named sets.
"""

from __future__ import annotations

import importlib
import json
import threading
import urllib.error
import urllib.request

import pytest

from harness import character as ch
from harness.cards import CARD_ENV, load_card, render_core
from harness.character import (
    CHARACTER_ENV,
    CHARACTERS_DIR_ENV,
    CharacterError,
    active_character,
    init_character,
    list_characters,
    load_character,
    load_faces,
    main,
)
from harness.persona_file import PERSONA_FILE_ENV, load_authored_core

PERSONA = """---
title: test
---
# Lily

Lily is a sharp, teasing student who pretends not to care.

## Habits

She lifts in the evening and keeps a sketchbook.
"""


def _sprite_set(path, name="krea-v4s1"):
    target = path / name
    target.mkdir(parents=True)
    (target / "manifest.json").write_text('{"files": {"smug": "smug.png"}}', encoding="utf-8")
    (target / "smug.png").write_bytes(b"\x89PNG smug")
    return target


def _scenes(path):
    target = path / "scenes"
    target.mkdir(parents=True)
    (target / "office.png").write_bytes(b"\x89PNG office")
    (target / "gym.png").write_bytes(b"\x89PNG gym")
    manifest = target / "manifest.json"
    manifest.write_text(json.dumps({"scenes": {"office": "office.png", "gym": "gym.png"}}),
                        encoding="utf-8")
    return manifest


@pytest.fixture()
def lily(tmp_path):
    """A character built the way the live Lily is: links to assets elsewhere."""
    assets = tmp_path / "amadeus"
    persona = tmp_path / "lily.md"
    persona.write_text(PERSONA, encoding="utf-8")
    pages = tmp_path / "backdrops"
    pages.mkdir()
    (pages / "rain.jpg").write_bytes(b"jpg rain")
    root = tmp_path / "characters"
    found = init_character(
        "lily", root=root, persona_file=persona, name="Lily",
        sprite_dirs=[_sprite_set(assets), _sprite_set(assets, "lily-live")],
        scenes_manifest=_scenes(assets), page_dir=pages,
    )
    return found, root, persona


# ------------------------------------------------------------------ the record
def test_a_card_built_from_the_persona_file_renders_the_same_core(lily):
    found, _, persona = lily
    rendered = render_core(load_card(found.persona)).core
    assert rendered == load_authored_core(persona)
    assert render_core(load_card(found.persona), user_ref="Ars").core == rendered
    assert found.name == "Lily"


def test_parity_is_reported_not_assumed(tmp_path):
    spaced = tmp_path / "spaced.md"
    spaced.write_text("Mia is  quiet.", encoding="utf-8")
    plain = tmp_path / "plain.md"
    plain.write_text("Mia is quiet.", encoding="utf-8")
    a = init_character("a", root=tmp_path / "c", persona_file=spaced, name="Mia")
    b = init_character("b", root=tmp_path / "c", persona_file=plain, name="Mia")
    assert "differs" in ch.persona_parity(a, spaced)
    assert "byte for byte" in ch.persona_parity(b, plain)


def test_init_links_the_drawings_and_lists_every_asset(lily):
    found, root, _ = lily
    assert (root / "lily" / "sprites" / "krea-v4s1").is_symlink()
    assert [s.name for s in found.sprite_sets] == ["krea-v4s1", "lily-live"]
    assert found.default_set == "krea-v4s1"
    assert {(b.name, b.kind) for b in found.backgrounds} == {
        ("office", "scene"), ("gym", "scene"), ("rain", "page")}
    assert found.default_backgrounds == {"scene": "office"}
    assert found.background("office").file.read_bytes() == b"\x89PNG office"


def test_init_writes_the_builtin_faces_verbatim(lily):
    from harness.faces import BUILTIN_FACES

    found, _, _ = lily
    assert load_faces(found.faces_file) == BUILTIN_FACES


def test_init_refuses_to_overwrite_a_character(lily):
    _, root, persona = lily
    with pytest.raises(CharacterError, match="already exists"):
        init_character("lily", root=root, persona_file=persona, name="Lily")


def test_init_needs_a_persona_source_and_a_name(tmp_path):
    with pytest.raises(CharacterError, match="a card or a persona"):
        init_character("x", root=tmp_path)
    persona = tmp_path / "p.md"
    persona.write_text("She is.", encoding="utf-8")
    with pytest.raises(CharacterError, match="her name"):
        init_character("y", root=tmp_path, persona_file=persona)


def test_init_takes_a_card_as_is(tmp_path):
    card = tmp_path / "aiko.json"
    card.write_text('{"name": "Aiko", "description": "{{char}} is a barista."}',
                    encoding="utf-8")
    found = init_character("aiko", root=tmp_path / "c", card=card, builtin_faces=False)
    assert found.name == "Aiko" and found.faces_file is None
    assert (tmp_path / "c" / "aiko" / "card.json").read_bytes() == card.read_bytes()


def _manifest(root, slug="mia", **fields):
    base = root / slug
    base.mkdir(parents=True, exist_ok=True)
    (base / "card.json").write_text('{"name": "Mia", "description": "Mia is."}',
                                    encoding="utf-8")
    (base / "character.json").write_text(json.dumps({"format": 1, **fields}),
                                         encoding="utf-8")
    return base


def test_sprite_rows_are_arbitrary_named_sets(tmp_path):
    _manifest(tmp_path, sprites={"default": "winter-coat", "sets": [
        {"name": "base"},
        {"name": "winter-coat", "of": "base", "label": "Winter coat"},
        {"name": "halloween.2026", "dir": "packs/halloween"},
    ]})
    found = load_character("mia", root=tmp_path)
    assert found.default_set == "winter-coat"
    assert found.sprite_set("winter-coat").of == "base"
    assert found.sprite_set("base").dir == tmp_path / "mia" / "sprites" / "base"
    assert found.sprite_set("halloween.2026").dir == tmp_path / "mia" / "packs" / "halloween"


def test_rows_that_name_an_outfit_and_a_pose_are_her_wardrobe(tmp_path, monkeypatch):
    from harness import faces

    _manifest(tmp_path, sprites={"sets": [
        {"name": "live", "outfit": "uniform", "pose": "arms_crossed"},
        {"name": "night", "outfit": "pajamas", "pose": "hands_back"},
        {"name": "night-chest", "outfit": "pajamas", "pose": "hand_chest"},
        {"name": "sketch"},
    ]}, backgrounds=[{"name": "gym", "kind": "scene", "file": "g.png"},
                     {"name": "home", "kind": "page", "file": "h.png"}])
    found = load_character("mia", root=tmp_path)
    assert found.wardrobe() == {"uniform": ("arms_crossed",), "pajamas": ("hands_back", "hand_chest")}
    assert found.scene_names() == ("gym",)
    monkeypatch.setenv(CHARACTERS_DIR_ENV, str(tmp_path))
    monkeypatch.setenv(CHARACTER_ENV, "mia")
    try:
        importlib.reload(faces)
        assert "`[bg:gym]` (gym; `[bg:off]` clears it)" in faces.FACE_INSTRUCTION
        assert ("`[outfit:pajamas]` and how you stand with `[pose:hand_chest]` "
                "(uniform: arms_crossed; pajamas: hands_back, hand_chest)") in faces.FACE_INSTRUCTION
    finally:
        monkeypatch.delenv(CHARACTER_ENV)
        importlib.reload(faces)


def test_one_look_reads_exactly_the_instruction_before_outfits():
    from harness import faces

    one = faces.face_instruction(faces.BUILTIN_FACES, faces.BUILTIN_SCENES, {"uniform": ("arms_crossed",)})
    assert one == faces.face_instruction(faces.BUILTIN_FACES, faces.BUILTIN_SCENES, {})
    assert "outfit" not in one


@pytest.mark.parametrize("fields, message", [
    ({"format": 2}, "format"),
    ({"persona": "../elsewhere.json"}, "leaves the character directory"),
    ({"persona": "/etc/card.json"}, "leaves the character directory"),
    ({"persona": "missing.json"}, "persona card"),
    ({"sprites": {"sets": [{"name": "a"}, {"name": "a"}]}}, "listed twice"),
    ({"sprites": {"sets": [{"name": "../a"}]}}, "sprite row name"),
    ({"sprites": {"default": "b", "sets": [{"name": "a"}]}}, "default sprite row"),
    ({"sprites": {"sets": [{"name": "a", "outfit": "Big Coat", "pose": "x"}]}}, "outfit"),
    ({"sprites": {"sets": [{"name": "a", "outfit": "coat"}]}}, "both outfit and pose"),
    ({"sprites": {"sets": [{"name": "a", "outfit": "coat", "pose": "x"},
                           {"name": "b", "outfit": "coat", "pose": "x"}]}}, "two sprite rows"),
    ({"backgrounds": [{"name": "x", "kind": "wall", "file": "x.png"}]}, "kind"),
    ({"backgrounds": [{"name": "x", "kind": "scene", "file": "x.png"},
                      {"name": "x", "kind": "scene", "file": "y.png"}]}, "listed twice"),
    ({"backgrounds": [{"name": "x", "kind": "scene", "file": "x.png"}],
      "default_backgrounds": {"page": "x"}}, "default page background"),
])
def test_a_broken_manifest_names_its_fault(tmp_path, fields, message):
    _manifest(tmp_path, **fields)
    with pytest.raises(CharacterError, match=message):
        load_character("mia", root=tmp_path)


def test_a_slug_is_never_a_path(tmp_path):
    for slug in ("../lily", "Lily", "", "a/b", ".hidden"):
        with pytest.raises(CharacterError, match="not a character slug"):
            load_character(slug, root=tmp_path)


def test_a_missing_or_unreadable_manifest_is_an_error(tmp_path):
    with pytest.raises(CharacterError, match="cannot read"):
        load_character("ghost", root=tmp_path)
    (tmp_path / "list").mkdir()
    (tmp_path / "list" / "character.json").write_text("[]", encoding="utf-8")
    with pytest.raises(CharacterError, match="not a JSON object"):
        load_character("list", root=tmp_path)


@pytest.mark.parametrize("payload, message", [
    ("not json", "cannot read"),
    ('{"faces": []}', "no faces list"),
    ('{"faces": [{"name": "big smile", "description": "x"}]}', "not a face name"),
    ('{"faces": [{"name": "smug", "description": " "}]}', "no description"),
    ('{"faces": [{"name": "smug", "description": "a"}, {"name": "smug", "description": "b"}]}',
     "listed twice"),
])
def test_a_broken_faces_file_names_its_fault(tmp_path, payload, message):
    path = tmp_path / "faces.json"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(CharacterError, match=message):
        load_faces(path)


def test_list_reports_broken_characters_beside_the_good_ones(lily):
    _, root, _ = lily
    (root / "broken").mkdir()
    (root / "broken" / "character.json").write_text('{"format": 9}', encoding="utf-8")
    (root / "not-a-character").mkdir()
    found, errors = list_characters(root)
    assert [c.slug for c in found] == ["lily"]
    assert len(errors) == 1 and "broken" in errors[0]
    assert list_characters(root / "nowhere") == ([], [])


# ------------------------------------------------------------------ selection
def test_nothing_selected_changes_nothing(monkeypatch):
    monkeypatch.delenv(CHARACTER_ENV, raising=False)
    assert active_character() is None
    assert ch.active_faces() is None


def test_a_broken_selection_logs_and_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv(CHARACTERS_DIR_ENV, str(tmp_path))
    monkeypatch.setenv(CHARACTER_ENV, "ghost")
    lines = []
    assert active_character(logger=lines.append) is None
    assert "ghost" in lines[0] and "persona settings" in lines[0]


def test_the_selected_card_wins_over_the_persona_settings(lily, tmp_path, monkeypatch):
    from harness.bootstrap import ensure_companion_initialized
    from harness.domain import UserProfile
    from tests.helpers.store import make_store

    _, root, persona = lily
    other = tmp_path / "other.md"
    other.write_text("Somebody else entirely.", encoding="utf-8")
    monkeypatch.setenv(PERSONA_FILE_ENV, str(other))
    monkeypatch.setenv(CARD_ENV, str(other))
    monkeypatch.setenv(CHARACTERS_DIR_ENV, str(root))
    monkeypatch.setenv(CHARACTER_ENV, "lily")
    store = make_store(tmp_path, "character.db")
    try:
        boot = ensure_companion_initialized(
            store, seed=8001, user=UserProfile(name="Ars", interests=("mathematics",)), day=0)
        assert boot.persona.core == load_authored_core(persona)
    finally:
        store.close()


def test_a_character_faces_file_replaces_the_vocabulary(tmp_path, monkeypatch):
    from harness import faces

    base = _manifest(tmp_path, faces="faces.json")
    (base / "faces.json").write_text(json.dumps({"faces": [
        {"name": "grin", "description": "all teeth"},
        {"name": "smug", "description": "half-lidded"}]}), encoding="utf-8")
    monkeypatch.setenv(CHARACTERS_DIR_ENV, str(tmp_path))
    monkeypatch.setenv(CHARACTER_ENV, "mia")
    try:
        importlib.reload(faces)
        assert faces.FACES == (("grin", "all teeth"), ("smug", "half-lidded"))
        assert faces.NAMES == {"grin", "smug"}
        assert "- grin: all teeth" in faces.FACE_INSTRUCTION
        assert "- neutral:" not in faces.FACE_INSTRUCTION
    finally:
        monkeypatch.delenv(CHARACTER_ENV)
        importlib.reload(faces)
    assert faces.FACES == faces.BUILTIN_FACES


def test_a_broken_faces_file_keeps_the_builtins(tmp_path, monkeypatch, capsys):
    base = _manifest(tmp_path, faces="faces.json")
    (base / "faces.json").write_text("{", encoding="utf-8")
    monkeypatch.setenv(CHARACTERS_DIR_ENV, str(tmp_path))
    monkeypatch.setenv(CHARACTER_ENV, "mia")
    assert ch.active_faces() is None
    assert "built-in faces" in capsys.readouterr().err


def test_the_live_name_comes_from_the_card_when_unset(lily, tmp_path, monkeypatch):
    from experiments import live_companion

    _, root, _ = lily
    monkeypatch.delenv(live_companion.COMPANION_NAME_ENV, raising=False)
    monkeypatch.setenv(CHARACTERS_DIR_ENV, str(root))
    monkeypatch.setenv(CHARACTER_ENV, "lily")
    renamed = []
    monkeypatch.setattr(live_companion, "ensure_companion_initialized", lambda *a, **k: None)
    monkeypatch.setattr(live_companion, "rename_companion", lambda _s, n: renamed.append(n))
    monkeypatch.setattr(live_companion, "owner_profile", lambda: None)
    live_companion.bootstrap(object(), seed=1, client=None)
    assert renamed == ["Lily"]


# ------------------------------------------------------------------ CLI
def test_the_cli_inits_lists_and_shows(tmp_path, capsys):
    persona = tmp_path / "p.md"
    persona.write_text("Nia is quiet.", encoding="utf-8")
    root = tmp_path / "chars"
    assert main(["--root", str(root), "init", "nia", "--persona-file", str(persona),
                 "--name", "Nia", "--sprites", str(_sprite_set(tmp_path / "a"))]) == 0
    out = capsys.readouterr().out
    assert "nia: Nia" in out and "byte for byte" in out
    assert main(["--root", str(root), "list"]) == 0
    assert "sprite * krea-v4s1" in capsys.readouterr().out
    assert main(["--root", str(root), "show", "nia"]) == 0
    assert main(["--root", str(root), "show", "ghost"]) == 2
    assert "error:" in capsys.readouterr().err
    (root / "bad").mkdir()
    (root / "bad" / "character.json").write_text("{}", encoding="utf-8")
    assert main(["--root", str(root), "list"]) == 1


# ------------------------------------------------------------------ serving
@pytest.fixture()
def app(lily, tmp_path, monkeypatch):
    from observability import server as server_mod

    from observability import run_setup

    _, root, _ = lily
    monkeypatch.setenv(CHARACTERS_DIR_ENV, str(root))
    monkeypatch.setenv(CHARACTER_ENV, "lily")
    monkeypatch.setattr(run_setup, "LAUNCHER", tmp_path / "live_test.sh")
    monkeypatch.setattr(run_setup, "_user_manager", lambda: None)
    runs = tmp_path / "runs"
    runs.mkdir()
    app = server_mod.serve(host="127.0.0.1", port=0, root=runs, context_window=1000,
                           announce=False)
    thread = threading.Thread(target=app.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{app.server_address[1]}"
    finally:
        app.shutdown()
        app.server_close()
        thread.join(timeout=5)


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _post(url, body, headers=None):
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def test_the_app_lists_and_details_characters(app):
    status, body = _get(f"{app}/api/setup/characters")
    listing = json.loads(body)
    assert status == 200 and listing["active"] == "lily"
    assert listing["characters"][0]["sprite_sets"] == ["krea-v4s1", "lily-live"]
    status, body = _get(f"{app}/api/setup/character?slug=lily")
    detail = json.loads(body)
    assert status == 200 and detail["name"] == "Lily" and detail["active"]
    assert detail["sprite_sets"][0]["url"] == "/characters/lily/sprites/krea-v4s1/"
    assert detail["sprite_sets"][0]["present"]
    assert {b["name"]: b["url"] for b in detail["backgrounds"]}["office"] == \
        "/characters/lily/backgrounds/office"
    assert len(detail["faces"]) == 19
    assert detail["persona"]["core"].startswith("Lily is a sharp, teasing student")
    assert {f["field"] for f in detail["persona"]["fields"] if f["used"]} == {"description"}
    status, _ = _get(f"{app}/api/setup/character?slug=../lily")
    assert status == 404


def test_the_app_serves_a_characters_assets_through_the_registry(app):
    assert _get(f"{app}/characters/lily/sprites/krea-v4s1/smug.png") == (200, b"\x89PNG smug")
    assert _get(f"{app}/characters/lily/sprites/lily-live/manifest.json")[0] == 200
    assert _get(f"{app}/characters/lily/backgrounds/office") == (200, b"\x89PNG office")
    assert _get(f"{app}/characters/lily/backgrounds/rain") == (200, b"jpg rain")
    for path in ("/characters/ghost/sprites/krea-v4s1/smug.png",
                 "/characters/lily/sprites/nope/smug.png",
                 "/characters/lily/sprites/krea-v4s1/",
                 "/characters/lily/sprites/krea-v4s1/%2e%2e/%2e%2e/lily.md",
                 "/characters/lily/backgrounds/nope",
                 "/characters/lily/card.json"):
        assert _get(f"{app}{path}")[0] == 404, path


# ------------------------------------------------------------------ writes
def test_the_setup_page_creates_and_edits_a_character(app, tmp_path):
    import base64

    status, made = _post(f"{app}/api/setup/character/create",
                         {"slug": "mia", "name": "Mia", "mode": "text", "text": "Mia is calm."})
    assert status == 200 and made == {"slug": "mia", "name": "Mia"}
    assert _post(f"{app}/api/setup/character/card",
                 {"slug": "mia", "fields": {"personality": "dry humour"}})[0] == 200
    detail = json.loads(_get(f"{app}/api/setup/character?slug=mia")[1])
    assert detail["persona"]["core"] == "Mia is calm.\n\ndry humour"
    # An edit that would leave her unreadable is refused and nothing changes.
    status, out = _post(f"{app}/api/setup/character/card",
                        {"slug": "mia", "fields": {"name": " "}})
    assert status == 400 and json.loads(_get(f"{app}/api/setup/character?slug=mia")[1])["name"] == "Mia"

    sprites = _sprite_set(tmp_path / "art", "mia-v1")
    assert _post(f"{app}/api/setup/character/sprites",
                 {"slug": "mia", "action": "add", "source": str(sprites),
                  "outfit": "uniform", "pose": "standing"})[1]["default_set"] == "mia-v1"
    assert _get(f"{app}/characters/mia/sprites/mia-v1/smug.png") == (200, b"\x89PNG smug")
    image = base64.b64encode(b"\x89PNG roof").decode()
    for name in ("Roof", "roof"):  # a scene is named the way she tags it
        status, out = _post(f"{app}/api/setup/character/backgrounds",
                            {"slug": "mia", "action": "add", "kind": "scene", "name": name,
                             "file_name": "r.png", "image": image})
    assert status == 200 and out["backgrounds"] == ["roof"]
    _post(f"{app}/api/setup/character/backgrounds",
          {"slug": "mia", "action": "default", "kind": "scene", "name": "roof"})
    assert load_character("mia").default_backgrounds == {"scene": "roof"}
    assert _get(f"{app}/characters/mia/backgrounds/roof") == (200, b"\x89PNG roof")
    _post(f"{app}/api/setup/character/sprites", {"slug": "mia", "action": "remove", "row": "mia-v1"})
    assert load_character("mia").sprite_sets == () and (sprites / "smug.png").is_file()
    assert _get(f"{app}/api/setup/card?slug=mia")[1].startswith(b"{")

    # Another site's page cannot write, and neither can a form post.
    assert _post(f"{app}/api/setup/character/create", {"slug": "x", "mode": "text"},
                 {"Origin": "https://evil.example"})[0] == 403
    form = urllib.request.Request(f"{app}/api/setup/run/stop", data=b"{}", method="POST",
                                  headers={"Content-Type": "text/plain"})
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(form, timeout=10)
    assert refused.value.code == 415


LAUNCHER = """#!/usr/bin/env bash
set -euo pipefail
export LILY_OWNER_NAME="${{LILY_OWNER_NAME:-Ars}}"
export HARNESS_DEBOUNCE="${{HARNESS_DEBOUNCE:-1}}"   # bursts -> one reply
# the stand-in bot: a process whose command line names live_companion and its --db
exec {python} -c "import time; time.sleep(120)" live_companion \\
  --db {db} --seed 8003 \\
  --day-planner --enable-commands
"""


def test_the_run_tab_saves_starts_stops_and_resets(app, tmp_path):
    import sys

    from observability import run_setup

    db = tmp_path / "runs" / "live" / "companion.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"old run")
    (db.parent / "service.log").write_text("old log", encoding="utf-8")
    script = run_setup.LAUNCHER
    script.write_text(LAUNCHER.format(python=sys.executable, db=db), encoding="utf-8")
    script.chmod(0o755)

    status, saved = _post(f"{app}/api/setup/run/save",
                          {"settings": {"HARNESS_DEBOUNCE": "0", "HARNESS_CHARACTER": "lily"},
                           "flags": {"day-planner": False}})
    assert status == 200
    text = script.read_text(encoding="utf-8")
    assert 'HARNESS_DEBOUNCE:-0}"   # bursts -> one reply' in text
    assert 'export HARNESS_CHARACTER="${HARNESS_CHARACTER:-lily}"' in text
    assert saved["flags"] == ["enable-commands"] and saved["options"]["seed"] == "8003"
    assert "# the stand-in bot" in text
    assert _post(f"{app}/api/setup/run/save", {"settings": {"X": "$(reboot)"}})[0] == 400

    try:
        status, started = _post(f"{app}/api/setup/run/start", {})
        assert status == 200 and started["pid"], started
        assert _post(f"{app}/api/setup/run/start", {})[0] == 409
        status, out = _post(f"{app}/api/setup/run/reset",
                            {"character": "lily", "seed": 8004, "keep_onboarding": False})
        assert status == 200 and out["pid"] != started["pid"]
        archive = db.parent / "archive"
        moved = next(archive.iterdir())
        assert (moved / "companion.db").read_bytes() == b"old run"
        assert (moved / "service.log").read_text(encoding="utf-8") == "old log"
        assert run_setup.launcher_settings()["options"]["seed"] == "8004"
        assert _post(f"{app}/api/setup/run/reset",
                     {"character": "ghost", "seed": 1, "keep_onboarding": False})[0] == 400
    finally:
        _post(f"{app}/api/setup/run/stop", {})
    assert run_setup._pid(db) is None
