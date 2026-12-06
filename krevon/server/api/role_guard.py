"""
Role guard — gate admin write endpoints when this box is running as a
player. Player boxes read a synced copy of the master's DB; allowing
them to write would create divergent state across the household. The
guard returns 403 with a clear message pointing the caller at the
master's URL so the Mac app / web portal can guide the user.

Usage in an endpoint:

    from krevon.server.api.role_guard import require_master

    @router.post("/some/admin/action")
    async def some_admin_action(...):
        require_master()
        # ...existing implementation...

The check is intentionally a function call rather than a decorator so
endpoints that mix admin and read behavior can guard only the write
branch (e.g., GET stays open, POST gets gated).
"""

import logging

from fastapi import HTTPException
from krevon.station_manager import StationManager

_log = logging.getLogger("Krevon.role_guard")

def is_player() -> bool:
    """True if main_config.json sets role=player.

    Fails CLOSED: if StationManager fails to initialize or the role
    cannot be determined for any reason, we treat the box as a player.
    The alternative (return False, defaulting to "master/standalone")
    means a corrupt config silently grants admin write capability —
    exactly the wrong direction. Returning True here means admin write
    endpoints will reject with a clear 403 until config is healthy
    again. Read endpoints stay open either way (no guard applied).

    Previously cached by id(server_conf) to avoid the StationManager()
    Borg lookup + dict access on every write request. The cache was
    fragile: if anything ever mutated server_conf in place rather than
    reassigning the whole dict, we'd serve a stale role indefinitely.
    Dropped the cache — StationManager() is a Borg singleton (no
    reconstruction cost) and `dict.get` is sub-microsecond. Net cost
    is unmeasurable; correctness is much harder to break.
    """
    try:
        return StationManager().server_conf.get("role") == "player"
    except Exception as e:
        _log.warning(
            "is_player(): StationManager unavailable (%s); "
            "failing closed — treating box as player to deny writes.",
            e,
        )
        return True


def require_master() -> None:
    """Raise 403 if this box is a player. Master/standalone proceeds."""
    if not is_player():
        return
    # is_player() can return True either because role=player legitimately
    # or because we failed closed on a config error. In the latter case
    # server_conf may itself be unreadable, so wrap the URL lookup too.
    try:
        master_url = StationManager().server_conf.get("master_url") or "(server URL not configured)"
    except Exception:
        master_url = "(config unavailable)"
    raise HTTPException(
        status_code=403,
        detail=(
            "This is a read-only player box. Admin actions must be "
            f"performed on the Krevon server at {master_url}."
        ),
    )


def is_headless_master() -> bool:
    """True if role=master (the headless admin server with no local player).

    Distinct from "standalone" which DOES have a local player. A headless
    master has no MPV running to consume player_command_queue messages,
    so any endpoint that queues a play/key command would charge credits
    or trigger side effects without actually playing anything.

    Like is_player(), fails CLOSED on config errors — better to refuse a
    play attempt with a clear error than to silently charge a credit and
    play nothing.
    """
    try:
        return StationManager().server_conf.get("role") == "master"
    except Exception as e:
        _log.warning(
            "is_headless_master(): StationManager unavailable (%s); "
            "failing closed — refusing player-required actions.",
            e,
        )
        return True


def require_local_player() -> None:
    """Raise 403 if this box has no local MPV (role=master headless).

    Use on endpoints that queue commands to player_command_queue — they
    need a player process to consume them. Standalone and player boxes
    both have local players; only role=master is headless.
    """
    if not is_headless_master():
        return
    raise HTTPException(
        status_code=403,
        detail=(
            "This is a headless master server with no local TV player. "
            "Playback commands must be sent to a player box, not the master."
        ),
    )
