"""Krevon's own on-TV screens: Station ID, Goodnight, Off-air, Stand-by.

The master renders them as ordinary video files (krevon/screens_render.py,
driven by krevon/screens_agent.py), one set per station, into
``runtime/screens/``. They reach every TV through the runtime-asset sync
like the other runtime files, so the players only have to pick the right
file — no drawing on the TV, which keeps Linux and Mac identical (release
review 2026-11-28).

This module is the small, dependency-free part both the master and the
Linux player import: file names, which file a player should play, and
the "be right back" filler rule. Nothing here imports Pillow or touches
the schedule at import time — a Linux TV loads it on every tune.

File names (flat, so the existing one-level runtime-asset listing and
the players' orphan clean-up handle them without changes):

    runtime/screens/<slug>.id.mp4         Station ID (replaces the black
                                          gap filler at play time)
    runtime/screens/<slug>.goodnight.mp4  played once when the channel
                                          goes off the air
    runtime/screens/<slug>.offair.mp4     looped while off the air
    runtime/screens/<slug>.standby.jpg    shown while the channel loads

``<slug>`` is the station's network name in lower case with every run
of other characters turned into one underscore ("Sitcom TV" ->
"sitcom_tv"). The Mac player computes the same slug (Screens.swift).
"""
from __future__ import annotations

import datetime
import math
import os
from typing import List, Optional, Tuple

# Folder under runtime/ that holds the generated screens. Replicated to
# the players (system_health._RUNTIME_REPLICABLE_DIRS).
SCREENS_DIRNAME = "screens"

# The Station ID clip is a seamless loop of exactly this many seconds.
# The players cut the gap into pieces of this length (Mac) or loop the
# file (Linux), so the renderer and both players must agree on it.
ID_SECONDS = 10.0

# kind -> (file suffix, station config key, shipped generic file)
_KINDS = {
    "id": (".id.mp4", None, None),
    "goodnight": (".goodnight.mp4", "sign_off_video", "runtime/signoff.mp4"),
    "offair": (".offair.mp4", "off_air_video", "runtime/off_air_pattern.mp4"),
    "standby": (".standby.jpg", "standby_image", "runtime/standby.png"),
}
KINDS = tuple(_KINDS)

# The shipped filler images a schedule plan pads a short slot with: the
# station's be_right_back_media (default runtime/brb.png, a black frame)
# or, on a station without one, its standby_image. Only these shipped
# defaults are swapped for the Station ID; a filler the owner chose
# himself plays as it is (release review 2026-11-28).
FILLER_PATHS = ("runtime/brb.png", "runtime/standby.png")


def station_slug(name: str) -> str:
    """Lower-case ASCII letters and digits; every other run becomes one
    underscore. Must match Screens.slug in the Mac player."""
    out: List[str] = []
    sep = False
    for ch in name or "":
        o = ord(ch)
        if 48 <= o <= 57 or 97 <= o <= 122:
            c = ch
        elif 65 <= o <= 90:
            c = chr(o + 32)
        else:
            sep = True
            continue
        if sep and out:
            out.append("_")
        sep = False
        out.append(c)
    return "".join(out) or "station"


def screen_filename(station_name: str, kind: str) -> str:
    return station_slug(station_name) + _KINDS[kind][0]


def screen_rel_path(station_name: str, kind: str,
                    runtime_dir: str = "runtime") -> str:
    """Where a station's generated screen lives (relative to the app
    folder on the master and on a Linux TV)."""
    return os.path.join(runtime_dir, SCREENS_DIRNAME,
                        screen_filename(station_name, kind))


def generic_path(kind: str) -> Optional[str]:
    return _KINDS[kind][2]


def config_key(kind: str) -> Optional[str]:
    return _KINDS[kind][1]


def has_custom_file(station: dict, kind: str) -> bool:
    """True when the station names its own file for this screen (not the
    shipped default). The master then renders nothing for it, so the
    owner's file keeps playing."""
    key = config_key(kind)
    if not key:
        return False
    v = (station.get(key) or "").strip()
    return bool(v) and v != generic_path(kind)


def resolve(station: dict, kind: str, exists=os.path.exists) -> str:
    """The file a player should show for ``kind`` on this station:
    the station's generated screen, else the file its config names,
    else the shipped generic file. '' when none of them is on disk."""
    name = station.get("network_name") or ""
    if name:
        generated = screen_rel_path(name, kind)
        if exists(generated):
            return generated
    key = config_key(kind)
    if key:
        configured = (station.get(key) or "").strip()
        if configured and exists(configured):
            return configured
    generic = generic_path(kind)
    if generic and exists(generic):
        return generic
    return ""


# ---------------------------------------------------------------------
# A newer copy that is waiting for the player to let go of the old one
# ---------------------------------------------------------------------
# Windows does not let a file be replaced while mpv has it open, so an
# off-air loop playing all night kept the old one: the sync failed with
# "Access is denied" on every pass (the Windows player, 2026-12-04). The
# sync leaves the new copy beside it as a hidden ".<name>.next" (the dot
# keeps the sync's orphan cleanup and the TVs' listings off it); the next
# sync, or the tuner before it plays the file again, swaps it in.

def pending_path(path: str) -> str:
    d, base = os.path.split(path)
    return os.path.join(d, f".{base}.next")


def has_pending(path: Optional[str]) -> bool:
    return bool(path) and os.path.isfile(pending_path(path))


def take_pending(path: Optional[str], tries: int = 1, wait: float = 0.2) -> bool:
    """Swap the waiting copy in. True when it is in place now (or there
    was none waiting); False while the old file is still held."""
    if not has_pending(path):
        return True
    import time
    for i in range(max(1, tries)):
        try:
            os.replace(pending_path(path), path)
            return True
        except PermissionError:
            if i + 1 < tries:
                time.sleep(wait)
        except OSError:
            return False
    return False


def generic_kind(path: Optional[str]) -> Optional[str]:
    """'offair' or 'goodnight' when a schedule plan names that screen's
    shipped generic file (runtime/off_air_pattern.mp4, runtime/signoff.mp4),
    else None. Live TV swaps it for the channel's own screen, as the TVs
    do (2026-12-06: Live TV still showed the shipped off-air card)."""
    if not path:
        return None
    p = path.strip().replace("\\", "/")
    if p.startswith("./"):
        p = p[2:]
    for kind in ("offair", "goodnight"):
        g = generic_path(kind)
        if g and (p == g or p.endswith("/" + g)):
            return kind
    return None


def is_gap_filler(path: Optional[str]) -> bool:
    """A plan entry that is the shipped black 'be right back' filler."""
    if not path:
        return False
    p = path.strip().replace("\\", "/")
    if p.startswith("./"):
        p = p[2:]
    return p in FILLER_PATHS


def station_id_for(station: dict, exists=os.path.exists) -> str:
    """The station's Station ID clip, or '' when it has none yet."""
    name = station.get("network_name") or ""
    if not name:
        return ""
    p = screen_rel_path(name, "id")
    return p if exists(p) else ""


def id_pieces(duration: float, offset: float = 0.0,
              clip_seconds: float = ID_SECONDS) -> List[Tuple[float, float]]:
    """Cut a gap of ``duration`` seconds into (start, end) slices of the
    looping ID clip, starting ``offset`` seconds into the gap (a tune-in
    in the middle of it). The slices add up to exactly the time left, so
    the schedule stays on time; the last one is cut short cleanly."""
    left = max(0.0, float(duration) - max(0.0, float(offset)))
    if left <= 0 or clip_seconds <= 0:
        return []
    pos = math.fmod(max(0.0, float(offset)), clip_seconds)
    out: List[Tuple[float, float]] = []
    while left > 1e-3:
        take = min(clip_seconds - pos, left)
        out.append((round(pos, 3), round(pos + take, 3)))
        left -= take
        pos = 0.0
    return out


# ---------------------------------------------------------------------
# Schedule text for Goodnight / Off-air (master side)
# ---------------------------------------------------------------------

def _is_off_air_block(block) -> bool:
    lt = getattr(block, "liquid_type", None)
    if lt == "LiquidOffAirBlock":
        return True
    title = (getattr(block, "title", "") or "").strip().lower()
    if title in ("off-air", "offair", "off air", "sign off", "signoff"):
        return True
    plan = getattr(block, "plan", None)
    return plan is not None and len(plan) == 0


def time_label(dt: datetime.datetime) -> str:
    """'6:00 AM' — portable (no %-I)."""
    hour = dt.hour % 12 or 12
    return f"{hour}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def next_return(blocks, now: datetime.datetime):
    """For the off-air period that is on now, or the next one coming:
    ``(off_air_start, back_block)`` where ``back_block`` is the first
    programme after it (None when the schedule has nothing after it).
    ``None`` when the schedule has no off-air period from now on."""
    ordered = sorted(blocks or [], key=lambda b: b.start_time)
    i = 0
    n = len(ordered)
    while i < n:
        b = ordered[i]
        if b.end_time <= now or not _is_off_air_block(b):
            i += 1
            continue
        start = b.start_time
        j = i
        while j < n and _is_off_air_block(ordered[j]):
            j += 1
        return start, (ordered[j] if j < n else None)
    return None


def return_text(back_start: Optional[datetime.datetime],
                off_air_start: datetime.datetime) -> Tuple[str, str]:
    """('6:00 AM', '') for a return within the day; ('6:00 AM',
    'Saturday') when it is a day or more away. ('', '') = unknown."""
    if back_start is None:
        return "", ""
    day = ""
    if (back_start - off_air_start) >= datetime.timedelta(hours=20):
        day = back_start.strftime("%A")
    return time_label(back_start), day
