"""How this Krevon was installed (2026-11-30).

The server comes three ways: the Docker install that ./krevon-server
looks after, and the Mac and Windows Krevon Server apps, which set
KREVON_INSTALL when they start it. Unset means Docker (or a player, or
a developer's checkout). What depends on it: how the owner updates the
server (server_update_check), and whether a Windows machine may be set
up as a server (the setup wizard; the Windows player stays player-only).
"""
from __future__ import annotations

import os

DOCKER = "docker"
MAC_APP = "mac-app"
WINDOWS_APP = "windows-app"
KINDS = (DOCKER, MAC_APP, WINDOWS_APP)


def kind() -> str:
    k = (os.environ.get("KREVON_INSTALL") or "").strip().lower()
    return k if k in KINDS else DOCKER


# The Mac and Windows server apps start Python again when it exits with
# this code (EX_TEMPFAIL): the server asked for a restart, after setup.
# Any other exit of a server the app did not stop is a crash, restarted
# with a growing wait. The Docker image keeps exiting 0: compose's
# restart policy brings it back whatever the code.
RESTART_EXIT_CODE = 75
# The port is taken by another program: the apps say so and try again
# after a minute rather than at once.
PORT_TAKEN_EXIT_CODE = 76


def restart_exit_code() -> int:
    return RESTART_EXIT_CODE if is_server_app() else 0


def restarted_by() -> str:
    """Who starts the server again after it exits for a restart, for the
    log."""
    return ("the Krevon Server app starts it again" if is_server_app()
            else "docker compose recreates it")


def is_server_app() -> bool:
    return kind() in (MAC_APP, WINDOWS_APP)
