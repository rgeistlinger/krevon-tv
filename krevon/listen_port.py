"""The port this server listens on: --port when it was started with one
(the Mac and Windows server apps pass it), else main_config.json's
server_port, else 7979. The setup banner and Bonjour said 7979 while
the server listened on --port (2026-11-30, the first native start)."""
from __future__ import annotations

import os

ENV = "KREVON_LISTEN_PORT"
DEFAULT = 7979
# A TV's own API (its portal, its remote, its setup) starts on 7978, so a
# server and a player can share one computer with the server on the 7979
# every TV and browser expects (2026-11-30: servers keep the 7979
# default; players take a different one).
# Only a player with no settings yet: one that was set up keeps its port.
PLAYER_DEFAULT = 7978
PROCESS_ENV = "KREVON_PROCESS"


def is_player_process() -> bool:
    """The TV app (krevon_player_qt.py and its API process), not a server."""
    return os.environ.get(PROCESS_ENV) == "player"


def default_port() -> int:
    return PLAYER_DEFAULT if is_player_process() else DEFAULT


def remember(port) -> None:
    """Called by headless_server.py with --port, for the rest of this
    process."""
    if port:
        os.environ[ENV] = str(int(port))


def of_settings(raw) -> int:
    """The port a player's main_config.json (as read from disk, None or
    {} when there is none) says it listens on: its server_port; 7979 when
    the file has none (the settings' default); the players' port when
    there are no settings yet."""
    if not raw:
        return default_port()
    try:
        return int(raw.get("server_port") or DEFAULT)
    except (TypeError, ValueError, AttributeError):
        return DEFAULT


def port(conf=None) -> int:
    v = os.environ.get(ENV)
    if v and v.isdigit():
        return int(v)
    try:
        return int((conf or {}).get("server_port") or default_port())
    except (TypeError, ValueError):
        return default_port()
