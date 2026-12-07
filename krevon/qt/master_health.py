"""Master reachability poll for the Linux Qt player.

Polls master's ``/system/health`` on a daemon thread; emits a Qt
signal whenever the reachable/unreachable state flips. Powers the
``masterDownOverlay`` in Player.qml — Mac player parity.

Design notes
------------
- Standalone deployments (role != ``player`` OR no ``master_url`` in
  server_conf) never start the poll thread + the overlay stays
  hidden.
- HTTP timeouts kept short (~3s per probe) so a brief flap doesn't
  cause the overlay to show late or stay up longer than necessary.
- N-of-N consecutive failures debounce the "show overlay" decision
  so a single dropped packet doesn't flash the overlay across the
  TV. A single success collapses it back instantly — once master
  answers we trust it.
"""
from __future__ import annotations

import platform
import logging
import threading
import time
from typing import Optional
from urllib.error import URLError
from urllib.request import Request, urlopen

from PySide6.QtCore import QObject, Signal

_log = logging.getLogger("Krevon.qt.master_health")


# Poll cadence + debounce. Tuned for "user notices loss of master
# within ~10s, recovery shown the moment master replies again."
POLL_INTERVAL_SECONDS = 5.0
HTTP_TIMEOUT_SECONDS = 3.0
FAILURES_BEFORE_SHOW = 2  # 2× POLL_INTERVAL = ~10s of silence


class MasterHealthMonitor(QObject):
    """Daemon thread + Qt signal that emits master-reachability
    state transitions. Wire up in krevon_player_qt.py:

        monitor = MasterHealthMonitor(master_url=...)
        monitor.master_reachable.connect(on_master_state)
        monitor.start()

    ``on_master_state(reachable: bool)`` runs on the GUI thread
    courtesy of Qt's auto-connection (Direct when same thread,
    Queued when crossing).
    """

    # True = master answered /system/health; False = unreachable
    # past the debounce window. Emitted ONLY on transitions.
    master_reachable = Signal(bool)

    def __init__(self, master_url: str, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._master_url = master_url.rstrip("/")
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Tri-state: None at startup (no signal emitted yet), True/False
        # after first transition. Lets us emit the very first state
        # change cleanly — e.g. boot with master already down emits
        # False once the failure threshold is crossed; boot with master
        # up never emits anything until it goes down later.
        self._reachable: Optional[bool] = None
        self._consecutive_failures = 0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="Krevon-MasterHealth",
            daemon=True,
        )
        self._thread.start()
        _log.info(
            "master health monitor started (url=%s, interval=%.1fs)",
            self._master_url, POLL_INTERVAL_SECONDS,
        )

    def stop(self) -> None:
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        self._thread = None

    # ----------------------------------------------------------------
    # Internal
    # ----------------------------------------------------------------

    def _poll_loop(self) -> None:
        # Stagger the first probe a touch so we don't fire it before
        # the rest of the player has finished booting (the user's
        # first paint shouldn't have a "master down" flash if master
        # is just slow to wake).
        time.sleep(2.0)
        while not self._stop_event.is_set():
            ok = self._probe_once()
            if ok:
                self._consecutive_failures = 0
                if self._reachable is not True:
                    self._reachable = True
                    self.master_reachable.emit(True)
                    _log.info("master reachable")
            else:
                self._consecutive_failures += 1
                if (self._consecutive_failures >= FAILURES_BEFORE_SHOW
                        and self._reachable is not False):
                    self._reachable = False
                    self.master_reachable.emit(False)
                    _log.warning(
                        "master unreachable (%d consecutive failures)",
                        self._consecutive_failures,
                    )
            # sleep in small chunks so stop() exits promptly
            slept = 0.0
            while slept < POLL_INTERVAL_SECONDS:
                if self._stop_event.is_set():
                    return
                time.sleep(0.5)
                slept += 0.5

    # /system/ping answers from the master's event loop and touches
    # nothing; /system/health (masters before 2026-12-05) measures disk,
    # logs and backups first, and was slow to answer while the master
    # filed a new show. An older master answers ping with 404: health then.
    _path = "/system/ping"

    def _probe_once(self) -> bool:
        url = f"{self._master_url}{self._path}"
        try:
            # Explicit User-Agent — Cloudflare's bot-score
            # filtering on free/Tunnel-fronted sites 403s the
            # default Python-urllib/3.x UA, so a player behind a
            # CF tunnel saw the overlay flash "Lost connection"
            # despite the master being healthy. Identifying the
            # client (Krevon-Player) gets a clean pass.
            # X-Krevon-Player-Host gives master a stable label
            # for the Clients page so we show up by hostname,
            # not just IP. (Caught 2026-05-13 during CF Tunnel
            # migration; presence-tracking added later same day.)
            import socket as _socket
            try:
                _hostname = _socket.gethostname()
            except Exception:
                _hostname = ""
            req = Request(
                url,
                method="GET",
                headers={
                    "User-Agent": f"Krevon-Player/1.0 ({_hostname or 'player'}; {platform.system()})",
                    "X-Krevon-Player-Host": _hostname,
                },
            )
            with urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                return 200 <= resp.status < 300
        except URLError as e:
            # An older master answers 404, or 421 to a host name it doesn't
            # trust yet (it lets /system/health through): use health, but
            # only once health has answered (review 2026-12-05).
            if getattr(e, "code", None) in (404, 421) and self._path != "/system/health":
                ping, self._path = self._path, "/system/health"
                if self._probe_once():
                    _log.info("master answered /system/ping with %s; checking /system/health",
                              e.code)
                    return True
                self._path = ping
                return False
            _log.debug("master probe URLError: %s", e)
            return False
        except Exception as e:
            _log.debug("master probe %s: %s", type(e).__name__, e)
            return False
