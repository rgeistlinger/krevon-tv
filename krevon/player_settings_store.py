"""Per-box player settings (Linux Qt player + headless workers).

Mirrors the Mac player's ``Settings.disabledChannels`` field: a small
JSON file living next to ``runtime/player_state.json`` that holds
local-only preferences which should NOT be synced from master. Today
that's just the per-box channel hide list (e.g. disc channel hidden
on a player without an attached optical drive), but the schema is
intentionally open to grow.

Schema (``runtime/player_settings.json``)::

    {
        "disabled_channels": [5, 49]
    }

Reads are cheap (JSON parse on every call); writes use the standard
write-temp-then-rename pattern so a crash mid-write can't corrupt
the file. Missing file is treated as an empty defaults dict — the
file is only created on first write.

Concurrency: single-process, single-writer (the FastAPI server
running on the player). No locking needed for the small payloads
involved.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from typing import Any, Dict, List

_log = logging.getLogger("PLAYERSETTINGS")

DEFAULT_PATH = "runtime/player_settings.json"


def _path() -> str:
    # Honor an env override so tests + non-default deployments can
    # redirect the file. Production stays on the runtime/ default.
    return os.environ.get("KREVON_PLAYER_SETTINGS_PATH", DEFAULT_PATH)


def _read_raw() -> Dict[str, Any]:
    path = _path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        _log.warning("player_settings: read failed (%s) — using defaults", e)
    return {}


def _write_raw(data: Dict[str, Any]) -> None:
    path = _path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".player_settings.", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:  # noqa: BLE001
            pass
        raise


# One-time changes to this box's settings file, oldest first. The number
# of the last one applied is kept in the file ("migration_version") so
# each runs exactly once and a later choice by the user is never undone.
#   1 (2026-11-28): the DVD channel (ch 5) was removed and TV Shows moved
#     to 5. Boxes that had hidden the DVD channel would now hide TV Shows,
#     so 5 leaves the hide list once. Hiding 5 again later is respected.
LATEST_MIGRATION = 1
_migrated = False


def _migrate_once() -> None:
    global _migrated
    if _migrated:
        return
    _migrated = True
    try:
        data = _read_raw()
        try:
            version = int(data.get("migration_version") or 0)
        except (TypeError, ValueError):
            version = 0
        if version >= LATEST_MIGRATION:
            return
        if version < 1:
            hidden = data.get("disabled_channels")
            if isinstance(hidden, list) and any(str(c) == "5" for c in hidden):
                data["disabled_channels"] = [c for c in hidden if str(c) != "5"]
                _log.info("player_settings: un-hid channel 5 (it was the "
                          "DVD channel, it is TV Shows now)")
        data["migration_version"] = LATEST_MIGRATION
        _write_raw(data)
    except Exception as e:  # noqa: BLE001
        _log.info("player_settings: migration skipped: %s", e)


def get_disabled_channels() -> List[int]:
    """Return the sorted, deduped list of channel numbers this box
    should hide from its guide and skip during ch+/-."""
    _migrate_once()
    raw = (_read_raw().get("disabled_channels") or [])
    if not isinstance(raw, list):
        return []
    out = set()
    for v in raw:
        try:
            out.add(int(v))
        except Exception:  # noqa: BLE001
            continue
    return sorted(out)


def set_disabled_channels(channels: List[int]) -> List[int]:
    """Replace the hide list with `channels`. Returns the cleaned
    (deduped + sorted) list that was actually persisted."""
    cleaned = sorted({int(c) for c in channels})
    data = _read_raw()
    data["disabled_channels"] = cleaned
    _write_raw(data)
    return cleaned


def get_subtitles_default_on() -> bool:
    """Per-box "start every channel with subtitles ON" preference
    (Linux parity with the Mac player's
    ``Settings.subtitlesDefaultOn``). Default False — back-compat
    with the historical "subs off on every fresh tune" behavior."""
    return bool(_read_raw().get("subtitles_default_on", False))


def set_subtitles_default_on(on: bool) -> bool:
    """Persist the subtitle-default preference. Returns the value
    stored."""
    val = bool(on)
    data = _read_raw()
    data["subtitles_default_on"] = val
    _write_raw(data)
    return val


def get_channel_lock_pin() -> str:
    """Per-box channel-lock PIN (SEPARATE from the adult-PIN, design
    decision 2026-05-15). Empty = no gate (config open, back-compat).
    Gates CHANGING the hide list (on-TV Channels + the portal
    Player Channels page); does NOT gate tuning — hidden channels
    are blocked from tuning regardless."""
    v = _read_raw().get("channel_lock_pin")
    return str(v) if isinstance(v, (str, int)) and str(v) else ""


def set_channel_lock_pin(pin: str) -> str:
    """Set / change / clear (empty) the channel-lock PIN. Returns
    the value persisted. Caller is responsible for verifying the
    old PIN before calling when one already exists."""
    clean = (pin or "").strip()
    data = _read_raw()
    data["channel_lock_pin"] = clean
    _write_raw(data)
    return clean
