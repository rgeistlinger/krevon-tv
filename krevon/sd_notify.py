"""Tell systemd that the Linux player is alive (the service's hang watchdog).

A crashed player is restarted by systemd. A HUNG one — its GUI thread
stuck in a deadlock, a blocking call or a graphics-driver call — used to
sit on a frozen picture until someone power-cycled the TV, because the
process was still there.

A drop-in beside krevon.service (krevon.service.d/50-krevon-watchdog.conf,
installed by install/service_units.sh) makes the service ``Type=notify``
with ``WatchdogSec=``: systemd expects a ``WATCHDOG=1`` datagram on
``$NOTIFY_SOCKET`` at least that often and restarts the player when they
stop. The player sends them from a QTimer on its GUI thread
(krevon_player_qt.py), so a ping proves the Qt event loop is turning.

This module is the protocol only: plain sockets, no Qt, no systemd
library. Without ``$NOTIFY_SOCKET`` (started by hand, or a service without
the drop-in) every call is a silent no-op.
"""
from __future__ import annotations

import os
import socket
from typing import Mapping, MutableMapping, Optional, Union

# How often the player pings. The service file's WatchdogSec= is many
# times this, so one late or dropped ping never matters.
PING_INTERVAL_S = 10.0

# Touched by the drop-in's ExecStopPost when systemd stopped the player
# for a missed watchdog — and only then; read (and removed) at the next
# start so the player's own log says what happened. Inside the install
# folder; the drop-in names it by its full path, because a unit need not
# have a WorkingDirectory.
WATCHDOG_MARKER = "runtime/watchdog_fired"

_ENV_KEYS = ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID")

Address = Union[str, bytes]


def notify_address(value: Optional[str]) -> Optional[Address]:
    """``$NOTIFY_SOCKET`` as an address ``socket.sendto`` accepts.

    systemd gives either a filesystem path or, with a leading ``@``, a
    name in Linux's abstract socket namespace (which the kernel spells
    with a leading NUL byte). Anything else is not a socket we can
    reach: None."""
    if not value:
        return None
    if value[0] == "@":
        if len(value) == 1:
            return None
        return b"\0" + os.fsencode(value[1:])
    if value[0] == "/":
        return value
    return None


def watchdog_marker_path(install_dir: str) -> str:
    return os.path.join(install_dir, *WATCHDOG_MARKER.split("/"))


def watchdog_timeout_s(environ: Mapping[str, str]) -> Optional[float]:
    """The service's WatchdogSec= in seconds, or None when there is no
    watchdog (no ``$WATCHDOG_USEC``).

    ``$WATCHDOG_PID`` is deliberately not compared with our own pid. It
    names the unit's main process, and a unit that starts the player
    through a wrapper script that does not ``exec`` has the wrapper there
    — the player is still the one that has to report. Nothing below the
    player can be confused by it: the variables are taken out of the
    environment (Notifier.from_environment)."""
    try:
        usec = int(environ.get("WATCHDOG_USEC") or 0)
    except (TypeError, ValueError):
        return None
    if usec <= 0:
        return None
    return usec / 1_000_000.0


def ping_interval_s(timeout_s: Optional[float]) -> Optional[float]:
    """Seconds between pings for a given watchdog timeout: PING_INTERVAL_S,
    or a quarter of the timeout if someone set a short one. None when
    there is no watchdog to feed."""
    if not timeout_s or timeout_s <= 0:
        return None
    return max(1.0, min(PING_INTERVAL_S, timeout_s / 4.0))


class Notifier:
    """Sends state datagrams to systemd. Never raises, never blocks."""

    def __init__(self, address: Optional[Address] = None,
                 watchdog_s: Optional[float] = None) -> None:
        self._address = address
        self._sock: Optional[socket.socket] = None
        self.watchdog_s = watchdog_s if address is not None else None

    @classmethod
    def from_environment(cls, environ: Optional[MutableMapping[str, str]] = None,
                         unset: bool = True) -> "Notifier":
        """Read ``$NOTIFY_SOCKET`` / ``$WATCHDOG_USEC``. With ``unset`` the
        variables are then removed, so the processes the player starts
        (its API server, the web-page helpers) do not inherit a socket
        that is only meant for the player itself. The drop-in relies on
        this: it has NotifyAccess=all, so whoever holds the socket would
        be believed."""
        env = os.environ if environ is None else environ
        address = notify_address(env.get("NOTIFY_SOCKET"))
        timeout = watchdog_timeout_s(env)
        if unset:
            for key in _ENV_KEYS:
                env.pop(key, None)
        return cls(address, timeout)

    @property
    def enabled(self) -> bool:
        return self._address is not None

    @property
    def ping_interval_s(self) -> Optional[float]:
        """Seconds between pings; None without a socket. With a socket
        but no watchdog (WatchdogSec=0 in a drop-in) the player still
        pings: if the watchdog is switched back on while it runs, systemd
        has been hearing from it all along."""
        if self._address is None:
            return None
        return ping_interval_s(self.watchdog_s) or PING_INTERVAL_S

    def send(self, message: str) -> bool:
        """One datagram. False when there is no socket or the send failed
        (a full queue, systemd gone): the next ping simply tries again."""
        if self._address is None:
            return False
        try:
            if self._sock is None:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                # Called on the GUI thread: a busy systemd must not be
                # able to stall the picture.
                sock.setblocking(False)
                self._sock = sock
            self._sock.sendto(message.encode("utf-8"), self._address)
            return True
        except (OSError, AttributeError):   # AttributeError: no AF_UNIX here
            return False

    def ready(self) -> bool:
        """Start-up is finished (Type=notify waits for this)."""
        return self.send("READY=1")

    def ping(self) -> bool:
        """Still alive."""
        return self.send("WATCHDOG=1")


def take_watchdog_marker(path: str) -> Optional[float]:
    """When the previous run was ended by the watchdog: the time it
    happened (epoch seconds — the marker's own timestamp), and the marker
    is removed so it is reported once. None otherwise. Never raises."""
    try:
        when = os.path.getmtime(path)
    except OSError:
        return None
    try:
        os.remove(path)
    except OSError:
        pass
    return when
