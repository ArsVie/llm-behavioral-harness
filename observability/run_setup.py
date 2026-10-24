"""The setup page's Run tab: the launcher, the run it points at, and its controls.

The launcher (``~/.hermes/scripts/live_telegram.sh``) is the only place a
live run's settings exist, so it is parsed and edited in place rather than
duplicated: every ``export NAME="${NAME:-value}"`` line is a setting with its
default and its trailing comment, and the ``exec`` line gives the database,
the seed and the flags. Saving rewrites those lines and nothing else.

Starting runs the launcher as a transient user unit (``systemd-run --user``)
when there is a user manager, so the bot outlives a restart of this app;
otherwise as a detached child. Stopping sends the bot SIGTERM, which it turns
into a clean shutdown, whoever started it.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import re
import shlex
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from observability import reader
from observability.db import live_processes

#: Config key naming the launcher the Run tab drives.
LAUNCHER_ENV = "HARNESS_LAUNCHER"

#: The launcher the Run tab describes: ``HARNESS_LAUNCHER``, else the live one.
LAUNCHER: Path = Path(os.environ.get(LAUNCHER_ENV) or
                      Path.home() / ".hermes" / "scripts" / "live_telegram.sh").expanduser()

#: ``export NAME="${NAME:-value}"  # comment``
_EXPORT = re.compile(
    r'^export\s+(?P<name>[A-Z_][A-Z0-9_]*)="\$\{(?P=name):-(?P<value>[^}]*)\}"\s*(?:#\s*(?P<note>.*))?$')


def launcher_settings(path: Path | None = None) -> dict[str, Any]:
    """The launcher's settings and its exec line, or ``{"error": ...}``."""
    target = path if path is not None else LAUNCHER
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        return {"script": str(target), "error": str(exc)}
    settings: list[dict[str, str]] = []
    exec_line = ""
    pending = ""
    for raw in text.splitlines():
        line = raw.strip()
        if pending:
            pending += " " + line.rstrip("\\").strip()
            if not line.endswith("\\"):
                exec_line, pending = pending, ""
            continue
        if line.startswith("exec "):
            pending = line.rstrip("\\").strip()
            if not line.endswith("\\"):
                exec_line, pending = pending, ""
            continue
        hit = _EXPORT.match(line)
        if hit:
            settings.append({"name": hit["name"], "value": hit["value"],
                             "note": (hit["note"] or "").strip()})
    args = shlex.split(exec_line)[1:] if exec_line else []
    flags: list[str] = []
    options: dict[str, str] = {}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--") and i + 1 < len(args) and not args[i + 1].startswith("--"):
            options[arg[2:]] = args[i + 1]
            i += 2
            continue
        if arg.startswith("--"):
            flags.append(arg[2:])
        i += 1
    return {"script": str(target), "settings": settings, "options": options, "flags": flags}


def launcher_value(name: str, path: Path | None = None) -> str | None:
    """One setting's default in the launcher, or None."""
    for item in launcher_settings(path).get("settings", []):
        if item["name"] == name:
            return item["value"] or None
    return None


class RunControlError(RuntimeError):
    """A start, stop, save or reset that was refused or did not take."""


class RunInputError(RunControlError, ValueError):
    """A save or reset asked for something that cannot be written."""


#: A setting's value goes inside ``"${NAME:-...}"``: nothing that ends the
#: expansion, quotes or expands.
_SAFE_VALUE = re.compile(r'^[^"`$}\\\n]*$')
_SETTING_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_FLAG_NAME = re.compile(r"^[a-z][a-z0-9-]*$")
_SAFE_OPTION = re.compile(r"^[A-Za-z0-9_./:@+-]+$")

#: The logs a run writes beside its database, archived on a reset.
RUN_LOGS = ("companion.log", "service.log")


def _write_launcher(target: Path, text: str) -> None:
    """Replace the launcher whole, keeping the previous one as ``<name>.bak``."""
    mode = target.stat().st_mode
    shutil.copy2(target, target.with_name(target.name + ".bak"))
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, target)


def save_launcher(*, settings: dict[str, str] | None = None,
                  flags: dict[str, bool] | None = None,
                  options: dict[str, str] | None = None,
                  path: Path | None = None) -> dict[str, Any]:
    """Rewrite the launcher's defaults, flags and options; everything else stays.

    A setting the launcher does not export yet is added just above the
    ``exec`` line. Returns the launcher as :func:`launcher_settings` reads it.
    """
    target = path if path is not None else LAUNCHER
    settings, flags, options = settings or {}, flags or {}, options or {}
    for name, value in settings.items():
        if not _SETTING_NAME.match(name):
            raise RunInputError(f"{name!r} is not a variable name")
        if not _SAFE_VALUE.match(str(value)):
            raise RunInputError(f"{name}: quotes, $, backticks and braces cannot be saved")
    for name in flags:
        if not _FLAG_NAME.match(name):
            raise RunInputError(f"--{name} is not a flag")
    for name, value in options.items():
        if not _FLAG_NAME.match(name) or not _SAFE_OPTION.match(str(value)):
            raise RunInputError(f"--{name} {value!r} cannot be saved")
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise RunControlError(f"cannot read {target} ({exc})") from exc

    seen: set[str] = set()
    out: list[str] = []
    exec_at = None
    i = 0
    while i < len(lines):
        line = lines[i]
        hit = _EXPORT.match(line.strip())
        if hit and hit["name"] in settings:
            name = hit["name"]
            seen.add(name)
            head = line[:line.index('${')] + "${" + name + ":-"
            rest = line[line.index("}", line.index("${")):]
            out.append(head + str(settings[name]) + rest)
            i += 1
            continue
        if line.strip().startswith("exec ") and exec_at is None:
            block = [line]
            while block[-1].rstrip().endswith("\\") and i + 1 < len(lines):
                i += 1
                block.append(lines[i])
            exec_at = len(out)
            out.append(_exec_line(" ".join(b.rstrip().rstrip("\\").strip() for b in block),
                                  flags, options))
            i += 1
            continue
        out.append(line)
        i += 1
    if exec_at is None:
        raise RunControlError(f"{target} has no exec line")
    added = [f'export {name}="${{{name}:-{value}}}"'
             for name, value in settings.items() if name not in seen]
    out[exec_at:exec_at] = added
    _write_launcher(target, "\n".join(out) + "\n")
    return launcher_settings(target)


def _exec_line(line: str, flags: dict[str, bool], options: dict[str, str]) -> str:
    """The exec line with ``options`` set and ``flags`` switched, in its own order."""
    words = shlex.split(line)
    program: list[str] = []
    while words and not words[0].startswith("--"):
        program.append(words.pop(0))
    pairs: list[tuple[str, str]] = []
    switches: list[str] = []
    while words:
        word = words.pop(0)
        if words and not words[0].startswith("--"):
            pairs.append((word[2:], words.pop(0)))
        else:
            switches.append(word[2:])
    pairs = [(k, str(options.get(k, v))) for k, v in pairs]
    pairs += [(k, str(v)) for k, v in options.items() if k not in dict(pairs)]
    switches = [f for f in switches if flags.get(f, True)]
    switches += [f for f, on in flags.items() if on and f not in switches]
    text = " ".join(shlex.quote(w) for w in program)
    if pairs:
        text += " \\\n  " + " ".join(f"--{k} {shlex.quote(v)}" for k, v in pairs)
    if switches:
        text += " \\\n  " + " ".join(f"--{f}" for f in switches)
    return text


def run_db(root: Path, launcher: Path | None = None) -> Path | None:
    """The database the launcher points at, resolved the way the launcher runs."""
    db = launcher_settings(launcher).get("options", {}).get("db")
    if not db:
        return None
    db = db.replace("${REPO}", str(root)).replace("$REPO", str(root))
    return Path(db) if db.startswith("/") else root / db


def _pid(db: Path) -> int | None:
    return live_processes().get(str(db.resolve()))


def _user_manager() -> dict[str, str] | None:
    """The environment ``systemd-run --user`` needs, or None without a user manager.

    A system unit (this app under ``lily-observability.service``) has no
    ``XDG_RUNTIME_DIR``; the user's bus is still there when lingering is on.
    """
    if shutil.which("systemd-run") is None:
        return None
    env = dict(os.environ)
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not Path(runtime, "bus").exists():
        return None
    env["XDG_RUNTIME_DIR"] = runtime
    return env


def start_run(root: Path, *, launcher: Path | None = None, wait_s: float = 10.0) -> dict[str, Any]:
    """Run the launcher; refused while the run is already up."""
    script = launcher if launcher is not None else LAUNCHER
    db = run_db(root, script)
    if db is None:
        raise RunControlError(f"{script} names no --db")
    if _pid(db) is not None:
        raise RunControlError("the run is already up")
    db.parent.mkdir(parents=True, exist_ok=True)
    log = db.parent / "service.log"
    env = _user_manager()
    if env is not None:
        unit = f"harness-run-{datetime.now():%Y%m%d-%H%M%S-%f}"
        done = subprocess.run(
            ["systemd-run", "--user", "--collect", f"--unit={unit}",
             f"--working-directory={root}", "-p", f"StandardOutput=append:{log}",
             "-p", f"StandardError=append:{log}", "/bin/bash", str(script)],
            env=env, capture_output=True, text=True, timeout=30, check=False)
        if done.returncode != 0:
            raise RunControlError(f"systemd-run: {done.stderr.strip() or done.returncode}")
        how = f"user unit {unit}"
        child = None
    else:
        with log.open("ab") as sink:
            child = subprocess.Popen(["/bin/bash", str(script)], cwd=root, stdout=sink,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     start_new_session=True)
        how = f"pid {child.pid}"
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        pid = _pid(db)
        if pid is not None:
            return {"started": how, "pid": pid, "log": str(log)}
        if child is not None and child.poll() is not None:
            break
        time.sleep(0.5)
    raise RunControlError(f"the bot did not come up ({how}); last lines of {log}:\n"
                          + _tail(log))


def _tail(path: Path, lines: int = 12) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return "(no log)"


def stop_run(root: Path, *, launcher: Path | None = None, wait_s: float = 30.0) -> dict[str, Any]:
    """SIGTERM the bot and wait for it to go; a run that is not up is already stopped."""
    db = run_db(root, launcher)
    pid = _pid(db) if db is not None else None
    if pid is None:
        return {"stopped": None}
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {"stopped": pid}
    except PermissionError as exc:
        raise RunControlError(f"pid {pid} is not this user's to stop ({exc})") from exc
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if _pid(db) is None:
            return {"stopped": pid}
        time.sleep(0.5)
    raise RunControlError(f"pid {pid} is still up {wait_s:.0f} s after SIGTERM")


def reset_run(root: Path, *, character: str, seed: int, keep_onboarding: bool,
              launcher: Path | None = None) -> dict[str, Any]:
    """Stop, archive the database and its logs, point the launcher at ``character``
    and ``seed``, start.

    Nothing is deleted: the old files move to ``archive/pre-reset-<stamp>/``
    beside the database. ``keep_onboarding`` carries over what onboarding
    paid for (her persona row, his profile and interests) through
    :mod:`harness.reset`, so it only makes sense for the same character.
    """
    from harness import reset as resets
    from harness.character import CharacterError, load_character

    script = launcher if launcher is not None else LAUNCHER
    try:
        load_character(character)
    except CharacterError as exc:
        raise RunInputError(str(exc)) from exc
    current = {x["name"]: x["value"] for x in launcher_settings(script).get("settings", [])}
    if keep_onboarding and current.get("HARNESS_CHARACTER") != character:
        raise RunInputError("onboarding is kept only for the same character")
    db = run_db(root, script)
    if db is None:
        raise RunControlError(f"{script} names no --db")
    stop_run(root, launcher=script)
    archive = db.parent / "archive" / f"pre-reset-{datetime.now():%Y%m%d-%H%M%S}"
    if db.exists():
        if keep_onboarding:
            try:
                resets.apply_reset(resets.plan_reset(db, archive_dir=archive))
            except resets.ResetRefused as exc:
                raise RunControlError(str(exc)) from exc
        else:
            if resets.active_writer(db):
                raise RunControlError(f"a process still has {db} open")
            archive.mkdir(parents=True)
            for sidecar in (db, Path(f"{db}-wal"), Path(f"{db}-shm")):
                if sidecar.exists():
                    shutil.move(str(sidecar), str(archive / sidecar.name))
        for name in RUN_LOGS:
            if (db.parent / name).exists():
                shutil.move(str(db.parent / name), str(archive / name))
    save_launcher(settings={"HARNESS_CHARACTER": character}, options={"seed": str(seed)},
                  path=script)
    started = start_run(root, launcher=script)
    return {"archive": str(archive) if archive.exists() else None, **started}


def last_write(db_path: Path) -> float:
    """When the run last wrote: the database, or its WAL while the WAL holds pages.

    A read-only open touches an empty WAL's mtime, so an empty WAL says
    when someone last looked, not when the bot last wrote.
    """
    times = [db_path.stat().st_mtime]
    wal = db_path.with_name(db_path.name + "-wal")
    if wal.is_file() and wal.stat().st_size > 0:
        times.append(wal.stat().st_mtime)
    return max(times)


def run_payload(root: Path, *, context_window: int,
                launcher: Path | None = None) -> dict[str, Any]:
    """The launcher and the run it deploys.

    How the run is going (spend, calls, the invariant checks) is /debug's;
    this is only what starting and resetting need.
    """
    script = launcher if launcher is not None else LAUNCHER
    settings = launcher_settings(script)
    db = run_db(root, script)
    listed = reader.runs_payload(root, context_window=context_window, include_all=True)["runs"]
    run = next((r for r in listed
                if db is not None and Path(r["path"]).resolve() == db.resolve()), None)
    # The bot can be up before its database has a schema to list.
    pid = _pid(db) if db is not None else None
    if run is None:
        return {"launcher": settings, "run": None, "pid": pid}
    db_path = Path(run["path"])
    return {"launcher": settings, "run": {"path": run["path"], "seed": run["seed"],
                                          "process_up": run["process_up"], "pid": run["pid"],
                                          "last_write": last_write(db_path)}, "pid": pid}
