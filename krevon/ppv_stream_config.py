"""Persistent admin config for the PPV browser-stream broadcaster.

Mirror of ``krevon.livetv_config`` — same load/merge/atomic-write/reload
contract, against the same ``confs/main_config.json`` file. The
difference is the storage shape: PPV stream settings live under a
nested ``ppv_stream`` object (see ``ppv.py::_broadcaster_config()``,
which already reads from there) rather than as flat top-level keys.

The admin form sees a flat dict (``video_height``, ``max_concurrent``,
…); load/save handle the nested-vs-flat translation so the
``main_config.json`` shape stays exactly what ``_broadcaster_config()``
expects, and the form code stays simple.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict

_log = logging.getLogger("Krevon.ppv_stream_config")

_CFG_PATH = "confs/main_config.json"
# Nested object key in main_config.json. Matches what
# ppv.py::_broadcaster_config() already reads; do not change without
# also updating that reader.
_NEST_KEY = "ppv_stream"

# Allow-list of editable keys. Anything outside this is rejected by
# save() so a malicious / buggy form post can't smuggle arbitrary keys
# under ppv_stream.
ALLOWED_KEYS = (
    "enabled",
    "subtitle_burn_in",
    "video_height",
    "video_fps",
    "video_bitrate_kbps",
    "audio_bitrate_kbps",
    "x264_preset",
    "hls_segment_seconds",
    "max_concurrent",
    "idle_timeout_seconds",
)

# Mirror of BroadcasterConfig defaults. Duplicated (rather than
# imported) so the admin form renders cleanly on a fresh install
# where main_config.json doesn't yet have a `ppv_stream` block.
_DEFAULTS: Dict[str, Any] = {
    "enabled":              True,
    "subtitle_burn_in":     False,
    "video_height":         720,
    "video_fps":            30,
    "video_bitrate_kbps":   3000,
    "audio_bitrate_kbps":   128,
    "x264_preset":          "veryfast",
    "hls_segment_seconds":  6,
    "max_concurrent":       4,
    "idle_timeout_seconds": 300,
}

# Validation bounds. Tight enough that an admin can't brick the
# broadcaster (zero-second timeout, 4K resolution, 100Mbps bitrate).
_BOUNDS = {
    "video_height":         (240, 1080),
    "video_fps":            (15, 60),
    "video_bitrate_kbps":   (200, 12000),
    "audio_bitrate_kbps":   (32, 320),
    "hls_segment_seconds":  (2, 30),
    "max_concurrent":       (1, 16),
    "idle_timeout_seconds": (30, 3600),
}

_VALID_X264_PRESETS = (
    "ultrafast", "superfast", "veryfast", "faster",
    "fast", "medium",
)


def load() -> Dict[str, Any]:
    """Return the current ppv_stream.* keys merged on top of defaults.
    Always returns a populated dict — missing keys fall back to
    defaults so the admin form renders cleanly on a fresh install."""
    raw = _read_main_config()
    nested = raw.get(_NEST_KEY) if isinstance(raw.get(_NEST_KEY), dict) else {}
    out = dict(_DEFAULTS)
    for key in ALLOWED_KEYS:
        if key in nested:
            out[key] = nested[key]
    return out


def save(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Merge ``updates`` into ``main_config.json["ppv_stream"]`` and
    return the post-save merged config. Validates each field; raises
    ValueError with a human-readable message on bad input.
    """
    if not isinstance(updates, dict):
        raise ValueError("updates must be an object")

    for k in updates:
        if k not in ALLOWED_KEYS:
            raise ValueError(f"unknown key: {k!r}")

    cleaned: Dict[str, Any] = {}
    for k, v in updates.items():
        if k == "enabled":
            if not isinstance(v, bool):
                raise ValueError("enabled must be true/false")
            cleaned[k] = v
            continue
        if k == "subtitle_burn_in":
            if not isinstance(v, bool):
                raise ValueError("subtitle_burn_in must be true/false")
            cleaned[k] = v
            continue
        if k == "x264_preset":
            if not isinstance(v, str) or v not in _VALID_X264_PRESETS:
                raise ValueError(
                    f"x264_preset must be one of "
                    f"{', '.join(_VALID_X264_PRESETS)}"
                )
            cleaned[k] = v
            continue
        # Numeric. Accept int or string-of-int (form posts).
        try:
            iv = int(v)
        except (TypeError, ValueError):
            raise ValueError(f"{k} must be an integer")
        lo, hi = _BOUNDS[k]
        if iv < lo or iv > hi:
            raise ValueError(f"{k} must be between {lo} and {hi}")
        cleaned[k] = iv

    current = _read_main_config()
    nested = current.get(_NEST_KEY)
    if not isinstance(nested, dict):
        nested = {}
    nested.update(cleaned)
    current[_NEST_KEY] = nested
    _atomic_write(current)

    # Reload server_conf so live-readers see the new values without a
    # master restart (mirrors livetv_config.save()).
    try:
        from krevon.station_manager import StationManager
        sm = StationManager()
        if hasattr(sm, "load_main_config"):
            sm.load_main_config()
    except Exception as e:  # noqa: BLE001
        _log.warning("ppv_stream config reload after save failed: %s", e)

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
    # file. See livetv_config._atomic_write for the full rationale —
    # this module shares the same target file (main_config.json) as
    # livetv_config + library_io's settings PUT, so cross-writer
    # races between a livetv_settings save and a ppv_stream_settings
    # save are realistic and bad.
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
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
