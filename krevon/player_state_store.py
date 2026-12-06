"""Persistent player state for Krevon.

Stores the currently-tuned channel index between runs so the player
comes back up on whatever channel was last watched. Values stored
here are trivial scalars (ints, short strings) - there is nothing
remotely binary or pickled.

History: this used to be a ``shelve``-backed file at
``runtime/player_state.bin``. Shelve layers pickle on top of dbm,
which has two practical problems for an always-on appliance:

1. ``shelve.open`` on an already-corrupted file can raise an
   opaque dbm error that wedges startup.
2. The on-disk format is not portable across Python minor versions
   (anydbm/ndbm/dbm.gnu are picked in an implementation-defined
   order), so an OS upgrade that switches the default dbm backend
   silently strands the saved state.

Neither of those is worth it for storing a single integer. This
module uses a plain JSON file at ``runtime/player_state.json``
instead. On first load it transparently migrates any existing
``player_state.bin`` and then deletes the old file.
"""

from __future__ import annotations

import json
import logging
import os
import shelve
import tempfile
from typing import Any, Dict, Optional

_LEGACY_SHELVE_PATH = "runtime/player_state.bin"
DEFAULT_STATE_PATH = "runtime/player_state.json"

_log = logging.getLogger("Krevon.player_state")


def _load_legacy_shelve(path: str) -> Dict[str, Any]:
    """Best-effort read of the old shelve file. Returns {} on any error."""
    try:
        with shelve.open(path) as s:
            return {k: s[k] for k in s.keys()}
    except Exception as e:
        _log.warning("Legacy shelve at %s could not be read: %s", path, e)
        return {}


def _delete_legacy_shelve(path: str) -> None:
    """Delete the shelve file and its dbm sidecars (.dat / .dir / .bak).

    shelve picks a dbm backend that may create 1 file or 3 files with
    different suffixes, so we try all the common ones. Missing files
    are fine - we just want the legacy state gone."""
    for candidate in (
        path,
        path + ".db",
        path + ".dat",
        path + ".dir",
        path + ".bak",
    ):
        try:
            os.remove(candidate)
        except FileNotFoundError:
            pass
        except OSError as e:
            _log.debug("Could not delete legacy shelve artifact %s: %s", candidate, e)


def load_state(path: str = DEFAULT_STATE_PATH) -> Dict[str, Any]:
    """Load persistent player state.

    Returns a dict. If neither the JSON file nor the legacy shelve
    exists, returns an empty dict. If only the legacy shelve exists,
    migrates it to JSON and deletes the original.
    """
    # 1. Preferred path: JSON file.
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
            _log.warning("player state at %s is not a JSON object, ignoring", path)
            return {}
        except (OSError, json.JSONDecodeError) as e:
            _log.warning("Failed to read %s: %s. Ignoring saved state.", path, e)
            return {}

    # 2. Fallback: migrate the legacy shelve if present. We look for
    #    either the bare name or any of its typical dbm sidecars.
    legacy_candidates = [
        _LEGACY_SHELVE_PATH,
        _LEGACY_SHELVE_PATH + ".db",
        _LEGACY_SHELVE_PATH + ".dat",
    ]
    if any(os.path.exists(p) for p in legacy_candidates):
        _log.info("Migrating legacy shelve %s to %s", _LEGACY_SHELVE_PATH, path)
        data = _load_legacy_shelve(_LEGACY_SHELVE_PATH)
        try:
            save_state(data, path)
            _delete_legacy_shelve(_LEGACY_SHELVE_PATH)
            _log.info("Migration complete (keys: %s)", sorted(data.keys()))
        except Exception as e:
            _log.warning("Migration write failed, keeping legacy file: %s", e)
        return data

    return {}


def save_state(data: Dict[str, Any], path: str = DEFAULT_STATE_PATH) -> None:
    """Persist player state atomically.

    Writes to a sibling temp file and renames into place so a crash
    or power loss mid-write cannot corrupt the live state file.
    """
    dir_name = os.path.dirname(path) or "."
    os.makedirs(dir_name, exist_ok=True)
    # delete=False so we can rename it; we clean up on error paths.
    fd, tmp_path = tempfile.mkstemp(
        prefix=".player_state_", suffix=".json", dir=dir_name
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                # Some filesystems (e.g. NFS) reject fsync; not fatal.
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def get_channel_index(path: str = DEFAULT_STATE_PATH, default: int = 0) -> int:
    """Convenience helper used by the main loop at startup."""
    state = load_state(path)
    value = state.get("channel_index", default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def update_state(updates: Dict[str, Any],
                 path: str = DEFAULT_STATE_PATH) -> None:
    """Cross-process-safe read-modify-write: merge ``updates`` into the
    state file under an exclusive flock. The GUI process (channel
    recall) and the API process (adult-gate persist) both RMW this
    file — unserialized, a concurrent pair could drop the other's keys
    (e.g. lose the persisted gated-channel list, weakening the offline
    PIN fail-safe; 2026-06-10 review)."""
    from krevon import file_lock
    try:
        with file_lock.exclusive(path + ".lock"):
            state = load_state(path)
            state.update(updates)
            save_state(state, path)
    except OSError:
        # Lockfile unavailable — degrade to unserialized RMW rather
        # than dropping the update.
        state = load_state(path)
        state.update(updates)
        save_state(state, path)


def get_channel_number(path: str = DEFAULT_STATE_PATH) -> Optional[int]:
    """The channel NUMBER this box was last on, or None if unknown."""
    value = load_state(path).get("channel_number")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def set_channel_index(channel_index: int, path: str = DEFAULT_STATE_PATH,
                      channel_number: Optional[int] = None) -> None:
    """Convenience helper used by the main loop on every channel change.

    The channel NUMBER is saved too and is what recall uses: the index
    is a position in the station list, so adding or removing a channel
    moved every TV to a different one on its next start (2026-11-28:
    two channels were removed and a Linux player came back on the music channel
    instead of TV Shows)."""
    updates: Dict[str, Any] = {"channel_index": int(channel_index)}
    if channel_number is not None:
        try:
            updates["channel_number"] = int(channel_number)
        except (TypeError, ValueError):
            pass
    update_state(updates, path)
