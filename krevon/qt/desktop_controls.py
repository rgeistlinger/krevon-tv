"""Full screen on a Windows desktop: an obvious way to a window and out
(2026-11-29: 'when i launch it and it comes up full like that - its not
obvious to a person how they get out of fullscreen or exit the app').

The Windows player opens full screen like a TV. On a PC that is a desktop
app, so:

- moving the mouse shows the pointer and two buttons in the top right
  corner, "Window" and "Quit"; 3 seconds without moving hides both again;
  the pointer is hidden from the start, before the mouse first moves;
- for the first seconds after it opens full screen, a line at the top says
  the keys: F11 for a window, Alt+F4 to quit;
- F11 switches between full screen and a window.

In a window the pointer is always shown, and the same buttons come up when
the mouse moves, the first one saying "Full screen" (2026-12-04:
F11 alone is a key people forget). A TV driven by a remote never moves a mouse, so
none of this shows there. Windows and Linux (2026-12-04: Linux
should be just as easy once it is running; a Raspberry Pi desktop had no
way out of the full-screen player). On Linux the start-up line about the
keys is left out (the fleet's TVs have no mouse, and the line showed on
every start), and the mouse is watched on the player's window: an
application-wide filter crashed the Linux player as libmpv's renderer
attached (krevon/qt/keyboard_input.py). The Mac player is its own app.

The pointer is hidden with one application-wide override cursor that this
class alone pushes and pops (`_cursor_hidden`), so the count never drifts.

Only real movement wakes the buttons: Qt also sends hover events when the
picture changes under a still pointer (the Guide scrolling), and those kept
the buttons up for good (2026-11-29). The pointer's position decides.

Full screen or a window, and the window's place and size, are kept in
runtime/window_state.json and used at the next start (2026-11-29: 'if i put
it windowed and close it - it should open in the last state').
"""
from __future__ import annotations

import json
import logging
import os

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Slot
from PySide6.QtGui import QCursor, QGuiApplication, QKeySequence, QShortcut

log = logging.getLogger("Krevon.player")

IDLE_MS = 3000
HINT_MS = 7000
_MOVE_EVENTS = (QEvent.MouseMove, QEvent.HoverMove)
_PRESS_EVENTS = (QEvent.MouseButtonPress, QEvent.Wheel)
STATE_PATH = os.path.join("runtime", "window_state.json")


def load_window_state(path: str = STATE_PATH) -> dict:
    """{"full_screen": bool, "geometry": [x, y, w, h] or None}; full
    screen when nothing was kept."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    geometry = data.get("geometry")
    if not (isinstance(geometry, list) and len(geometry) == 4
            and all(isinstance(v, int) for v in geometry)
            and geometry[2] >= 320 and geometry[3] >= 180):
        geometry = None
    return {"full_screen": data.get("full_screen") is not False,
            "geometry": geometry}


def save_window_state(full_screen: bool, geometry, path: str = STATE_PATH) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"full_screen": bool(full_screen),
                       "geometry": list(geometry) if geometry else None}, f)
        os.replace(tmp, path)
    except OSError as e:
        log.info("window state not kept: %s", e)


def _blank_now() -> None:
    """Blank the pointer at once (Windows). Windows shows the pointer the
    program that last received mouse input chose, until a mouse message
    reaches the window now under it: started from a double-click on the
    desktop, the pointer kept Explorer's arrow over the full-screen player
    until the mouse moved (2026-11-30: "the mouse doesnt hide when i first
    load up the app until i move it at least once"). Qt's blank override
    and SetCursor(NULL) both wait for that message. Putting the pointer
    where it already is makes Windows send it — nothing moves on screen,
    the Window / Quit buttons stay hidden (they wake on a real change of
    position), and the player's blank pointer takes effect. Measured on the
    test MacBook: visible before, blank after."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.SetCursor(None)
        pt = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            user32.SetCursorPos(pt.x, pt.y)
    except Exception as e:  # noqa: BLE001
        log.info("pointer not blanked at once: %s", e)


def _take_the_front(hwnd: int) -> bool:
    """Make the player the active window at start (Windows). Started by the
    installer, or while another program had focus, Windows refuses a new
    program's request to come to the front: the player stayed behind the
    active window, so the pointer kept that window's look and the taskbar
    stayed over the picture (2026-11-29, 2026-11-30). Windows accepts the
    request during a key press, so it is made between an Alt press and its
    release — the usual way for a program the user just started. Only at
    start (see DesktopControls.__init__); never later, so it never takes
    focus from what the user switched to."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
        user32.keybd_event.argtypes = (wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t)
        if user32.GetForegroundWindow() == hwnd:
            return True
        user32.keybd_event(0x12, 0, 0, 0)          # Alt down
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(0x12, 0, 2, 0)          # Alt up
        return user32.GetForegroundWindow() == hwnd
    except Exception as e:  # noqa: BLE001
        log.info("could not come to the front: %s", e)
        return False


class DesktopControls(QObject):
    def __init__(self, view, root, full_screen: bool, geometry=None,
                 watch=None, start_hint: bool = True):
        super().__init__(view)
        self._view = view
        self._root = root
        self._full = False
        self._cursor_hidden = False
        self._last_pos = QCursor.pos()
        self._geometry = geometry      # the window's place and size, kept
        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.setInterval(IDLE_MS)
        self._idle.timeout.connect(self._went_idle)
        self._hint = QTimer(self)
        self._hint.setSingleShot(True)
        self._hint.setInterval(HINT_MS)
        self._hint.timeout.connect(lambda: self._set("desktopHintVisible", False))
        self._f11 = QShortcut(QKeySequence(Qt.Key_F11), view)
        self._f11.setContext(Qt.ApplicationShortcut)
        self._f11.activated.connect(self.toggleFullScreen)
        (watch if watch is not None else QGuiApplication.instance()).installEventFilter(self)
        QGuiApplication.instance().aboutToQuit.connect(self._keep_state)
        view.rootContext().setContextProperty("desktopControls", self)
        if full_screen:
            self._enter_full_screen(show_hint=start_hint)
        else:
            self._leave_full_screen()
        self._bring_to_front()
        for ms in (0, 500, 2000):
            QTimer.singleShot(ms, self._claim_front_at_start)

    # ---- what QML calls -------------------------------------------------

    @Slot()
    def toggleFullScreen(self) -> None:
        if self._full:
            self._leave_full_screen()
        else:
            self._remember_geometry()
            self._enter_full_screen(show_hint=False)
        self._keep_state()
        log.info("full screen -> %s", "on" if self._full else "off")

    @Slot()
    def quit(self) -> None:
        log.info("quit chosen on screen")
        from krevon.qt import keep_running
        keep_running.wanted_off("Quit button")
        QGuiApplication.instance().quit()

    # ---- states ---------------------------------------------------------

    def _enter_full_screen(self, show_hint: bool) -> None:
        self._full = True
        self._view.showFullScreen()
        self._bring_to_front()
        self._set("desktopFullScreen", True)
        if show_hint:
            self._set("desktopHintVisible", True)
            self._hint.start()
        self._went_idle()

    def _leave_full_screen(self) -> None:
        self._full = False
        self._idle.stop()
        self._view.showNormal()
        self._view.setGeometry(*self._window_geometry())
        self._set("desktopFullScreen", False)
        self._set("desktopControlsVisible", False)
        self._set("desktopHintVisible", False)
        self._show_cursor()
        self._last_pos = QCursor.pos()

    def _window_geometry(self) -> list:
        """Where the window goes: the kept place if all of it is on the
        screen, else 16:9 at most 1280 wide and 80% of the screen, centred.
        A 1280x720 window at the corner of a 1024x768 screen had its title
        bar off the top, and labwc (Raspberry Pi OS) does not move it back,
        so it could be neither moved nor resized (2026-12-04)."""
        screen = self._view.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return self._geometry or [0, 0, 1280, 720]
        avail = screen.availableGeometry()
        if self._geometry:
            x, y, w, h = self._geometry
            if (x >= avail.x() and y >= avail.y() + 24
                    and x + w <= avail.x() + avail.width()
                    and y + h <= avail.y() + avail.height()):
                return list(self._geometry)
        w = min(1280, int(avail.width() * 0.8))
        h = w * 9 // 16
        if h > avail.height() * 0.8:
            h = int(avail.height() * 0.8)
            w = h * 16 // 9
        return [avail.x() + (avail.width() - w) // 2,
                avail.y() + (avail.height() - h) // 2, w, h]

    def _bring_to_front(self) -> None:
        """Ask Windows to put the player in front: a full-screen window
        that is not the active one leaves the taskbar over it (2026-11-29,
        after the restart that follows setup)."""
        try:
            self._view.raise_()
            self._view.requestActivate()
        except Exception as e:  # noqa: BLE001
            log.info("bring to front: %s", e)

    def _remember_geometry(self) -> None:
        if not self._full:
            g = self._view.geometry()
            self._geometry = [g.x(), g.y(), g.width(), g.height()]

    def _keep_state(self) -> None:
        self._remember_geometry()
        save_window_state(self._full, self._geometry)

    def _woke(self) -> None:
        self._show_cursor()
        self._set("desktopControlsVisible", True)
        self._idle.start()

    def _went_idle(self) -> None:
        self._set("desktopControlsVisible", False)
        if self._full:
            self._hide_cursor()     # in a window the pointer stays

    # ---- pointer --------------------------------------------------------

    def _hide_cursor(self) -> None:
        if not self._cursor_hidden:
            QGuiApplication.setOverrideCursor(QCursor(Qt.BlankCursor))
            self._cursor_hidden = True
        _blank_now()

    def _claim_front_at_start(self) -> None:
        """Shortly after start: be the active window, then blank the pointer
        again if it is meant to be hidden (the scene and its web view finish
        loading after the first hide)."""
        try:
            hwnd = int(self._view.winId())
        except Exception:  # noqa: BLE001
            hwnd = 0
        if not _take_the_front(hwnd):
            log.info("player is not the active window yet")
        if self._cursor_hidden and self._full:
            _blank_now()

    def _show_cursor(self) -> None:
        if self._cursor_hidden:
            QGuiApplication.restoreOverrideCursor()
            self._cursor_hidden = False

    # ---- helpers --------------------------------------------------------

    def _set(self, name: str, value) -> None:
        try:
            self._root.setProperty(name, value)
        except Exception as e:  # noqa: BLE001 — the scene may be going away
            log.info("desktop controls: %s not set (%s)", name, e)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 — Qt's name
        # In a window as in full screen: the buttons show when the mouse
        # moves, so full screen is a click away too (2026-12-04).
        kind = event.type()
        if kind in _PRESS_EVENTS:
            self._woke()
        elif kind in _MOVE_EVENTS:
            pos = QCursor.pos()
            if pos != self._last_pos:
                self._last_pos = pos
                self._woke()
        return False
