"""The programs the server runs: ffmpeg and ffprobe for everything about
a video, and a few others for one feature each. The Docker image has
them installed; the Mac and Windows server apps bring their own and put
that folder first on PATH (KREVON_TOOLS_DIR, added again here in case
only that was set). Found 2026-11-30: on a Windows PC without ffmpeg the
library scan skipped every file and never said why."""
from __future__ import annotations

import logging
import os
import shutil
from typing import Dict, List, Optional

_log = logging.getLogger("Krevon.programs")

TOOLS_ENV = "KREVON_TOOLS_DIR"

# Without these the server can't read or play a single file.
REQUIRED = ("ffmpeg", "ffprobe")
# Each of these is one feature; the feature says so itself when used.
OPTIONAL = {
    "tesseract": "reading picture subtitles",
}

_said_missing: set = set()


def use_bundled_tools() -> None:
    """Put the app's own tools folder first on PATH for this process and
    everything it starts."""
    d = os.environ.get(TOOLS_ENV)
    if not d or not os.path.isdir(d):
        return
    parts = os.environ.get("PATH", "").split(os.pathsep)
    if d not in parts:
        os.environ["PATH"] = os.pathsep.join([d] + [p for p in parts if p])


def find(name: str) -> Optional[str]:
    """Where `name` is: the app's tools folder first, then PATH."""
    d = os.environ.get(TOOLS_ENV)
    if d:
        hit = shutil.which(name, path=d)
        if hit:
            return hit
    return shutil.which(name)


def missing(names) -> List[str]:
    return [n for n in names if not find(n)]


def say_missing(name: str, what: str) -> None:
    """Log once per process that `name` isn't there and what can't be
    done without it."""
    if name in _said_missing:
        return
    _said_missing.add(name)
    _log.error("%s isn't installed (or isn't on PATH): %s", name, what)


def check_at_start() -> Dict[str, List[str]]:
    """Say at startup which programs are missing: an error for ffmpeg and
    ffprobe, which every video needs; info for the optional ones."""
    use_bundled_tools()
    req = missing(REQUIRED)
    for n in req:
        say_missing(n, "the library can't read any video and nothing can "
                       "be shown or recorded until it is")
    opt = missing(OPTIONAL)
    for n in opt:
        _log.info("%s isn't installed: no %s", n, OPTIONAL[n])
    return {"required": req, "optional": opt}
