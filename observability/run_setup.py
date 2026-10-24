"""What the setup page's Run tab reads: the launcher and the run it points at.

Read-only, like the rest of the app. The launcher (``~/.hermes/scripts/
live_telegram.sh``) is the only place a live run's settings exist today, so
it is parsed rather than duplicated: every ``export NAME="${NAME:-value}"``
line is a setting with its default and its trailing comment, and the ``exec``
line gives the database, the seed and the flags.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

from observability import reader

#: The launcher the Run tab describes.
LAUNCHER: Path = Path.home() / ".hermes" / "scripts" / "live_telegram.sh"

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
    listed = reader.runs_payload(root, context_window=context_window)["runs"]
    run = next((r for r in listed if r["deployed_by"] == script.name), None)
    if run is None:
        return {"launcher": settings, "run": None}
    db_path = Path(run["path"])
    return {"launcher": settings, "run": {"path": run["path"], "seed": run["seed"],
                                          "process_up": run["process_up"], "pid": run["pid"],
                                          "last_write": last_write(db_path)}}
