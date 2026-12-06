"""Game Rentals — pre-allocated slot pool infrastructure (M-GR-1).

Maintains a stable channel topology for the rentals system:

- One "Games" browse channel (network_type: web) that loads the
  TV-side library browse page.
- N rental slots per system (network_type: emulator), created hidden
  with no ROM. When a rental is claimed, master patches the slot's
  station config to set ``emulator_rom`` + flips ``hidden=false`` +
  renames the station to the rented game's title. On check-in, the
  reverse: clear ``emulator_rom``, restore ``hidden=true``, restore
  the placeholder name.

Why a stable pool (decision #9 in the kickoff)
----------------------------------------------
Dynamic station creation/destruction at rent time would require
config-file writes to hit every player on every rent — a sync race
nightmare with N players. With a pre-allocated pool the channel
*set* never changes; only the per-slot config mutates, and players
already pull config snapshots on a fixed cadence + on /system/sync-
from-master.

Configuration
-------------
``confs/main_config.json``::

    {
      "games_rentals": {
        "browse_channel": 900,
        "slot_channel_base": 901,
        "max_slots_per_system": 5,
        "systems": ["nes", "snes", "genesis"]
      }
    }

If the ``games_rentals`` block is absent, ``ensure_slot_stations()``
is a no-op — game rentals stay disabled.

Slot allocation
---------------
Slots are assigned contiguously per the order in the ``systems``
list. With the example above:

  ch 901-905  → NES slots 1-5
  ch 906-910  → SNES slots 1-5
  ch 911-915  → Genesis slots 1-5

Adding a new system later appends (genesis stays put, the new
system gets the next free band). Removing or reordering systems
WILL renumber slots — explicitly out of scope for v1; if it ever
matters we'll persist a slot↔system map.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from krevon.station_io import StationIO

_log = logging.getLogger("Krevon.game_rentals_pool")


# Sentinel values used when a slot is idle. The ROM dir points to a
# nonexistent path on purpose — the slot is hidden from the guide
# so this should never actually be tuned to. If somebody manually
# punches in the slot channel, the emulator runner will fail to find
# the ROM and report an error, which is acceptable v1 behavior.
_IDLE_NETWORK_NAME_FMT = "Game Rental Slot {idx}"   # {idx} = 1-based slot number per system, e.g. "Game Rental Slot 1"
_IDLE_GUIDE_DESC = "Idle game rental slot — hidden until a game is checked out"
_IDLE_ROM_DIR_SENTINEL = "/dev/null/_game_rental_idle_slot"

# Station network_name slug for the browse channel — must match what
# the page expects when it's served via PortalProxy.
_BROWSE_NETWORK_NAME = "Games"


def load_pool_config(main_config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Read the ``games_rentals`` block from a loaded main_config dict.

    Returns the normalized config (with defaults applied) if rentals
    are configured at all, or None if the operator hasn't opted in.

    Validation is lax — bad shapes log a warning + disable rentals
    rather than crashing the server. Rentals are an opt-in feature;
    a typo shouldn't take master down.
    """
    if not isinstance(main_config, dict):
        return None
    raw = main_config.get("games_rentals")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        _log.warning("main_config.games_rentals is not an object; ignoring.")
        return None

    try:
        browse_channel = int(raw.get("browse_channel", 900))
        slot_base = int(raw.get("slot_channel_base", 901))
        max_per_system = int(raw.get("max_slots_per_system", 5))
        systems = raw.get("systems") or []
        if not isinstance(systems, list):
            raise ValueError("'systems' must be a list")
        systems = [str(s).strip().lower() for s in systems if isinstance(s, str) and s.strip()]
    except (TypeError, ValueError) as e:
        _log.warning("Invalid games_rentals config (%s); rentals disabled.", e)
        return None

    if max_per_system < 1:
        _log.warning("max_slots_per_system must be >= 1; rentals disabled.")
        return None
    if not systems:
        _log.info("games_rentals configured but 'systems' is empty; nothing to provision.")
        # Still return the config so the browse channel gets created
        # (operator can add systems later without re-bootstrap).

    # Sanity: total slots must fit before channel 999.
    total_slots = max_per_system * max(len(systems), 0)
    last_slot = slot_base + total_slots - 1 if total_slots else slot_base - 1
    if last_slot > 999:
        _log.warning(
            "games_rentals: %d total slots starting at ch %d would extend to ch %d, past 999. "
            "Reduce systems list or max_slots_per_system.",
            total_slots, slot_base, last_slot,
        )
        return None
    if browse_channel < 1 or browse_channel > 999:
        _log.warning("games_rentals.browse_channel %d outside 1-999; rentals disabled.", browse_channel)
        return None

    # Optional absolute master URL for the browse channel's web_url.
    # When set (e.g. "http://192.168.1.50:7979"), the Games browse
    # station's web_url becomes "<base>/static/games_tv_browse.html"
    # so the page is loaded DIRECTLY from master inside the player's
    # webview — origin = master, same-origin XHR for /games/* and
    # /library/* "just works" without cross-origin CORS gymnastics.
    # When not set, falls back to a relative path which only works
    # on master + on players whose webview rebases /static/* to
    # master (e.g. via PortalProxy). Mac KrevonPlayer.app currently
    # does NOT do that rebase, so set this on any deploy that needs
    # to drive the page from a Mac player.
    browse_base_url = raw.get("browse_base_url") or ""
    if browse_base_url:
        if not isinstance(browse_base_url, str):
            _log.warning("games_rentals.browse_base_url not a string; ignoring.")
            browse_base_url = ""
        else:
            browse_base_url = browse_base_url.rstrip("/")

    return {
        "browse_channel": browse_channel,
        "slot_channel_base": slot_base,
        "max_slots_per_system": max_per_system,
        "systems": systems,
        "browse_base_url": browse_base_url,
    }


def slot_channel_for(config: Dict[str, Any], system: str, slot_index_1based: int) -> Optional[int]:
    """Compute the channel number for the (system, slot_index) pair
    using the pool's contiguous-band assignment. Returns None if the
    system isn't in the pool's systems list or slot_index is out of
    range. Pure function — no I/O."""
    systems = config.get("systems") or []
    base = int(config.get("slot_channel_base", 901))
    cap = int(config.get("max_slots_per_system", 5))
    system = (system or "").strip().lower()
    if system not in systems:
        return None
    if slot_index_1based < 1 or slot_index_1based > cap:
        return None
    sys_offset = systems.index(system) * cap
    return base + sys_offset + (slot_index_1based - 1)


def slot_channels_for_system(config: Dict[str, Any], system: str) -> List[int]:
    """All slot channel numbers belonging to one system, in order."""
    cap = int(config.get("max_slots_per_system", 5))
    out: List[int] = []
    for i in range(1, cap + 1):
        ch = slot_channel_for(config, system, i)
        if ch is not None:
            out.append(ch)
    return out


def all_slot_channels(config: Dict[str, Any]) -> List[Tuple[str, int, int]]:
    """Every slot in the pool as (system, slot_index_1based, channel)."""
    out: List[Tuple[str, int, int]] = []
    for sys in config.get("systems") or []:
        for i, ch in enumerate(slot_channels_for_system(config, sys), start=1):
            out.append((sys, i, ch))
    return out


def _idle_slot_config(channel: int, system: str, slot_index_1based: int) -> Dict[str, Any]:
    """Construct an idle slot's full station config dict (the value
    written to confs/<network_name>.json)."""
    network_name = _IDLE_NETWORK_NAME_FMT.format(idx=slot_index_1based)
    # Suffix the system so two systems' "Slot 1" names don't collide
    # — station names must be globally unique on master.
    network_name = f"{network_name} ({system.upper()})"
    return {
        "station_conf": {
            "network_name": network_name,
            "channel_number": channel,
            "network_type": "emulator",
            "emulator_system": system,
            "emulator_rom_dir": _IDLE_ROM_DIR_SENTINEL,
            "guide_description": _IDLE_GUIDE_DESC,
            "hidden": True,
        }
    }


def _browse_station_config(channel: int, browse_base_url: str = "") -> Dict[str, Any]:
    """Browse channel — webchannel that loads the TV-side library
    browse page. When browse_base_url is configured (recommended for
    any deploy with Mac players), the URL is absolute so the page
    is loaded directly from master and all rental writes are
    same-origin. When empty, the path is relative and only works on
    master / on players whose webview rebases /static/*."""
    base = (browse_base_url or "").rstrip("/")
    # Cache-bust query param. The WKWebView on Mac player aggressively
    # caches pages by URL — and since web station URLs are static config,
    # a deploy of the page can stay invisible to running players for
    # hours. Bumping `v=` forces a fresh fetch on next channel-load.
    # Bump this when shipping a games_tv_browse.html change you need
    # players to pick up immediately.
    cache_bust = "v=20260501a"
    suffix = f"/static/games_tv_browse.html?{cache_bust}"
    web_url = f"{base}{suffix}" if base else suffix
    return {
        "station_conf": {
            "network_name": _BROWSE_NETWORK_NAME,
            "channel_number": channel,
            "network_type": "web",
            "web_url": web_url,
            "guide_description": "Browse the game library and check out a game.",
        }
    }


def ensure_slot_stations(main_config: Dict[str, Any]) -> Dict[str, Any]:
    """Idempotently create the browse + slot stations on disk based
    on the games_rentals config. Existing files are left alone (so
    operator edits to a slot don't get clobbered on next master
    start). Returns a summary dict for logging.

    Safe to call multiple times. No-op if rentals aren't configured.
    """
    cfg = load_pool_config(main_config)
    if cfg is None:
        return {"status": "disabled", "created": 0, "skipped": 0}

    sio = StationIO()
    # Snapshot existing stations so save_station_config's uniqueness
    # check has a starting set. We don't pass the live StationManager
    # list because at startup time the pool hook may run before
    # StationManager finishes loading.
    existing_configs = sio.load_and_process_all_stations()

    created = 0
    skipped = 0
    errors: List[str] = []

    # Browse channel
    browse_ch = cfg["browse_channel"]
    if not _station_exists_on_channel(existing_configs, browse_ch):
        try:
            ok, msg, _ = sio.save_station_config(
                _BROWSE_NETWORK_NAME,
                _browse_station_config(browse_ch, cfg.get("browse_base_url") or ""),
                existing_configs,
                is_update=False,
            )
            if ok:
                created += 1
                _log.info("Created Games browse station on ch %d", browse_ch)
            else:
                errors.append(f"browse ch {browse_ch}: {msg}")
        except Exception as e:
            errors.append(f"browse ch {browse_ch}: {e}")
    else:
        skipped += 1

    # Per-system slots
    for system, slot_idx, channel in all_slot_channels(cfg):
        if _station_exists_on_channel(existing_configs, channel):
            skipped += 1
            continue
        slot_cfg = _idle_slot_config(channel, system, slot_idx)
        net_name = slot_cfg["station_conf"]["network_name"]
        try:
            ok, msg, _ = sio.save_station_config(
                net_name, slot_cfg, existing_configs, is_update=False,
            )
            if ok:
                created += 1
                _log.info("Created idle %s rental slot %d on ch %d", system.upper(), slot_idx, channel)
                # Refresh local snapshot so subsequent uniqueness
                # checks see the just-created station.
                existing_configs.append(slot_cfg["station_conf"])
            else:
                errors.append(f"slot ch {channel}: {msg}")
        except Exception as e:
            errors.append(f"slot ch {channel}: {e}")

    summary = {
        "status": "ok",
        "browse_channel": browse_ch,
        "systems": cfg["systems"],
        "max_slots_per_system": cfg["max_slots_per_system"],
        "created": created,
        "skipped": skipped,
        "errors": errors,
    }
    if errors:
        _log.warning("Pool ensure had %d errors: %s", len(errors), errors)
    _log.info(
        "Game rentals pool: created=%d skipped=%d (%d slots across %d systems)",
        created, skipped,
        cfg["max_slots_per_system"] * len(cfg["systems"]),
        len(cfg["systems"]),
    )
    # Reload StationManager if anything was actually written so the
    # new files are visible to live API requests without a process
    # restart. See ppv_bootstrap.py for full rationale (bootstraps
    # run AFTER StationManager init in headless_server.py).
    if created > 0:
        try:
            from krevon.station_manager import StationManager
            StationManager()._reload_stations()
        except Exception as _re:
            _log.warning("StationManager reload after game rentals bootstrap failed: %s", _re)
    return summary


def _station_exists_on_channel(existing_configs: List[Dict[str, Any]], channel: int) -> bool:
    """True if any loaded station already occupies this channel."""
    for s in existing_configs:
        try:
            if int(s.get("channel_number")) == channel:
                return True
        except (TypeError, ValueError):
            continue
    return False


# ---------------------------------------------------------------------
# Slot mutation — patches a slot's station config when a rental
# claims it (and reverts when checked back in). Called from
# game_rentals_io's atomic claim/return paths after the DB row is
# committed, so the on-disk station state always reflects the DB
# state of truth.
# ---------------------------------------------------------------------

import os as _os


def _find_station_file_by_channel(channel: int) -> Optional[str]:
    """Locate the confs/<file>.json that owns this channel. Used to
    rewrite the slot in place rather than guessing the filename
    from the network_name (which we rename during claim)."""
    sio = StationIO()
    confs_dir = sio.confs_dir
    if not _os.path.isdir(confs_dir):
        return None
    for name in _os.listdir(confs_dir):
        if not name.endswith(".json") or name in ("main_config.json", "genres.json"):
            continue
        path = _os.path.join(confs_dir, name)
        try:
            import json as _json
            with open(path, "r", encoding="utf-8") as f:
                data = _json.load(f)
            sc = data.get("station_conf") or {}
            if int(sc.get("channel_number") or -1) == channel:
                return path
        except Exception:
            continue
    return None


def _slot_index_for_channel(config: Dict[str, Any], channel: int) -> Optional[int]:
    """Reverse-map a channel number back to its (system, slot_index)
    pair using the contiguous-band assignment. Used to restore the
    placeholder name on check-in."""
    for system, idx, ch in all_slot_channels(config):
        if ch == channel:
            return idx
    return None


def _system_for_channel(config: Dict[str, Any], channel: int) -> Optional[str]:
    for system, _idx, ch in all_slot_channels(config):
        if ch == channel:
            return system
    return None


# Operator-set station fields that should survive the rental
# provision-and-release cycle. The slot is the "vessel" the operator
# customizes (channel logo, color choices); the rented game is just
# transient content. Anything in this list gets harvested from the
# existing station file before claim/release rewrites it, then
# carried into the new config so the operator's choices persist.
#
# DO NOT add identity / content fields here (network_name, channel_
# number, network_type, emulator_*, guide_description, image_url,
# hidden) — those are what claim/release legitimately overwrite.
_PRESERVED_OPERATOR_FIELDS = (
    "channel_logo",
)


def _read_existing_station_conf(path: str) -> Dict[str, Any]:
    """Best-effort read of the existing station_conf dict. Returns {}
    if the file doesn't exist or is unreadable; never raises so
    rental claim/release can proceed even on a torn / fresh file."""
    try:
        import json as _json
        with open(path, "r", encoding="utf-8") as f:
            doc = _json.load(f)
        if isinstance(doc, dict):
            sc = doc.get("station_conf")
            if isinstance(sc, dict):
                return sc
    except Exception:
        pass
    return {}


def _carry_operator_fields(existing_conf: Dict[str, Any],
                           new_conf: Dict[str, Any]) -> None:
    """Copy any _PRESERVED_OPERATOR_FIELDS present in existing_conf
    into new_conf. Mutates new_conf in place."""
    for key in _PRESERVED_OPERATOR_FIELDS:
        if key in existing_conf and existing_conf[key] not in (None, ""):
            new_conf[key] = existing_conf[key]


def claim_slot_station(slot_channel: int, library_entry: Dict[str, Any]) -> None:
    """Patch the slot's confs/<file>.json so the next station-config
    load (master + players via /system/sync-from-master) sees the
    rental. Sets emulator_rom to the ROM path, flips hidden=false,
    renames the station to the rented game's title, and parks the
    cover art / description on the station so the guide reflects
    what's actually playable.

    Operator-set fields (channel_logo, etc — see
    _PRESERVED_OPERATOR_FIELDS) are read off the existing slot file
    and re-written into the new claim conf so a logo set on the idle
    slot survives the rental. Same harvest happens on release back
    to idle.

    Caller is responsible for atomicity at the DB layer (the slot
    is claimed in game_rentals_io.claim_slot under a lock); this
    helper just writes the file. Master's StationManager hot-
    reloads it at the next snapshot boundary; players pull on
    /system/sync-from-master.
    """
    path = _find_station_file_by_channel(slot_channel)
    if path is None:
        raise RuntimeError(f"No station file found for channel {slot_channel}")

    realpath = library_entry.get("realpath")
    if not realpath or not isinstance(realpath, str):
        raise RuntimeError(f"library_entry {library_entry.get('id')} has no realpath")
    title = (library_entry.get("title") or "").strip() or "Game Rental"
    system = (library_entry.get("system") or "").strip().lower()
    description = (library_entry.get("description") or "").strip()
    image_url = (library_entry.get("image_url") or "").strip()

    rom_dir = _os.path.dirname(realpath) or "/"
    rom_file = _os.path.basename(realpath)

    existing_conf = _read_existing_station_conf(path)

    inner = {
        "network_name": title,
        "channel_number": int(slot_channel),
        "network_type": "emulator",
        "emulator_system": system,
        "emulator_rom_dir": rom_dir,
        "emulator_rom": rom_file,
        "guide_description": description or f"Rented from the game library.",
        "hidden": False,
    }
    if image_url:
        # Some guide renderers consume image_url for cover art on
        # the now-showing display. Harmless to set even if not
        # used by every renderer.
        inner["image_url"] = image_url
    _carry_operator_fields(existing_conf, inner)
    new_conf = {"station_conf": inner}

    import json as _json
    import tempfile as _tempfile
    fd, tmp = _tempfile.mkstemp(prefix=_os.path.basename(path) + ".", suffix=".tmp",
                                dir=_os.path.dirname(path))
    try:
        with _os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            _json.dump(new_conf, f, indent=2)
        _os.chmod(tmp, 0o644)   # mkstemp makes 0600
        _os.replace(tmp, path)
    except Exception:
        try: _os.remove(tmp)
        except OSError: pass
        raise


def release_slot_station(slot_channel: int, main_config: Dict[str, Any]) -> None:
    """Revert a slot's confs/<file>.json to its idle placeholder.
    Called from game_rentals_io.return_rental after the DB row
    flips to 'returned'.

    Operator-set fields (channel_logo, etc — see
    _PRESERVED_OPERATOR_FIELDS) are harvested off the in-rental conf
    and re-written into the idle conf so the operator's choices
    survive the return. Symmetric with claim_slot_station's harvest.
    """
    cfg = load_pool_config(main_config)
    if cfg is None:
        raise RuntimeError("games_rentals not configured")
    system = _system_for_channel(cfg, slot_channel)
    slot_idx = _slot_index_for_channel(cfg, slot_channel)
    if system is None or slot_idx is None:
        raise RuntimeError(f"channel {slot_channel} is not in the rental pool")

    path = _find_station_file_by_channel(slot_channel)
    if path is None:
        raise RuntimeError(f"No station file found for channel {slot_channel}")

    existing_conf = _read_existing_station_conf(path)
    idle = _idle_slot_config(slot_channel, system, slot_idx)
    _carry_operator_fields(existing_conf, idle["station_conf"])

    import json as _json
    import tempfile as _tempfile
    fd, tmp = _tempfile.mkstemp(prefix=_os.path.basename(path) + ".", suffix=".tmp",
                                dir=_os.path.dirname(path))
    try:
        with _os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            _json.dump(idle, f, indent=2)
        _os.chmod(tmp, 0o644)   # mkstemp makes 0600
        _os.replace(tmp, path)
    except Exception:
        try: _os.remove(tmp)
        except OSError: pass
        raise


def reload_station_manager() -> None:
    """Force StationManager to re-scan confs/ so claimed/released
    slots show up live in the in-process station list (and
    /stations endpoint). Players pick up the change separately via
    /system/sync-from-master."""
    try:
        from krevon.station_manager import StationManager
        sm = StationManager()
        # Real method name on StationManager is _reload_stations
        # (verified 2026-04-25 — earlier code called the public name
        # `reload_stations` which never existed, logged a warning every
        # rent/return). Underscored helper is the only public-facing
        # rescan path; safe to call from outside the class.
        sm._reload_stations()
    except Exception as _e:
        _log.warning("StationManager reload after slot mutation failed: %s", _e)

