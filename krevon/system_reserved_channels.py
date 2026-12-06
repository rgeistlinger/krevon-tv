"""Reserved channel registry.

Some channels are owned by the system, not the user:
  - ch 1   → Guide          (auto-provisioned by guide_bootstrap)
  - ch 2   → Weather        (auto-provisioned by weather_bootstrap)
  - ch 3   → PPV browse     (auto-provisioned by ppv_bootstrap)
  - ch 4   → Games browse   (auto-provisioned by game_rentals_pool)
  - ch 5   → TV Shows       (auto-provisioned by tvshows_bootstrap;
                              the on-demand library hub)
  - ch 6   → Krevon Music   (music_bootstrap; 97 until 2026-11-28), ch 99 → Studio
                              (studio_bootstrap)
  - whatever an installed add-on reserved (krevon/addons.py)
  - games_rentals.slot_channel_base..+N → emulator rental slots
                              (auto-provisioned by game_rentals_pool)

These channel numbers must not be:
  - assignable to user-created stations (POST /stations)
  - changeable on the auto-provisioned station (PUT /stations/{name}
    refuses channel_number edits when the existing station already
    sits on a reserved channel)

The frontend also queries the registry via GET /system/reserved-
channels so the station form can disable the channel input + show a
"Locked — system-reserved" hint instead of pretending the user can
edit it and surfacing a 400 on save.

Callers should use ``reserved_channels()`` (a dict keyed by channel
number with a human-readable reason) rather than reaching into each
bootstrap module — the games-rentals slot band is dynamic on the
operator's `systems` list + cap, so the snapshot has to be computed
at request time, not import time.
"""

from __future__ import annotations

import logging
from typing import Dict

_log = logging.getLogger("Krevon.reserved_channels")


def reserved_channels() -> Dict[int, str]:
    """Return {channel_number: reason} for every channel the system
    owns right now. Cheap to call (a few dict reads + a list walk),
    safe to call on every POST/PUT.

    Defensive: each contributor is wrapped so a misconfigured config
    block can't take the whole admin API down. A logged warning is
    enough — the user will still be blocked from creating duplicates
    on those channels by the existing uniqueness check.
    """
    out: Dict[int, str] = {}

    # Guide (always ch 1).
    try:
        from krevon import guide_bootstrap
        out[guide_bootstrap.GUIDE_CHANNEL] = "Guide"
    except Exception as e:
        _log.warning("guide_bootstrap unavailable: %s", e)

    # PPV browse (always ch 3).
    try:
        from krevon import ppv_bootstrap
        out[ppv_bootstrap.PPV_CHANNEL] = "PPV"
    except Exception as e:
        _log.warning("ppv_bootstrap unavailable: %s", e)

    # Krevon Weather (always ch 2). Same reservation pattern as PPV.
    try:
        from krevon import weather_bootstrap
        out[weather_bootstrap.WEATHER_CHANNEL] = "Weather"
    except Exception as e:
        _log.warning("weather_bootstrap unavailable: %s", e)
        out[2] = "Weather"

    # TV Shows (ch 5 since 2026-11-28 — it took the retired DVD
    # channel's spot; was ch 96).
    try:
        from krevon import tvshows_bootstrap
        out[tvshows_bootstrap.TVSHOWS_CHANNEL] = "TV Shows"
    except Exception as e:
        _log.warning("tvshows_bootstrap unavailable: %s", e)
        out[5] = "TV Shows"

    # On-demand system channels: 6 Krevon Music · 99 Studio. Reserved
    # even while a feature flag hides the channel.
    try:
        from krevon import music_bootstrap
        out[music_bootstrap.MUSIC_CHANNEL] = music_bootstrap.MUSIC_NETWORK_NAME
    except Exception as e:
        _log.warning("music_bootstrap unavailable: %s", e)
        out[6] = "Music"
    try:
        from krevon import studio_bootstrap
        out[studio_bootstrap.STUDIO_CHANNEL] = "Studio"
    except Exception as e:
        _log.warning("studio_bootstrap unavailable: %s", e)
        out[99] = "Studio"

    # Games browse + every slot in every configured system. Slot
    # bands are dynamic — they expand when the operator adds a new
    # system to games_rentals.systems.
    try:
        from krevon import game_rentals_pool
        from krevon.station_manager import StationManager
        cfg = game_rentals_pool.load_pool_config(StationManager().server_conf)
        if cfg is not None:
            out[int(cfg["browse_channel"])] = "Games browse"
            for system, slot_idx, channel in game_rentals_pool.all_slot_channels(cfg):
                out[int(channel)] = f"{system.upper()} rental slot {slot_idx}"
    except Exception as e:
        _log.warning("game_rentals_pool reservation snapshot failed: %s", e)

    # Channels an installed add-on keeps for itself. A built-in channel
    # keeps its number if the two ever name the same one.
    try:
        from krevon import addons
        for channel, why in addons.registry().reserved_channels().items():
            out.setdefault(int(channel), why)
    except Exception as e:
        _log.warning("add-on channel reservations unavailable: %s", e)

    return out


def is_reserved(channel: int) -> bool:
    """Convenience predicate."""
    return int(channel) in reserved_channels()


def reason(channel: int) -> str:
    """Human-readable reason for the lock, or empty string if the
    channel isn't reserved. Used in error detail strings."""
    return reserved_channels().get(int(channel), "")
