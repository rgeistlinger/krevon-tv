"""player_hwdec "direct": the GPU decodes and the picture never leaves it
(Linux, 2026-12-04).

With Qt on GLX, libmpv can use the GPU's decoder only in copy mode: each
frame decoded on the GPU, copied back to the CPU, uploaded again. On a Linux test TV's
Intel N-series that was 40% of a core against 45% in software, and it was
turned off on 2026-11-26. "direct" puts Qt on EGL (QT_XCB_GL_INTEGRATION=
xcb_egl) and hands libmpv the X11 display (krevon/qt/mpv_item.py), so
decoded frames go to OpenGL as they are: measured in the player on a Linux test TV,
H.264 at about 30% of a core with no dropped frames, where software took
40–47%.

Chromium (the web channels) shares OpenGL with Qt. On the GPU with its own
default GL it aborted the player on EGL (eglMakeCurrent: EGL_BAD_ACCESS);
with --use-gl=egl it died when a web page drew. On ANGLE over EGL
(--use-gl=angle --use-angle=gl-egl) the Guide, the web channels and direct
video all ran. So "direct" gives Chromium those flags: added to flags set by
hand that put Chromium on the GPU without naming a GL, and the whole set
when none were set. Flags with --disable-gpu keep Chromium off the GPU,
which does not clash, and are left as they are.

Only Intel has been tried. So a start guard: a start in direct mode leaves a
marker that the player removes once it has run for a while. A start that
finds the marker still there knows the one before died early, and runs
without "direct" (software decoding, Qt on GLX, Chromium's flags as they
were), saying so in the log. It tries "direct" again after the player is
updated, or a week later.
"""
from __future__ import annotations

import json
import os
import time
from typing import Optional

DIRECT = "direct"
ANGLE_FLAGS = "--use-gl=angle --use-angle=gl-egl"
DEFAULT_FLAGS = (ANGLE_FLAGS + " --ignore-gpu-blocklist"
                 " --enable-features=VaapiVideoDecoder"
                 " --disable-features=UseChromeOSDirectVideoDecoder"
                 " --autoplay-policy=no-user-gesture-required")
MARKER = os.path.join("runtime", "direct_decoding_start.json")
RETRY_AFTER_S = 7 * 24 * 3600


def setting(conf_path: str) -> str:
    """player_hwdec from main_config.json; "no" when there is none."""
    try:
        with open(conf_path, encoding="utf-8") as fh:
            return str(json.load(fh).get("player_hwdec") or "no").strip()
    except Exception:  # noqa: BLE001
        return "no"


def chromium_flags(existing: Optional[str]) -> str:
    """Chromium's flags for direct mode, from the ones already set (None:
    none were)."""
    if not existing or not existing.strip():
        return DEFAULT_FLAGS
    if "--disable-gpu" in existing.split() or "--use-gl=" in existing:
        return existing
    return ANGLE_FLAGS + " " + existing


def start_allowed(root: str, build: Optional[str], now: Optional[float] = None) -> tuple:
    """(allowed, why). Records this start; the caller confirms it later
    with confirm(). Not allowed when the previous direct start of this
    build never confirmed, less than RETRY_AFTER_S ago."""
    now = time.time() if now is None else now
    path = os.path.join(root, MARKER)
    try:
        with open(path, encoding="utf-8") as fh:
            prev = json.load(fh)
    except Exception:  # noqa: BLE001
        prev = None
    if prev and prev.get("build") == build and now - float(prev.get("started", 0)) < RETRY_AFTER_S:
        if prev.get("failed"):
            return False, "it did not get going after starting on %s" % time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(float(prev.get("started", now))))
        # The last direct start never confirmed: it died. Say so from now on.
        prev["failed"] = True
        _write(path, prev)
        return False, "the last start in that mode stopped before it got going"
    _write(path, {"build": build, "started": now})
    return True, ""


def confirm(root: str) -> None:
    """This direct start got going: no marker left behind."""
    try:
        os.remove(os.path.join(root, MARKER))
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _write(path: str, data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    except OSError:
        pass
