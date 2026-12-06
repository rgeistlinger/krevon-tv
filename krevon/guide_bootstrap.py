"""Guide channel bootstrap — guarantee a Guide station at channel 1
on every master boot.

The Guide is hardwired: users never create or delete it, channel 1 is
reserved for it. Display settings (colors, message ticker, sound,
top/bottom split, scroll speed) remain editable via the standard
station form so the operator can tune the look + content.

If the operator wants the Guide off the channel-up/down nav, they can
flip the existing ``hidden: true`` field on its station config — the
Guide stays at channel 1 reachable via direct tune (channel keypad)
but doesn't show in the bottom-half listing or auto-scan.

Master-only: players never auto-create stations (their config syncs
from master).
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import shutil
from typing import Any, Dict, List, Optional

from krevon.station_io import StationIO

_log = logging.getLogger("Krevon.guide_bootstrap")

# Reserved channel for the Guide. Hardwired: not configurable via the
# admin form (UI grays out the field, backend rejects channel-change
# attempts on guide stations).
GUIDE_CHANNEL = 1

# Default network_name used when bootstrapping a brand-new Guide. The
# admin can rename via the form — only the channel + network_type
# stay locked.
GUIDE_NETWORK_NAME = "Guide"


def _default_guide_config() -> Dict[str, Any]:
    """Default Guide config used when no Guide exists at boot.

    These defaults are the result of in-the-living-room tuning
    sessions that dialed in every number until the on-TV
    guide rendered correctly at 4K viewing distance — font sizes,
    auto-scaling, the 50/50 top/bottom split (now hidden from the
    admin form), and the bundled jazz audio loop. The previously-
    minimal bootstrap created a guide.json that worked but rendered
    with tiny font + no audio, forcing every fresh install to
    re-discover the right values.

    Anything the user sets via the admin form overwrites these on
    save; the bootstrap only fires when no Guide station exists yet.
    """
    return {
        "station_conf": {
            "network_name": GUIDE_NETWORK_NAME,
            "channel_number": GUIDE_CHANNEL,
            "network_type": "guide",
            # Neutral: a household's Guide, not an advert for Krevon
            # (2026-12-04). Existing guides keep their own message.
            "messages": [
                "Sit back and enjoy the show.",
            ],
            # No pictures (release review 2026-11-28): Krevon ships
            # none. With no pictures the guide shows its own Krevon
            # card when nothing is on; pictures the user adds (kept in
            # runtime/guide_images/) rotate with the messages instead.
            "images": [],
            # Display
            "fullscreen": True,
            # Scaling & fonts — calibrated for 4K TV viewing distance.
            # auto_scale + the size-24 fonts together produce text the
            # right physical size whether the panel is 1080p or 4K.
            "auto_scale": True,
            "schedule_font_size": 24,
            "network_font_size": 24,
            # Top/bottom split — 0.5 = 50/50 between now-showing card
            # and schedule grid. Hidden from the admin form (dev-only
            # tuning knob); ship the proven value as default so users
            # never need to touch it.
            "top_section_ratio": 0.5,
            # Background music
            "play_sound": True,
            "sound_to_play": "runtime/guide_audio/jazz0.mp3",
        }
    }


def _find_guide(existing_configs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Find the existing Guide station by network_type. Returns the
    raw station_conf dict (NOT wrapped in {"station_conf": ...})."""
    for s in existing_configs:
        if (s.get("network_type") or "").strip().lower() == "guide":
            return s
    return None


def _channel_is_taken_by_other(
    existing_configs: List[Dict[str, Any]],
    channel: int,
    network_type_to_skip: str,
) -> bool:
    """True if any station OTHER than the given network_type already
    occupies the channel. Used to refuse clobbering a non-guide station
    when reserving channel 1."""
    for s in existing_configs:
        if (s.get("network_type") or "").strip().lower() == network_type_to_skip:
            continue
        if s.get("channel_number") == channel:
            return True
    return False


# ---------------------------------------------------------------------
# Guide pictures: logo_images/ -> guide_images/ (release review
# 2026-11-28). Krevon used to ship five pictures in runtime/logo_images/
# and point new Guides at one of them. They are gone; the folder for
# the user's own guide pictures is runtime/guide_images/. On every
# master start this moves anything a user put in the old folder, drops
# the five shipped pictures by name, and fixes station paths that still
# point into the old folder. Every step is a no-op the second time.
# ---------------------------------------------------------------------

RUNTIME_DIR = "runtime"
OLD_IMAGES_DIR = "logo_images"
GUIDE_IMAGES_DIR = "guide_images"

# The five pictures earlier releases shipped. Only these names are
# ever deleted — anything else in the old folder is the user's and is
# moved, never removed.
SHIPPED_PICTURES = frozenset({
    "city4.png", "gold4.png", "groove4.png", "mountains4.png", "timeless4.png",
})

# A path into the old folder, in any of the forms a station conf has
# held: "runtime/logo_images/x.png", "/app/runtime/logo_images/x.png",
# or an absolute path on a source install.
_OLD_PATH_RE = re.compile(r"^(?P<head>(?:.*/)?runtime/)logo_images/(?P<rest>.+)$")


def _free_name(folder: str, name: str) -> str:
    """`name`, or `name-2.ext`, `name-3.ext`… — the first that is not
    taken in `folder`. A move never overwrites a picture already there."""
    if not os.path.lexists(os.path.join(folder, name)):
        return name
    stem, ext = os.path.splitext(name)
    n = 2
    while os.path.lexists(os.path.join(folder, f"{stem}-{n}{ext}")):
        n += 1
    return f"{stem}-{n}{ext}"


def move_old_guide_pictures(runtime_dir: str = RUNTIME_DIR) -> Dict[str, Any]:
    """Empty runtime/logo_images/ into runtime/guide_images/.

    The five shipped pictures are deleted by name; everything else is
    moved (as `x-2.png` if guide_images/ already holds an `x.png`). The old folder is removed once empty.
    guide_images/ always exists afterwards so the station form's
    picker has somewhere to open. Returns what it did, including a
    {old name: new name} map for station paths.
    """
    old_dir = os.path.join(runtime_dir, OLD_IMAGES_DIR)
    new_dir = os.path.join(runtime_dir, GUIDE_IMAGES_DIR)
    out: Dict[str, Any] = {"deleted": [], "moved": [], "renamed": {}}
    if os.path.isdir(runtime_dir):
        os.makedirs(new_dir, exist_ok=True)
    if not os.path.isdir(old_dir) or os.path.islink(old_dir):
        return out
    for name in sorted(os.listdir(old_dir)):
        src = os.path.join(old_dir, name)
        if name in SHIPPED_PICTURES and os.path.isfile(src) and not os.path.islink(src):
            os.remove(src)
            out["deleted"].append(name)
            continue
        if name.startswith("."):
            continue   # .DS_Store and the like stay; the folder then stays too
        dst_name = _free_name(new_dir, name)
        dst = os.path.join(new_dir, dst_name)
        if dst_name != name:
            # Never overwrite and never delete: a clash keeps both.
            out["renamed"][name] = dst_name
        shutil.move(src, dst)
        out["moved"].append(name)
    try:
        os.rmdir(old_dir)
    except OSError:
        pass   # something hidden is left in it; harmless
    return out


def _new_path(path: Any, renamed: Dict[str, str]) -> Any:
    """The guide_images/ path for a path into the old folder; anything
    else unchanged."""
    if not isinstance(path, str):
        return path
    m = _OLD_PATH_RE.match(path.strip())
    if not m:
        return path
    rest = m.group("rest")
    rest = renamed.get(rest, rest)
    return f"{m.group('head')}{GUIDE_IMAGES_DIR}/{rest}"


def _is_shipped_picture(path: Any) -> bool:
    if not isinstance(path, str):
        return False
    m = _OLD_PATH_RE.match(path.strip())
    return bool(m) and m.group("rest") in SHIPPED_PICTURES


def fix_station_picture_paths(station_conf: Dict[str, Any],
                              renamed: Optional[Dict[str, str]] = None) -> bool:
    """Update one station_conf in place. Returns True if it changed.

    Guide stations lose `images` entries that name one of the five
    shipped pictures (they no longer exist; with none left the guide
    shows the Krevon card). In every station, `images` and
    `channel_logo` paths into the old folder are pointed at
    guide_images/ — the file moved there, so this only keeps the path
    true. Nothing else in a station is touched.
    """
    renamed = renamed or {}
    changed = False
    is_guide = (station_conf.get("network_type") or "").strip().lower() == "guide"
    images = station_conf.get("images")
    if isinstance(images, list):
        kept = [p for p in images if not (is_guide and _is_shipped_picture(p))]
        # A shipped name outside the Guide is left as it is: that file
        # is gone from both folders, so a new path would be no truer.
        kept = [p if _is_shipped_picture(p) else _new_path(p, renamed) for p in kept]
        if kept != images:
            station_conf["images"] = kept
            changed = True
    logo = station_conf.get("channel_logo")
    if isinstance(logo, str) and not _is_shipped_picture(logo):
        new_logo = _new_path(logo, renamed)
        if new_logo != logo:
            station_conf["channel_logo"] = new_logo
            changed = True
    return changed


def migrate_guide_pictures(runtime_dir: str = RUNTIME_DIR,
                           sio: Optional[StationIO] = None) -> Dict[str, Any]:
    """The one-time move, safe to run on every master start.

    Writes a station conf only if it changes, through StationIO's
    write (which keeps the usual `<file>.bak` copy first). One INFO
    line when anything changed; silent otherwise.
    """
    summary: Dict[str, Any] = {"files": {}, "stations": []}
    try:
        summary["files"] = move_old_guide_pictures(runtime_dir)
    except OSError as e:
        # Leave the folder for the next start; station paths are still fixed.
        _log.info("Guide pictures: could not finish moving runtime/%s/ (%s); "
                  "will retry at next start", OLD_IMAGES_DIR, e)
        summary["files"] = {"deleted": [], "moved": [], "renamed": {}}
    renamed = summary["files"].get("renamed") or {}

    sio = sio or StationIO()
    for path in sorted(glob.glob(f"{sio.confs_dir}*.json")):
        if not sio._is_station_file(path):
            continue
        try:
            with open(path) as f:
                raw = json.load(f)
        except (OSError, ValueError):
            continue   # unreadable confs are reported by the station loader
        conf = raw.get("station_conf") if isinstance(raw, dict) else None
        if not isinstance(conf, dict) or not fix_station_picture_paths(conf, renamed):
            continue
        ok, _msg = sio.write_station_config(path, raw)
        if ok:
            summary["stations"].append(conf.get("network_name") or os.path.basename(path))

    files = summary["files"]
    if files.get("deleted") or files.get("moved") or summary["stations"]:
        _log.info(
            "Guide pictures now live in runtime/%s/: removed %d shipped picture(s), "
            "moved %d of yours, updated %s",
            GUIDE_IMAGES_DIR, len(files.get("deleted") or []),
            len(files.get("moved") or []),
            ", ".join(summary["stations"]) or "no stations",
        )
        if summary["stations"]:
            try:
                from krevon.station_manager import StationManager
                StationManager()._reload_stations()
            except Exception as _re:  # noqa: BLE001
                _log.warning("StationManager reload after guide picture move failed: %s", _re)
    return summary


def ensure_guide_station() -> Dict[str, Any]:
    """Idempotently guarantee a Guide station at channel 1.

    Cases handled:
      - No Guide exists + channel 1 free → create defaults at channel 1
      - No Guide exists + channel 1 occupied by something else → log
        warning, leave alone (operator must address; on a fresh-cutover
        this shouldn't happen because channel 1 is reserved)
      - Guide exists at channel 1 → no-op
      - Guide exists at a different channel → log warning, leave alone
        (admin can manually move; we don't auto-move because that would
        clobber whatever's at channel 1)

    Before that, the guide pictures move (release review 2026-11-28,
    see migrate_guide_pictures) — here so both start paths run it.

    Returns a summary dict for logging.
    """
    sio = StationIO()
    try:
        migrate_guide_pictures(sio=sio)
    except Exception as e:  # noqa: BLE001
        _log.warning("Guide picture move failed (continuing): %s", e)
    existing_configs = sio.load_and_process_all_stations()

    guide = _find_guide(existing_configs)

    if guide is None:
        if _channel_is_taken_by_other(existing_configs, GUIDE_CHANNEL, "guide"):
            _log.warning(
                "Cannot bootstrap Guide on channel %d — slot is occupied "
                "by a non-guide station. Move that station off channel %d "
                "and restart, or manually create a guide station on a "
                "different channel (the bootstrap won't recreate one).",
                GUIDE_CHANNEL, GUIDE_CHANNEL,
            )
            return {"status": "channel_blocked", "channel": GUIDE_CHANNEL}

        cfg = _default_guide_config()
        net_name = cfg["station_conf"]["network_name"]
        try:
            ok, msg, _ = sio.save_station_config(
                net_name, cfg, existing_configs, is_update=False,
            )
            if ok:
                _log.info(
                    "Created default Guide station on channel %d", GUIDE_CHANNEL,
                )
                # Reload StationManager so the new file is visible to
                # the live uvicorn process; bootstraps run after init.
                # See ppv_bootstrap.py for full rationale.
                try:
                    from krevon.station_manager import StationManager
                    StationManager()._reload_stations()
                except Exception as _re:
                    _log.warning("StationManager reload after Guide bootstrap failed: %s", _re)
                return {"status": "created", "channel": GUIDE_CHANNEL}
            return {"status": "error", "error": msg}
        except Exception as e:
            _log.exception("Guide bootstrap failed: %s", e)
            return {"status": "error", "error": str(e)}

    current_ch = guide.get("channel_number")
    if current_ch == GUIDE_CHANNEL:
        return {"status": "ok", "channel": GUIDE_CHANNEL}

    # Guide exists but at the wrong channel — don't auto-move (would
    # require either clobbering whatever's at ch 1 or doing a swap).
    # Surface as a warning so operator can decide.
    _log.warning(
        "Guide is on channel %s instead of reserved channel %d. "
        "Move it manually if you want the bootstrap to leave it alone "
        "in future starts.",
        current_ch, GUIDE_CHANNEL,
    )
    return {"status": "wrong_channel", "current": current_ch, "expected": GUIDE_CHANNEL}
