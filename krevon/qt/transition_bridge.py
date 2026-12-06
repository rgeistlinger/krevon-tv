"""Channel-change black-flash transition for the Linux Qt player.

Mac-player parity carry-over (shipped on krevon-apple as ``a3a0eee``
2026-05-01, backlog `memory/backlog/linux_player_parity.md`). When
the user changes channels the screen would otherwise show the
previous frame frozen until the new layer (mpv / WebEngineView /
libretro) lands its first frame — a brief but ugly stutter. This
bridge shows a top-z opaque black rectangle the instant a channel
change starts, and clears it the moment any first-frame signal
fires for the new channel. 8s safety timer ensures a wholly
broken channel can never strand the user looking at black.

Threading model
---------------
``show_black()`` is safe to call from the tuner thread; ``Signal``
emissions are queued to the GUI thread automatically by Qt.
``clear_on_first_frame()`` is idempotent — it's wired to the
per-frame ``frame_swap_signal`` on both MpvItem and LibretroItem
and only fires the underlying signal when the overlay is actually
visible. The safety timer uses a ``threading.Timer`` (daemon) so
it doesn't block process shutdown.
"""
from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QObject, Signal, Slot

_log = logging.getLogger("Krevon.qt.transition_bridge")

# Maximum time the black overlay is allowed to stay up before we
# force-clear it. If a channel is wholly broken (mpv stuck, web
# page never loads, libretro core crashes) we'd rather show the
# user the broken channel than trap them looking at black.
SAFETY_CLEAR_SECONDS = 8.0


class TransitionBridge(QObject):
    """Bridge between the tuner thread and the QML
    ``transitionBlackOverlay`` rectangle.

    GUI-thread code (krevon_player_qt.py) connects
    ``request_set_visible`` to a slot that mutates the QML item's
    ``visible`` property. Cross-thread emits from
    ``show_black()`` / ``clear_on_first_frame()`` are queued by
    Qt's default auto-connection.
    """

    # GUI-thread signal — listeners mutate the QML item's `visible`.
    request_set_visible = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        # Authoritative state of the overlay. Guarded by `_lock` so
        # the tuner thread + the first-frame slot can race without
        # double-emitting.
        self._visible = False
        self._lock = threading.Lock()
        # Safety timer fires SAFETY_CLEAR_SECONDS after the last
        # show_black(); auto-clears if a first-frame signal never
        # arrives. None when no timer is armed.
        self._safety_timer: "threading.Timer | None" = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def show_black(self) -> None:
        """Raise the overlay. Called from the tuner thread on every
        real channel-index change. Restarts the safety timer."""
        with self._lock:
            self._visible = True
        self.request_set_visible.emit(True)
        self._restart_safety_timer()
        _log.debug("transition black overlay raised")

    @Slot()
    def clear_on_first_frame(self) -> None:
        """Drop the overlay if it's up. Idempotent — connected to
        per-frame ``frame_swap_signal`` on mpv + libretro and to
        WebEngineView's LoadSucceededStatus, so it can fire dozens
        of times per second; we only emit + cancel the timer on the
        first call that finds the overlay actually visible."""
        with self._lock:
            if not self._visible:
                return
            self._visible = False
        self.request_set_visible.emit(False)
        self._cancel_safety_timer()
        _log.debug("transition black overlay cleared by first frame")

    # ------------------------------------------------------------------
    # Safety timer
    # ------------------------------------------------------------------

    def _restart_safety_timer(self) -> None:
        self._cancel_safety_timer()
        t = threading.Timer(SAFETY_CLEAR_SECONDS, self._safety_clear)
        t.daemon = True
        t.start()
        self._safety_timer = t

    def _safety_clear(self) -> None:
        with self._lock:
            if not self._visible:
                return
            self._visible = False
        self.request_set_visible.emit(False)
        # Seen on remote TVs when the name lookup of the server took 5 s
        # per file (RES_OPTIONS in krevon_player_qt.py): the channel was
        # fine, only slow to start (2026-12-04). Say what it can be.
        _log.warning(
            "a channel change showed no picture within %.1fs, so the black "
            "cover came off (a slow network or server, or a file that does "
            "not play)",
            SAFETY_CLEAR_SECONDS,
        )

    def _cancel_safety_timer(self) -> None:
        t = self._safety_timer
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass
        self._safety_timer = None
