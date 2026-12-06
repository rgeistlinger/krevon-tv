"""A keyboard plugged into a Linux TV works like its remote (2026-12-04).

The remote bridge (linux/sofabaton_u2_bridge/bridge.py) drives the player
from a SofaBaton or a FLIRC only: it picks those devices by name and takes
them for itself. A plain keyboard reached the player's window and did
nothing, so on a fresh Linux TV (a Raspberry Pi with a keyboard, say) no key
changed the channel. Windows has had this all along: its bridge hooks every
keyboard (windows/remote_bridge/bridge.py).

This is the same thing for Linux, inside the player: a Qt event filter on
the player's window that turns the keys of the bridge's map (build_keymap() in
the Linux bridge, the one source of truth; a test keeps the two the same)
into the same /player/* calls, in order, on a worker thread. Keys outside
the map pass through. So do all keys while someone is typing: the on-screen
keyboard is open (SettingsState.kb_is_active) or a text field has the focus
(a search box on a web page). Keys held down repeat only for the bridge's
hold actions (volume, seeking, channel up/down), at the bridge's cadence.

A remote the bridge has taken never reaches the window, so nothing is done
twice.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
import urllib.request
from typing import Callable, Dict, NamedTuple, Optional

_log = logging.getLogger("Krevon.qt.keyboard_input")


class Action(NamedTuple):
    method: str
    path: str
    repeat_every: Optional[float] = None   # seconds between repeats while held; None: no repeat


_VOL_UP = Action("GET", "/player/volume/up", 0.15)
_VOL_DOWN = Action("GET", "/player/volume/down", 0.15)
_MUTE = Action("GET", "/player/volume/mute")
_TOGGLE = Action("POST", "/player/playback/toggle")
_STOP = Action("POST", "/player/commands/stop")
_BACK = Action("POST", "/player/playback/seek/-15", 0.20)
_FWD = Action("POST", "/player/playback/seek/15", 0.20)

# Qt key names (Qt.Key_<name>) → action. The same keys as the Linux
# bridge's build_keymap(), by Qt's names for them; VolumeDown is extra (a
# keyboard's own media key; the remote uses V).
KEYMAP: Dict[str, Action] = {
    **{f"Key_{d}": Action("POST", f"/player/channels/digit/{d}") for d in range(10)},
    "Key_Z": Action("POST", "/player/channels/commit"),
    "Key_X": Action("POST", "/player/channels/prev_channel"),
    "Key_Up": Action("POST", "/player/web_key/ArrowUp"),
    "Key_Down": Action("POST", "/player/web_key/ArrowDown"),
    "Key_Left": Action("POST", "/player/web_key/ArrowLeft"),
    "Key_Right": Action("POST", "/player/web_key/ArrowRight"),
    "Key_Return": Action("POST", "/player/web_key/Enter"),
    "Key_Enter": Action("POST", "/player/web_key/Enter"),
    "Key_Escape": Action("POST", "/player/web_key/Escape"),
    "Key_VolumeUp": _VOL_UP,
    "Key_VolumeDown": _VOL_DOWN,
    "Key_V": _VOL_DOWN,
    "Key_U": _VOL_UP,
    "Key_VolumeMute": _MUTE,
    "Key_N": _MUTE,
    "Key_MediaTogglePlayPause": _TOGGLE,
    "Key_MediaPlay": _TOGGLE,
    "Key_P": _TOGGLE,
    "Key_O": _STOP,
    "Key_MediaStop": _STOP,
    "Key_J": _BACK,
    "Key_AudioRewind": _BACK,
    "Key_K": _FWD,
    "Key_L": _FWD,
    "Key_AudioForward": _FWD,
    "Key_PageUp": Action("GET", "/player/channels/up", 0.80),
    "Key_PageDown": Action("GET", "/player/channels/down", 0.80),
    "Key_Q": Action("GET", "/player/channels/2"),
    "Key_H": Action("POST", "/player/channels/guide"),
    "Key_R": Action("POST", "/player/subtitles/toggle"),
    "Key_C": Action("POST", "/player/settings/toggle"),
    "Key_I": Action("POST", "/player/info_banner"),
    "Key_G": Action("GET", "/player/channels/3"),
    "Key_Y": Action("GET", "/player/channels/4"),
    "Key_B": Action("GET", "/player/channels/5"),
}


def decide(key_name: Optional[str], auto_repeat: bool, typing: bool,
           last_fired: Dict[str, float], now: float) -> Optional[Action]:
    """The action a key press asks for, or None to let the key through.
    `last_fired` (key name → time) paces held keys; it is updated here."""
    if typing or key_name is None:
        return None
    action = KEYMAP.get(key_name)
    if action is None:
        return None
    if auto_repeat:
        if action.repeat_every is None:
            return Action("", "")          # swallowed: held, but this key does not repeat
        if now - last_fired.get(key_name, 0.0) < action.repeat_every:
            return Action("", "")          # held: not yet time for the next repeat
    last_fired[key_name] = now
    return action


class _Sender:
    """Sends the calls one at a time, in the order the keys were pressed."""

    def __init__(self, base_url: str):
        self._base = base_url.rstrip("/")
        self._q: "queue.Queue[Action]" = queue.Queue()
        threading.Thread(target=self._run, name="keyboard-remote", daemon=True).start()

    def send(self, action: Action) -> None:
        self._q.put(action)

    def _run(self) -> None:
        while True:
            action = self._q.get()
            req = urllib.request.Request(self._base + action.path, method=action.method,
                                         data=b"" if action.method == "POST" else None)
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    r.read()
            except Exception as e:  # noqa: BLE001 — a key press never takes the player down
                _log.info("keyboard: %s %s failed: %s", action.method, action.path, e)


def make_filter(base_url: str, typing_active: Callable[[], bool]):
    """The Qt event filter (a QObject) to install on the player's window."""
    from PySide6.QtCore import QEvent, QObject, Qt
    from PySide6.QtGui import QGuiApplication

    names = {}
    for name in KEYMAP:
        value = getattr(Qt.Key, name, None)
        if value is not None:
            names[int(value.value if hasattr(value, "value") else value)] = name
    modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier \
        | Qt.KeyboardModifier.MetaModifier
    sender = _Sender(base_url)

    def text_field_has_focus() -> bool:
        obj = QGuiApplication.focusObject()
        if obj is None or not hasattr(obj, "inputMethodQuery"):
            return False
        try:
            return bool(obj.inputMethodQuery(Qt.InputMethodQuery.ImEnabled))
        except Exception:  # noqa: BLE001
            return False

    class KeyboardRemote(QObject):
        def __init__(self):
            super().__init__()
            self._last: Dict[str, float] = {}

        def eventFilter(self, obj, event):  # noqa: N802 — Qt's name
            if event.type() != QEvent.Type.KeyPress or event.modifiers() & modifiers:
                return False
            try:
                typing = bool(typing_active()) or text_field_has_focus()
            except Exception:  # noqa: BLE001
                typing = False
            action = decide(names.get(int(event.key())), event.isAutoRepeat(), typing,
                            self._last, time.monotonic())
            if action is None:
                return False
            if action.path:
                sender.send(action)
            return True

    return KeyboardRemote()
