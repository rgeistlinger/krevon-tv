"""What kind of desktop session the Linux player was started in.

The player is tested on X11 desktops only (docs/install-player.md,
"Supported systems"). It still starts in a Wayland session — through
XWayland, because it asks Qt for the X11 platform — so the log should
say once that this is outside what is tested.
"""
from __future__ import annotations

from typing import Mapping, Optional


def untested_session_note(environ: Mapping[str, str]) -> Optional[str]:
    """One sentence for the log when the session is not a plain X11 one,
    else None."""
    session = (environ.get("XDG_SESSION_TYPE") or "").strip().lower()
    qt_platform = (environ.get("QT_QPA_PLATFORM") or "").strip().lower()
    if qt_platform.startswith("wayland"):
        return ("Qt is set to draw on Wayland (QT_QPA_PLATFORM=%s). The "
                "player is tested on X11 desktops only; see \"Supported "
                "systems\" in docs/install-player.md."
                % environ.get("QT_QPA_PLATFORM"))
    if session == "wayland" or (environ.get("WAYLAND_DISPLAY") or "").strip():
        return ("This is a Wayland desktop session; the player runs in it "
                "through XWayland. It is tested on X11 desktops only; see "
                "\"Supported systems\" in docs/install-player.md.")
    return None
