"""Music-video management-page thumbnail renderer.

Extracts ONE representative frame from a music-video file and composites
the MTV info strap (the very same `music_video_strap.render_strap`) over
it, so the Music Videos admin page can show — per row — exactly what the
overlay will look like on that video. Small (~480px wide), cached forever
per uuid+content, and produced with a niced ffmpeg so it never competes
with the live-TV transcodes.

Design notes:
  * The extracted FRAME never changes for a given file, but the STRAP can
    (re-enrichment fills in label/album/director). The cache key therefore
    folds in the strap content key + the thumb width + a STYLE_VERSION, so
    a refetch that changes the metadata also refreshes the thumbnail.
  * Frame is grabbed ~25% into the file to skip black intros / fades while
    staying away from end cards.
  * Lazy by design: the page only requests thumbs for visible rows, and
    each render is cheap (one keyframe seek + one scale).
"""
from __future__ import annotations

import hashlib
import logging
import os
import subprocess
from typing import Optional

from PIL import Image

from krevon import music_video_strap as mvs

_log = logging.getLogger("Krevon.music_video_thumb")

THUMB_WIDTH = 480
# Bump to invalidate every cached thumbnail when the layout changes.
STYLE_VERSION = 1
_THUMB_CACHE_DIR = os.path.join("runtime", "mv_thumbs")
_FFMPEG_NICE = 12


def _nice_prefix():
    from krevon.low_priority import nice_prefix
    return nice_prefix(_FFMPEG_NICE)


def _probe_duration(realpath: str) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration", "-of",
             "default=noprint_wrappers=1:nokey=1", realpath],
            capture_output=True, text=True, timeout=20,
        ).stdout.strip()
        return float(out)
    except Exception:  # noqa: BLE001
        return 0.0


def _extract_frame(realpath: str, width: int) -> Optional[Image.Image]:
    """Grab a single frame ~25% into the file, scaled to `width` (keeping
    the display aspect via ffmpeg's scale). Returns a PIL RGBA image."""
    dur = _probe_duration(realpath)
    seek = max(1.0, dur * 0.25) if dur > 0 else 5.0
    tmp = None
    try:
        os.makedirs(_THUMB_CACHE_DIR, exist_ok=True)
        tmp = os.path.join(
            _THUMB_CACHE_DIR,
            "frame_" + hashlib.sha1(realpath.encode("utf-8")).hexdigest()[:16]
            + ".png")
        cmd = [
            *_nice_prefix(), "ffmpeg", "-nostdin", "-y",
            "-ss", f"{seek:.2f}", "-i", realpath,
            "-frames:v", "1",
            # scale to the requested WIDTH, height auto to preserve the
            # display aspect (setsar normalises non-square pixels).
            "-vf", f"scale={int(width)}:-2:flags=lanczos,setsar=1",
            tmp,
        ]
        subprocess.run(cmd, capture_output=True, timeout=60, check=True)
        if not os.path.isfile(tmp):
            return None
        img = Image.open(tmp).convert("RGBA")
        return img
    except Exception as e:  # noqa: BLE001
        _log.debug("thumb frame extract failed for %s: %s", realpath, e)
        return None
    finally:
        if tmp and os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _content_key(info, width: int, fw: int, fh: int) -> str:
    raw = "␟".join([
        f"v{STYLE_VERSION}", str(width), str(fw), str(fh),
        info.get("artist") or "", info.get("title") or "",
        info.get("album") or "", info.get("label") or "",
        info.get("director") or "",
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _safe_token(realpath: str) -> str:
    return hashlib.sha1(realpath.encode("utf-8")).hexdigest()[:20]


def ensure_thumb_rendered(realpath: str, *, width: int = THUMB_WIDTH,
                          io=None) -> Optional[str]:
    """Render (or return cached) the strap-over-frame thumbnail for a
    classified music video. Returns the on-disk PNG path, or None if the
    file isn't a classified music video. Content-keyed: a metadata change
    (re-enrich) refreshes it; an unchanged thumb short-circuits."""
    from krevon.library_io import LibraryIO
    io = io or LibraryIO()
    info = io.get_music_video_info(realpath)
    if not info:
        return None

    out = os.path.join(_THUMB_CACHE_DIR, f"{_safe_token(realpath)}.png")
    keyf = out + ".key"

    frame = _extract_frame(realpath, width)
    if frame is None:
        # Frame extraction failed — fall back to the strap on a neutral bg
        # so the row still shows something, but don't cache (transient).
        return out if os.path.isfile(out) else None

    fw, fh = frame.size
    key = _content_key(info, width, fw, fh)
    if os.path.isfile(out):
        try:
            with open(keyf, "r", encoding="utf-8") as f:
                if f.read().strip() == key:
                    return out
        except OSError:
            pass

    try:
        strap = mvs.render_strap(info, width=fw, height=fh)
        frame.alpha_composite(strap)
        tmp = out + ".tmp.png"
        frame.convert("RGB").save(tmp, "PNG")
        os.replace(tmp, out)
        with open(keyf, "w", encoding="utf-8", newline="\n") as f:
            f.write(key)
    except Exception as e:  # noqa: BLE001
        _log.warning("thumb render failed for %s: %s", realpath, e)
        return out if os.path.isfile(out) else None
    return out
