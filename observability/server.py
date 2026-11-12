"""The companion's web app: /chat, /debug and /setup.

- ``/debug`` (also ``/``): the observability dashboard, read-only JSON +
  Server-Sent Events.
- ``/chat``: the live conversation with her sprite and a call button.
- ``/setup``: her character record (card, sprite rows, backgrounds), the run
  (what the next start uses, start, stop, reset) and the owner commands
  (/status, /tz, /mute, ...).

Standard library only. Every read goes through ``observability.reader`` or
``observability.chat``, which open the database read-only; the run id in a
request is matched against the discovered run list, so no path from the URL
reaches the filesystem. Chat writes are forwarded to the bot's web channel
(``harness.channels.web``), which hands them to the runtime like any message.
Setup writes go to the character record (``harness.character``, every edit
validated before it is kept) and to the launcher (``observability.run_setup``);
they take JSON only and refuse another site's origin, so a page elsewhere in
the browser cannot post to them.
"""

from __future__ import annotations

import base64
import binascii
import json
import time
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from harness import character as characters
from harness.cards import CardError, load_card, render_core
from harness.channels import web
from observability import chat, demo, reader, run_setup, study, wire
from observability.calls import envelope_of
from observability.db import rows as db_rows

#: Seconds between SSE probes.
STREAM_INTERVAL_S: float = 1.5

#: One SSE response lives at most this long, then the page reconnects.
STREAM_MAX_S: float = 1800.0

#: Static assets served from the package directory.
STATIC_DIR: Path = Path(__file__).resolve().parent / "static"
_CONTENT_TYPES = {".html": "text/html; charset=utf-8",
                  ".css": "text/css; charset=utf-8",
                  ".js": "text/javascript; charset=utf-8",
                  ".svg": "image/svg+xml",
                  ".png": "image/png",
                  ".jpg": "image/jpeg",
                  ".jpeg": "image/jpeg",
                  ".ico": "image/x-icon",
                  ".json": "application/json; charset=utf-8",
                  ".webp": "image/webp"}

#: Page backdrops for /chat, picked on /setup: whatever images sit in this
#: folder. It is gitignored, so pictures he drops in stay off the repo.
BACKDROPS_DIR: Path = STATIC_DIR / "backdrops"
_BACKDROP_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")

#: Her sprites and the face player live in the amadeus tree; only these two
#: directories under it are served.
AMADEUS_DIR: Path = Path.home() / "amadeus"
_AMADEUS_SERVED = ("face", "sprites")

#: A character's assets are served under this prefix, resolved through the
#: character registry (``harness.character``): ``/characters/<slug>/sprites/
#: <row>/<file>`` and ``/characters/<slug>/backgrounds/<name>``. The legacy
#: amadeus paths above keep serving the same files.
CHARACTERS_PREFIX = "/characters/"

#: The pages, by path.
_PAGES = {"/": "index.html", "/debug": "index.html",
          "/chat": "chat.html", "/setup": "setup.html"}

#: POST routes forwarded to the bot's web channel.
_CHAT_WRITES = {"/api/chat/send": "/web/send", "/api/chat/command": "/web/command"}

#: A setup write's body at most: an uploaded card or background, base64.
SETUP_BODY_MAX = 48 * 1024 * 1024


#: What demo mode serves: the Debug page, its assets and the run read model.
_DEMO_PREFIXES = ("/static/", "/api/run", "/api/study/")


def _in_demo(path: str) -> bool:
    return path in ("/", "/debug") or path.startswith(_DEMO_PREFIXES)


class SetupError(ValueError):
    """A setup write the request itself got wrong (400)."""


class AppState:
    """Configuration shared by every request handler."""

    def __init__(self, root: Path, context_window: int, demo: bool = False) -> None:
        self.root = root
        self.context_window = context_window
        #: Demo mode: the Debug page alone, every response scrubbed
        #: (``observability.demo``).
        self.demo = demo

    def resolve_run(self, raw: str | None) -> reader.RunRef | None:
        """Map a request's ``id`` onto a discovered run, or None.

        The URL never names a file directly: only paths that a fresh scan
        returns are accepted, so no request can read outside the scan root.
        """
        if not raw:
            runs = reader.find_runs(self.root)
            return runs[0] if runs else None
        wanted = Path(raw).resolve()
        for ref in reader.find_runs(self.root):
            # Demo mode hands the page a run's label in place of its path.
            if ref.path.resolve() == wanted or (self.demo and ref.label == raw):
                return ref
        return None


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    """JSON/SSE/static endpoints; POST for the chat writes and the setup writes."""

    protocol_version = "HTTP/1.1"
    server_version = "harness-observability/1.0"

    @property
    def state(self) -> AppState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        """Quiet: the harness' own log is the record of interest.

        ``format``/``args`` are unused, required by the base class contract.
        """
        _ = (args, format)

    # -- plumbing ---------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: Any, status: int = 200) -> None:
        if self.state.demo:
            payload = demo.scrub(payload)
        self._send(status, _json_bytes(payload), "application/json; charset=utf-8")

    def _params(self) -> dict[str, str]:
        query = urllib.parse.urlparse(self.path).query
        return {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}

    def _int_param(self, params: dict[str, str], name: str, default: int) -> int:
        try:
            return int(params.get(name, default))
        except (TypeError, ValueError):
            return default

    # -- routes -----------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if self.state.demo and not _in_demo(path):
            self._send_json({"error": "not served in demo mode"}, status=404)
            return
        if path in _PAGES:
            self._send_static(_PAGES[path])
            return
        if path.startswith("/static/"):
            self._send_static(path[len("/static/"):])
            return
        if path.split("/")[1] in _AMADEUS_SERVED:
            self._send_amadeus(path.lstrip("/"))
            return
        if path.startswith(CHARACTERS_PREFIX):
            self._send_character_asset(path[len(CHARACTERS_PREFIX):])
            return
        if path == "/api/chat/history":
            self._chat_history(self._params())
            return
        if path.startswith("/api/chat/photo/"):
            target = chat.photo(path[len("/api/chat/photo/"):])
            if target is None:
                self._send_json({"error": "no such photo"}, status=404)
            else:
                self._send(200, target.read_bytes(), "image/jpeg")
            return
        if path == "/api/chat/state":
            self._send(*self._forward("GET", "/web/state"))
            return
        if path.startswith("/api/"):
            routes: dict[str, Callable[[dict[str, str]], None]] = {
                "/api/runs": self._runs,
                "/api/run": self._run,
                "/api/run/events": self._events,
                "/api/run/context": self._context,
                "/api/run/call": self._call,
                "/api/run/wire": self._wire_list,
                "/api/run/wire/file": self._wire_file,
                "/api/run/stream": self._stream,
                "/api/study/day": self._study_day,
                "/api/backdrops": self._backdrops,
                "/api/setup/characters": self._characters,
                "/api/setup/character": self._character,
                "/api/setup/run": self._setup_run,
                "/api/setup/card": self._card_export,
            }
            handler = routes.get(path)
            if handler is None:
                self._send_json({"error": f"unknown endpoint {path}"}, status=404)
                return
            try:
                handler(self._params())
            except BrokenPipeError:
                self.close_connection = True
            return
        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path.rstrip("/")
        if self.state.demo:
            self._send_json({"error": "not served in demo mode"}, status=404)
            return
        if path.startswith("/api/setup/"):
            self._setup_write(path)
            return
        target = _CHAT_WRITES.get(path)
        if target is None:
            self._send_json({"error": "not found"}, status=404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > (web.SEND_BODY_MAX if target == "/web/send" else web.BODY_MAX):
            self._send_json({"error": "too large"}, status=413)
            return
        body = self.rfile.read(length) if length > 0 else b"{}"
        self._send(*self._forward("POST", target, body))

    def _forward(self, method: str, target: str,
                 body: bytes | None = None) -> tuple[int, bytes, str]:
        status, data = chat.proxy(method, target, body, timeout=30.0)
        return status, data, "application/json; charset=utf-8"

    def _chat_history(self, params: dict[str, str]) -> None:
        path = chat.chat_db()
        if not path.is_file():
            self._send_json({"error": f"no chat database at {path}"}, status=404)
            return
        with reader.open_run(path) as conn:
            payload = chat.history(conn, reader.load_anchor(conn),
                                   after=self._int_param(params, "after", 0),
                                   after_event=self._int_param(params, "after_event", 0))
        self._send_json(payload)

    def _send_file(self, target: Path, roots: tuple[Path, ...]) -> None:
        """A file under one of ``roots``; anything resolving outside is a 404."""
        target = target.resolve()
        if not any(target.is_relative_to(root) for root in roots) or not target.is_file():
            self._send_json({"error": "no such asset"}, status=404)
            return
        self._send(200, target.read_bytes(),
                   _CONTENT_TYPES.get(target.suffix, "application/octet-stream"))

    def _send_amadeus(self, rel: str) -> None:
        root = AMADEUS_DIR.resolve()
        self._send_file(root / rel, tuple(root / d for d in _AMADEUS_SERVED))

    def _send_character_asset(self, rest: str) -> None:
        """A sprite frame or background of a registered character.

        The slug, the sprite row and the background name are looked up in the
        registry; only the file path inside one sprite row comes from the URL,
        and it must resolve inside that row's directory.
        """
        slug, _, rest = rest.partition("/")
        kind, _, rest = rest.partition("/")
        try:
            found = characters.load_character(slug)
        except characters.CharacterError:
            self._send_json({"error": "no such character"}, status=404)
            return
        if kind == "sprites":
            row_name, _, rel = rest.partition("/")
            row = found.sprite_set(row_name)
            if row is None or not rel:
                self._send_json({"error": "no such asset"}, status=404)
                return
            root = row.dir.resolve()
            self._send_file(root / rel, (root,))
            return
        if kind == "backgrounds":
            background = found.background(rest)
            if background is not None:
                target = background.file.resolve()
                self._send_file(target, (target.parent,))
                return
        self._send_json({"error": "no such asset"}, status=404)

    def _characters(self, params: dict[str, str]) -> None:
        """Every registered character, and the ones whose record is broken."""
        found, errors = characters.list_characters()
        active = self._active_slug()
        self._send_json({
            "root": str(characters.characters_dir()),
            "active": active,
            "characters": [{"slug": c.slug, "name": c.name, "active": c.slug == active,
                            "default_set": c.default_set,
                            "sprite_sets": [s.name for s in c.sprite_sets],
                            "backgrounds": len(c.backgrounds)} for c in found],
            "errors": errors,
        })

    def _character(self, params: dict[str, str]) -> None:
        """One character with every asset url resolved."""
        try:
            found = characters.load_character(params.get("slug", ""))
        except characters.CharacterError as exc:
            self._send_json({"error": str(exc)}, status=404)
            return
        base = f"{CHARACTERS_PREFIX}{found.slug}"
        faces = None
        if found.faces_file is not None:
            try:
                faces = [{"name": n, "description": d}
                         for n, d in characters.load_faces(found.faces_file)]
            except characters.CharacterError as exc:
                faces = {"error": str(exc)}
        try:
            card = load_card(found.persona)
            rendered = render_core(card)
            persona = {"file": found.persona.name, "core": rendered.core,
                       "card": {key: getattr(card, key) for key in characters.CARD_EDITABLE},
                       "fields": [{"field": n.field_name, "chars": n.chars, "used": n.used,
                                   "reason": n.reason} for n in rendered.notes]}
        except CardError as exc:
            persona = {"file": found.persona.name, "error": str(exc)}
        self._send_json({
            "slug": found.slug,
            "name": found.name,
            "active": found.slug == self._active_slug(),
            "persona": persona,
            "faces": faces,
            "default_set": found.default_set,
            "sprite_sets": [{"name": s.name, "of": s.of, "label": s.label,
                             "outfit": s.outfit, "pose": s.pose,
                             "url": f"{base}/sprites/{s.name}/",
                             "present": (s.dir / "manifest.json").is_file()}
                            for s in found.sprite_sets],
            "default_backgrounds": dict(found.default_backgrounds),
            "backgrounds": [{"name": b.name, "kind": b.kind,
                             "url": f"{base}/backgrounds/{b.name}",
                             "present": b.file.is_file()}
                            for b in found.backgrounds],
        })

    @staticmethod
    def _active_slug() -> str | None:
        """The character the next start uses: the launcher's, else this app's env."""
        return run_setup.launcher_value("HARNESS_CHARACTER") or characters.active_slug()

    def _card_export(self, params: dict[str, str]) -> None:
        """Her card as a download."""
        try:
            found = characters.load_character(params.get("slug", ""))
        except characters.CharacterError as exc:
            self._send_json({"error": str(exc)}, status=404)
            return
        body = found.persona.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", _CONTENT_TYPES.get(found.persona.suffix,
                                                           "application/octet-stream"))
        self.send_header("Content-Disposition",
                         f'attachment; filename="{found.slug}{found.persona.suffix}"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # -- setup writes -----------------------------------------------------
    def _same_origin(self) -> bool:
        """No ``Origin``, or one naming this server: a browser on another site
        always sends its own."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return urllib.parse.urlparse(origin).netloc == self.headers.get("Host", "")

    def _setup_write(self, path: str) -> None:
        routes: dict[str, Callable[[dict[str, Any]], Any]] = {
            "/api/setup/character/create": self._create_character,
            "/api/setup/character/card": self._edit_card,
            "/api/setup/character/card/import": self._import_card,
            "/api/setup/character/sprites": self._edit_sprites,
            "/api/setup/character/backgrounds": self._edit_backgrounds,
            "/api/setup/run/save": self._save_run,
            "/api/setup/run/start": self._start_run,
            "/api/setup/run/stop": self._stop_run,
            "/api/setup/run/reset": self._reset_run,
        }
        handler = routes.get(path)
        if handler is None:
            self._send_json({"error": f"unknown endpoint {path}"}, status=404)
            return
        if not self._same_origin():
            self._send_json({"error": "cross-origin write refused"}, status=403)
            return
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            self._send_json({"error": "send JSON"}, status=415)
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > SETUP_BODY_MAX:
            self._send_json({"error": "too large"}, status=413)
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise SetupError("the body is not a JSON object")
            self._send_json(handler(body))
        except (SetupError, ValueError, characters.CharacterError, CardError) as exc:
            self._send_json({"error": str(exc)}, status=400)
        except run_setup.RunControlError as exc:
            self._send_json({"error": str(exc)}, status=409)
        except OSError as exc:
            self._send_json({"error": str(exc)}, status=500)

    @staticmethod
    def _upload(body: dict[str, Any], key: str) -> bytes | None:
        raw = body.get(key)
        if raw in (None, ""):
            return None
        try:
            return base64.b64decode(str(raw), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise SetupError(f"{key} is not base64") from exc

    @staticmethod
    def _text(body: dict[str, Any], key: str) -> str:
        value = body.get(key)
        return value.strip() if isinstance(value, str) else ""

    def _create_character(self, body: dict[str, Any]) -> dict[str, Any]:
        slug, mode = self._text(body, "slug"), self._text(body, "mode")
        source = Path(self._text(body, "sprites")) if self._text(body, "sprites") else None
        if mode == "card":
            data = self._upload(body, "card")
            if data is None:
                raise SetupError("choose a card file")
            found = characters.create_from_upload(slug, card_name=self._text(body, "card_name"),
                                                  card_data=data, sprite_dir=source)
        elif mode == "text":
            found = characters.create_from_upload(slug, name=self._text(body, "name"),
                                                  persona_text=self._text(body, "text"),
                                                  sprite_dir=source)
        elif mode == "file":
            if not self._text(body, "file"):
                raise SetupError("name the persona file")
            found = characters.create_from_upload(slug, name=self._text(body, "name"),
                                                  persona_file=Path(self._text(body, "file")),
                                                  sprite_dir=source)
        else:
            raise SetupError(f"unknown persona source {mode!r}")
        return {"slug": found.slug, "name": found.name}

    def _edit_card(self, body: dict[str, Any]) -> dict[str, Any]:
        fields = body.get("fields")
        if not isinstance(fields, dict):
            raise SetupError("fields: expected an object")
        found = characters.edit_card(self._text(body, "slug"), fields)
        return {"slug": found.slug, "name": found.name}

    def _import_card(self, body: dict[str, Any]) -> dict[str, Any]:
        import tempfile

        data = self._upload(body, "card")
        if data is None:
            raise SetupError("choose a card file")
        suffix = Path(self._text(body, "card_name") or "card.json").suffix.lower() or ".json"
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / f"card{suffix}"
            card.write_bytes(data)
            found = characters.replace_card(self._text(body, "slug"), card)
        return {"slug": found.slug, "name": found.name}

    def _edit_sprites(self, body: dict[str, Any]) -> dict[str, Any]:
        slug, action, row = self._text(body, "slug"), self._text(body, "action"), self._text(body, "row")
        if action == "default":
            found = characters.set_default_set(slug, row)
        elif action == "add":
            if not self._text(body, "source"):
                raise SetupError("name the sprite set's directory")
            found = characters.add_sprite_set(
                slug, Path(self._text(body, "source")), name=row or None,
                outfit=self._text(body, "outfit") or None, pose=self._text(body, "pose") or None,
                of=self._text(body, "of") or None)
        elif action == "remove":
            found = characters.remove_sprite_set(slug, row)
        else:
            raise SetupError(f"unknown action {action!r}")
        return {"slug": found.slug, "default_set": found.default_set,
                "sprite_sets": [s.name for s in found.sprite_sets]}

    def _edit_backgrounds(self, body: dict[str, Any]) -> dict[str, Any]:
        slug, action = self._text(body, "slug"), self._text(body, "action")
        kind, name = self._text(body, "kind"), self._text(body, "name")
        if action == "default":
            found = characters.set_default_background(slug, kind, name or None)
        elif action == "add":
            data = self._upload(body, "image")
            if data is None:
                raise SetupError("choose an image")
            found = characters.add_background(slug, kind, name, data,
                                              Path(self._text(body, "file_name")).suffix)
        elif action == "remove":
            found = characters.remove_background(slug, name)
        else:
            raise SetupError(f"unknown action {action!r}")
        return {"slug": found.slug, "default_backgrounds": dict(found.default_backgrounds),
                "backgrounds": [b.name for b in found.backgrounds]}

    def _save_run(self, body: dict[str, Any]) -> dict[str, Any]:
        def mapping(key: str) -> dict[str, Any]:
            value = body.get(key) or {}
            if not isinstance(value, dict):
                raise SetupError(f"{key}: expected an object")
            return value

        flags = {k: bool(v) for k, v in mapping("flags").items()}
        return run_setup.save_launcher(settings={k: str(v) for k, v in mapping("settings").items()},
                                       flags=flags,
                                       options={k: str(v) for k, v in mapping("options").items()})

    def _start_run(self, body: dict[str, Any]) -> dict[str, Any]:
        stopped = run_setup.stop_run(self.state.root) if body.get("restart") else {}
        return {**stopped, **run_setup.start_run(self.state.root)}

    def _stop_run(self, body: dict[str, Any]) -> dict[str, Any]:
        _ = body
        return run_setup.stop_run(self.state.root)

    def _reset_run(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            seed = int(body.get("seed"))
        except (TypeError, ValueError) as exc:
            raise SetupError("seed: expected a whole number") from exc
        return run_setup.reset_run(self.state.root, character=self._text(body, "character"),
                                   seed=seed, keep_onboarding=bool(body.get("keep_onboarding")))

    def _setup_run(self, params: dict[str, str]) -> None:
        """The live launcher and its run."""
        self._send_json(run_setup.run_payload(self.state.root,
                                              context_window=self.state.context_window))

    def _send_static(self, name: str) -> None:
        self._send_file(STATIC_DIR / name, (STATIC_DIR,))

    def _run_or_404(self, params: dict[str, str]) -> reader.RunRef | None:
        ref = self.state.resolve_run(params.get("id"))
        if ref is None:
            self._send_json({"error": "no run matched that id"}, status=404)
        return ref

    def _backdrops(self, params: dict[str, str]) -> None:
        """The images in the backdrops folder, by name, with their urls."""
        found = sorted(p for p in BACKDROPS_DIR.glob("*")
                       if p.is_file() and p.suffix.lower() in _BACKDROP_SUFFIXES) \
            if BACKDROPS_DIR.is_dir() else []
        self._send_json({"backdrops": [{"name": p.stem, "url": f"/static/backdrops/{p.name}"}
                                       for p in found]})

    def _runs(self, params: dict[str, str]) -> None:
        self._send_json(reader.runs_payload(
            self.state.root,
            context_window=self.state.context_window,
            # A demo root holds copies no launcher points at.
            include_all=self.state.demo or params.get("all") == "1",
        ))

    def _run(self, params: dict[str, str]) -> None:
        ref = self._run_or_404(params)
        if ref is None:
            return
        call_id = params.get("call")
        self._send_json(reader.run_detail(
            ref,
            context_window=self.state.context_window,
            call_id=int(call_id) if call_id else None,
            limit=self._int_param(params, "limit", reader.DEFAULT_LIMIT),
        ))

    def _events(self, params: dict[str, str]) -> None:
        ref = self._run_or_404(params)
        if ref is None:
            return
        with reader.open_run(ref.path) as conn:
            payload = reader.events_payload(
                conn,
                reader.load_anchor(conn),
                after=self._int_param(params, "after", 0),
                limit=self._int_param(params, "limit", reader.DEFAULT_LIMIT),
            )
        self._send_json(payload)

    def _context(self, params: dict[str, str]) -> None:
        ref = self._run_or_404(params)
        if ref is None:
            return
        call_id = params.get("call")
        with reader.open_run(ref.path) as conn:
            payload = reader.context_payload(
                conn, reader.load_anchor(conn),
                call_id=int(call_id) if call_id else None,
                context_window=self.state.context_window,
                run_path=ref.path,
            )
        self._send_json(payload)

    def _call(self, params: dict[str, str]) -> None:
        ref = self._run_or_404(params)
        if ref is None:
            return
        with reader.open_run(ref.path) as conn:
            payload = reader.call_detail(
                conn, reader.load_anchor(conn), self._int_param(params, "call", 0),
                run_path=ref.path)
        if payload is None:
            self._send_json({"error": "no such call"}, status=404)
            return
        self._send_json(payload)

    def _study_day(self, params: dict[str, str]) -> None:
        """One day, as the calendar's Day view draws it."""
        ref = self._run_or_404(params)
        if ref is None:
            return
        with reader.open_run(ref.path) as conn:
            day = self._int_param(params, "day", study.latest_day(conn))
            payload = study.day_view(conn, day=day)
        self._send_json(payload)

    def _wire_list(self, params: dict[str, str]) -> None:
        ref = self._run_or_404(params)
        if ref is None:
            return
        payload = wire.wire_listing(ref.path)
        # Stamp each dump with the call it is the bytes of, so the verbatim
        # view is the same call the ledger and the composition are showing.
        with reader.open_run(ref.path) as conn:
            envelopes = [
                (int(row["id"]), envelope)
                for row in db_rows(conn, "select id, repro_json from llm_calls "
                                         "order by id")
                for envelope in [envelope_of(row)] if envelope
            ]
        wire.correlate(ref.path, payload["files"], envelopes)
        self._send_json(payload)

    def _wire_file(self, params: dict[str, str]) -> None:
        ref = self._run_or_404(params)
        if ref is None:
            return
        text = wire.wire_read(ref.path, params.get("name", ""))
        if text is None:
            self._send_json({"error": "no such wire dump"}, status=404)
            return
        if self.state.demo:
            # The dump is the request as it went out: scrubbed like the rest.
            text = demo.scrub(text, "wire")
        self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8")

    def _stream(self, params: dict[str, str]) -> None:
        """Server-Sent Events: a cheap id/mtime probe every interval."""
        ref = self._run_or_404(params)
        if ref is None:
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        deadline = time.monotonic() + STREAM_MAX_S
        last: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            probe = self._probe(ref)
            if probe != last:
                shown = demo.scrub(probe) if self.state.demo else probe
                self.wfile.write(f"data: {json.dumps(shown)}\n\n".encode())
                self.wfile.flush()
                last = probe
            time.sleep(STREAM_INTERVAL_S)

    def _probe(self, ref: reader.RunRef) -> dict[str, Any]:
        """What the page needs to know that something moved."""
        with reader.open_run(ref.path) as conn:
            payload = reader.latest_ids(conn)
        stat = ref.path.stat()
        # No clock here: the page ticks its own, so the probe only reports
        # what moved (emitting on change keeps an idle run nearly free).
        payload.update({"mtime": stat.st_mtime, "size": stat.st_size})
        return payload


class ObservabilityServer(ThreadingHTTPServer):
    """A threaded server carrying the app state."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], state: AppState) -> None:
        super().__init__(address, Handler)
        self.state = state


def serve(host: str = "127.0.0.1", port: int = 8788, *,
          root: Path | None = None, context_window: int = reader.DEFAULT_CONTEXT_WINDOW,
          announce: bool = True, demo: bool = False) -> ObservabilityServer:
    """Start the server (already bound); the caller decides when to block."""
    state = AppState(root=root or reader.repo_root(), context_window=context_window,
                     demo=demo)
    server = ObservabilityServer((host, port), state)
    if announce:
        print(f"harness observability → http://{host}:{server.server_address[1]}", flush=True)
    return server
