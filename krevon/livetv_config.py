"""Persistent admin config for the Live TV broadcaster.

The Live TV settings live as ``livetv_*`` keys in ``confs/main_config.json``
(schema in ``krevon/main_config_schema.py``) — same place every other
master setting lives, so the existing config-reload pipeline picks
them up without a custom plumbing path. This module is a tiny
read/merge/write/reload helper around those keys for the admin
surface.

Why edit main_config.json instead of a sidecar (like
``runtime/auto_extend_config.json``)?
  * The schema is already declared there — adding a sidecar would
    duplicate the source of truth and break the "one config file"
    user mental model.
  * Operators can still hand-edit main_config.json safely; the admin
    page is just a convenience wrapper around the same keys.
  * A live-applied setting (e.g. flipping ``livetv_enabled``) needs
    StationManager.load_main_config() to refresh ``server_conf`` —
    no different from the existing ``library_roots`` admin path.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, Optional

_log = logging.getLogger("Krevon.livetv_config")

# Path matches every other writer of this file (see e.g.
# krevon_server/api/library.py put_library_roots).
_CFG_PATH = "confs/main_config.json"

# Keys we expose via the admin page. Anything outside this allowlist
# is rejected by the PUT endpoint so an admin form bug can't smuggle
# arbitrary config keys into main_config.json.
ALLOWED_KEYS = (
    "livetv_enabled",
    "livetv_video_width",
    "livetv_video_height",
    "livetv_video_fps",
    "livetv_video_bitrate_kbps",
    "livetv_audio_bitrate_kbps",
    "livetv_x264_preset",
    "livetv_idle_timeout_seconds",
    "livetv_max_concurrent_channels",
    "livetv_multi_aspect_default",
    "livetv_subtitle_burn_in",
    "livetv_loudness_target_lufs",
)

# Defaults mirror main_config_schema.py's MainConfig dataclass.
# Duplicated here (rather than imported) because the admin page wants
# to render correctly even on a fresh install where main_config.json
# doesn't have the livetv_* keys yet.
_DEFAULTS: Dict[str, Any] = {
    "livetv_enabled": True,
    "livetv_video_width": 1280,
    "livetv_video_height": 720,
    "livetv_video_fps": 24,
    "livetv_video_bitrate_kbps": 2000,
    "livetv_audio_bitrate_kbps": 96,
    "livetv_x264_preset": "ultrafast",
    "livetv_idle_timeout_seconds": 60,
    "livetv_max_concurrent_channels": 2,
    "livetv_multi_aspect_default": False,
    "livetv_subtitle_burn_in": False,
    "livetv_loudness_target_lufs": -24,
}

# Bounds for validation. Tight enough that an admin slipping a
# zero or a 100000 doesn't brick the broadcaster (idle reaper
# wedging on 0s timeout, encoder OOM on absurd resolution).
_BOUNDS = {
    "livetv_video_width": (320, 1920),
    "livetv_video_height": (240, 1080),
    "livetv_video_fps": (15, 60),
    "livetv_video_bitrate_kbps": (200, 8000),
    "livetv_audio_bitrate_kbps": (32, 320),
    "livetv_idle_timeout_seconds": (5, 600),
    "livetv_max_concurrent_channels": (1, 16),
    # LUFS target for loudness leveling. -24 = US broadcast (CALM Act /
    # ATSC A/85). Range spans EBU-quiet (-31) to streaming-hot (-16).
    "livetv_loudness_target_lufs": (-31, -16),
}

_VALID_X264_PRESETS = (
    "ultrafast", "superfast", "veryfast", "faster",
    "fast", "medium",
)


def load() -> Dict[str, Any]:
    """Return the current livetv_* keys merged on top of defaults.
    Always returns a populated dict — missing keys fall back to
    defaults so the admin form renders cleanly on a fresh install."""
    raw = _read_main_config()
    out = dict(_DEFAULTS)
    for key in ALLOWED_KEYS:
        if key in raw:
            out[key] = raw[key]
    return out


def save(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Merge ``updates`` into main_config.json + reload server_conf.
    Returns the post-save merged config (so the UI re-renders from
    the authoritative state, not its optimistic local copy).

    Validates each field. Raises ValueError with a human-readable
    message on bad input — caller should translate to HTTP 400.
    """
    if not isinstance(updates, dict):
        raise ValueError("updates must be an object")

    # Reject unknown keys early. The form only sends ALLOWED_KEYS, so
    # anything else is either a bug or a malicious caller.
    for k in updates:
        if k not in ALLOWED_KEYS:
            raise ValueError(f"unknown key: {k!r}")

    # Coerce + validate each known key. Booleans, ints, the preset
    # enum each have their own check so the error message points at
    # the offending field.
    cleaned: Dict[str, Any] = {}
    for k, v in updates.items():
        if k == "livetv_enabled":
            if not isinstance(v, bool):
                raise ValueError("livetv_enabled must be true/false")
            cleaned[k] = v
            continue
        if k == "livetv_multi_aspect_default":
            if not isinstance(v, bool):
                raise ValueError("livetv_multi_aspect_default must be true/false")
            cleaned[k] = v
            continue
        if k == "livetv_subtitle_burn_in":
            if not isinstance(v, bool):
                raise ValueError("livetv_subtitle_burn_in must be true/false")
            cleaned[k] = v
            continue
        if k == "livetv_x264_preset":
            if not isinstance(v, str) or v not in _VALID_X264_PRESETS:
                raise ValueError(
                    f"livetv_x264_preset must be one of "
                    f"{', '.join(_VALID_X264_PRESETS)}"
                )
            cleaned[k] = v
            continue
        # Numeric fields. Accept int OR str-of-int (form posts often
        # arrive as strings even with type=number on the input).
        try:
            iv = int(v)
        except (TypeError, ValueError):
            raise ValueError(f"{k} must be an integer")
        lo, hi = _BOUNDS[k]
        if iv < lo or iv > hi:
            raise ValueError(f"{k} must be between {lo} and {hi}")
        cleaned[k] = iv

    # Merge into the on-disk main_config + atomic write.
    current = _read_main_config()
    current.update(cleaned)
    _atomic_write(current)

    # Reload server_conf so live-readers (broadcaster's `get_or_start`)
    # see the new values without a master restart. This mirrors what
    # library.py does for library_roots edits.
    try:
        from krevon.station_manager import StationManager
        sm = StationManager()
        if hasattr(sm, "load_main_config"):
            sm.load_main_config()
    except Exception as e:  # noqa: BLE001
        _log.warning("livetv config reload after save failed: %s", e)

    return load()


def _read_main_config() -> Dict[str, Any]:
    try:
        with open(_CFG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        _log.warning("Could not read %s: %s", _CFG_PATH, e)
        return {}


def _atomic_write(data: Dict[str, Any]) -> None:
    # Review 2026-05-08 (P2-02): use tempfile.mkstemp so
    # concurrent writers don't clobber each other's in-flight temp
    # file. Two simultaneous saves with a fixed `<config>.tmp` path
    # could land partial JSON from writer A under the rename of
    # writer B, leaving the on-disk file inconsistent with both.
    # mkstemp gives each writer a unique path; os.replace at the end
    # is still atomic, just from different temp paths.
    import tempfile
    target_dir = os.path.dirname(_CFG_PATH) or "."
    fd, tmp = tempfile.mkstemp(
        prefix=os.path.basename(_CFG_PATH) + ".",
        suffix=".tmp",
        dir=target_dir,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o644)   # mkstemp makes 0600; the file stays readable
        os.replace(tmp, _CFG_PATH)
    except Exception:
        # Don't leak the temp on write failure.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
