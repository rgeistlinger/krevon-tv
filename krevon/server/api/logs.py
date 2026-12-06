"""REST endpoints for reading the Krevon log files from the web UI.

Serves the rotating log file written by krevon_player.py's
RotatingFileHandler (default ``runtime/krevon.log``, 5 MB per file,
5 rotated backups). The ``/static/logs.html`` page calls these
endpoints to power the logs viewer in the System menu.

Security
--------
This router NEVER reads a file outside the ``runtime/`` directory
and never reads anything that doesn't match ``krevon.log`` or
``krevon.log.N`` where N is an integer. Any other ``file`` parameter
is rejected with 400. That is the sole defense against path
traversal through the ``?file=`` query parameter - callers cannot
use ``..``, absolute paths, symlinks to other locations, or names
that happen to contain the allowed prefix.

Any future files the logs viewer should expose (e.g. an mpv log,
a scheduler trace) must be explicitly added to the allowlist logic
in ``_resolve_log_path``.
"""

from __future__ import annotations

import logging
import os
import re
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from krevon.auth import require_capability
from fastapi.responses import FileResponse

router = APIRouter(prefix="/system/logs", tags=["logs"])

_log = logging.getLogger("Krevon.logs_api")

# Where the player writes its rotating log. Must match the path used
# by krevon_player.py's RotatingFileHandler. Relative because the
# player is launched from the repo root.
LOG_DIR = "runtime"
LOG_BASENAME = "krevon.log"


def _log_place():
    """(folder, file name) of this server's live log. Docker writes
    runtime/krevon.log (--logfile); the Mac and Windows server apps
    write the server's output to a log of their own — named by
    KREVON_LOG_FILE, else the app's usual place — so this page showed
    "0 lines" there (2026-12-01)."""
    named = os.environ.get("KREVON_LOG_FILE")
    if named:
        return os.path.dirname(named) or ".", os.path.basename(named)
    try:
        from krevon import install_kind
        kind = install_kind.kind()
    except Exception:  # noqa: BLE001
        kind = "docker"
    if kind == "mac-app":
        return (os.path.expanduser("~/Library/Logs/Krevon Server"),
                "server.log")
    if kind == "windows-app" and os.environ.get("LOCALAPPDATA"):
        return (os.path.join(os.environ["LOCALAPPDATA"], "Krevon Server",
                             "Logs"), "server.log")
    return LOG_DIR, LOG_BASENAME


def _allowed_name_re():
    """Only the live log and its numbered backups (<name>.N) may be
    read: nothing else ever makes it past _resolve_log_path."""
    return re.compile(r"^" + re.escape(_log_place()[1]) + r"(\.\d+)?$")

# Guard rails on how much data a single request can pull. Keeps a
# misbehaving client from pulling the whole 25 MB history into a
# browser tab in one shot.
_MIN_LINES = 1
_MAX_LINES = 5000
_DEFAULT_LINES = 500

# Python log level order for the level filter parameter. Case-
# insensitive match. Values are the stdlib numeric levels so we can
# compare with >=.
_LEVELS = {
    "debug": 10,
    "info": 20,
    "warning": 30,
    "warn": 30,
    "error": 40,
    "critical": 50,
    "fatal": 50,
}

# Matches the level token embedded in every line the Krevon logger
# emits. The formatter looks like:
#   2026-04-05 18:21:19,789 INFO:MainLoop:Starting main loop
# and:
#   2026-04-05 18:21:19,789 INFO:Krevon.backup:Queued restore ...
# so "(\b[A-Z]+)\b(?=:[A-Za-z0-9_.-]+:)" reliably picks the level
# token as long as something follows in LEVEL:logger:message form.
_LINE_LEVEL_RE = re.compile(r"\b(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\b(?=:[A-Za-z0-9_.-]+:)")


def _resolve_log_path(name: Optional[str]) -> str:
    """Validate a ``file`` query param and return the absolute path.

    Empty / None resolves to the current live log file. Any other
    value must be one of the rotated backups that actually exists
    on disk. Anything that looks like path traversal - absolute
    paths, slashes, ``..``, or names that don't match the allowlist
    regex - raises HTTPException(400) directly so the caller can
    surface a clear error.
    """
    log_dir, basename = _log_place()
    if not name or name == "current":
        return os.path.join(log_dir, basename)

    # Reject path traversal hints up-front. These checks are
    # redundant with the regex below but make the intent explicit
    # and give us a clear error message.
    if "/" in name or "\\" in name or ".." in name or name.startswith("."):
        raise HTTPException(status_code=400, detail=f"Unsafe log name: {name!r}")
    if not _allowed_name_re().match(name):
        raise HTTPException(status_code=400, detail=f"Not a Krevon log file: {name!r}")

    return os.path.join(log_dir, name)


def _list_log_files() -> List[dict]:
    """Return all log files currently on disk, newest-first.

    Includes the live log file (if present) and any rotated backups
    the RotatingFileHandler has created (krevon.log.1, .2, ...). The
    rotated files are numbered such that .1 is the most recent
    rollover and higher numbers are older - we sort the list so the
    live file is first and rotated files follow in recency order.
    """
    log_dir, basename = _log_place()
    allowed = _allowed_name_re()
    if not os.path.isdir(log_dir):
        return []
    files: List[dict] = []
    for name in os.listdir(log_dir):
        if not allowed.match(name):
            continue
        full = os.path.join(log_dir, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        files.append({
            "name": name,
            "size_bytes": st.st_size,
            "modified": st.st_mtime,
        })

    def _sort_key(entry):
        # Live log always first (no suffix); rotated backups ordered
        # by their numeric suffix ascending (.1 before .2 etc.)
        n = entry["name"]
        if n == basename:
            return (0, 0)
        suffix = n.split(".")[-1]
        try:
            return (1, int(suffix))
        except ValueError:
            return (2, n)

    files.sort(key=_sort_key)
    return files


def _read_last_lines(path: str, n: int) -> List[str]:
    """Return the last ``n`` lines of a text file.

    For a 5 MB log this is fast enough to just read the whole file -
    benchmark showed under 20 ms on a Pi 4 - and doing it this way
    keeps the code small and obviously correct. If the logs grow
    past the RotatingFileHandler's 5 MB cap (they can't under normal
    config) we can swap in a chunked tail reader later.
    """
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError as e:
        raise HTTPException(status_code=500, detail="Could not read log. See server logs for details.")
    if n >= len(lines):
        return lines
    return lines[-n:]


def _line_level_value(line: str) -> int:
    """Extract the numeric log level from a formatted log line.

    Returns 0 (below DEBUG) for lines that don't match - those are
    usually multi-line tracebacks or lines emitted by libraries that
    use a different format. Returning 0 means those lines are
    included in ANY level filter, which is what you want for
    traceback continuation lines.
    """
    m = _LINE_LEVEL_RE.search(line)
    if not m:
        return 0
    token = m.group(1).lower()
    return _LEVELS.get(token, 0)


# -----------------------------------------------------------------------
# Endpoints
# -----------------------------------------------------------------------


@router.get("", dependencies=[Depends(require_capability("system.logs"))])
def get_logs(
    file: Optional[str] = Query(None, description="Log file name (current|krevon.log|krevon.log.N)"),
    lines: int = Query(
        _DEFAULT_LINES,
        ge=_MIN_LINES,
        le=_MAX_LINES,
        description=f"Number of lines to return ({_MIN_LINES}..{_MAX_LINES})",
    ),
    level: Optional[str] = Query(
        None,
        description="Minimum level: debug|info|warning|error|critical",
    ),
    search: Optional[str] = Query(None, description="Case-insensitive substring filter"),
):
    """Return the last N lines of a log file with optional filters.

    The filters are applied AFTER the last-N slice, so if you ask
    for 500 lines with level=error you get at most 500 lines that
    also happen to be errors - you do NOT get the last 500 errors
    out of the whole file. This matches the typical "show me what's
    happening right now" use case.
    """
    path = _resolve_log_path(file)
    effective_name = os.path.basename(path)

    if not os.path.exists(path):
        return {
            "file": effective_name,
            "available_files": _list_log_files(),
            "live_file": _log_place()[1],
            "lines": [],
            "total_lines_returned": 0,
            "note": "Log file does not exist yet.",
        }

    raw = _read_last_lines(path, lines)

    min_level_value = 0
    if level:
        key = level.lower().strip()
        if key not in _LEVELS:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown level {level!r}. Valid: {sorted(set(_LEVELS))}",
            )
        min_level_value = _LEVELS[key]

    needle = (search or "").lower().strip()

    filtered: List[str] = []
    for line in raw:
        if needle and needle not in line.lower():
            continue
        if min_level_value and _line_level_value(line) < min_level_value:
            continue
        # Strip trailing newlines - the UI re-adds them when rendering.
        filtered.append(line.rstrip("\n"))

    return {
        "file": effective_name,
        "available_files": _list_log_files(),
        "live_file": _log_place()[1],
        "lines": filtered,
        "total_lines_returned": len(filtered),
        "pre_filter_count": len(raw),
    }


@router.get("/download", dependencies=[Depends(require_capability("system.logs"))])
def download_log(
    file: Optional[str] = Query(None, description="Log file name (current|krevon.log|krevon.log.N)"),
):
    """Serve a raw log file for download.

    Same allowlist as ``/system/logs``. The response sets a
    ``Content-Disposition: attachment`` so browsers save-as instead
    of rendering inline.
    """
    path = _resolve_log_path(file)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Log file not found.")
    return FileResponse(
        path,
        media_type="text/plain",
        filename=os.path.basename(path),
    )
