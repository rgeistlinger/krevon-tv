"""MTV-style music-video info strap (lower-third) renderer.

Renders a TRANSPARENT (RGBA) PNG whose only content is the classic MTV
lower-third — stacked, lower-LEFT, white, in a Kabel-style geometric
sans — that each player composites over the video for the first 15s and
last 15s of a music video. One server-side render per video (cached +
reaped like the bumpers), one styling source for all three surfaces.

Authentic MTV format (per MTV's lower-thirds since 1981):
    Artist                 <- listed FIRST
    "Song Title"
    Director
    Record Label
    Year
white text, lower-left, NO box (a soft drop shadow carries legibility
over bright footage), set in the Kabel typeface. We bundle a free,
OFL-licensed Kabel/Futura-adjacent geometric sans (Jost) — drop a
licensed ITC Kabel TTF in as STRAP_FONT_PATH to use the real thing.

Data comes from LibraryIO.get_music_video_info (IMVDb + MusicBrainz).
Missing fields are simply omitted (label is best-effort).
"""
from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import sys
import time
from typing import Optional, Dict, Any, List, Tuple

from PIL import Image, ImageDraw, ImageFont

_log = logging.getLogger("Krevon.music_video_strap")

DEFAULT_WIDTH = 1920
DEFAULT_HEIGHT = 1080
# Bump to invalidate every cached strap when the design changes.
STYLE_VERSION = 1
# On-disk cache for rendered straps (local runtime, served via the API —
# NOT a media library root, so no library_roots config needed).
_STRAP_CACHE_DIR = os.path.join("runtime", "mv_straps")

_ASSETS = os.path.join(os.path.dirname(__file__), "assets", "fonts")
# Swap to a licensed ITC Kabel TTF here for the exact MTV face.
STRAP_FONT_PATH = os.path.join(_ASSETS, "Jost-variable.ttf")

_WHITE = (255, 255, 255, 255)
_SHADOW = (0, 0, 0, 200)

_font_cache: dict = {}



def _atomic_write(dest: str, write) -> None:
    """write(path) into a temp file beside `dest`, then rename over it."""
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest),
                               prefix=os.path.basename(dest) + ".",
                               suffix=".tmp")
    os.close(fd)
    try:
        write(tmp)
        os.chmod(tmp, 0o644)
        _replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

def _replace(tmp: str, dest: str) -> None:
    """os.replace, waiting out another render's rename of the same file:
    Windows refuses to replace a file while that is under way (two TVs
    on MTV at once, the native Windows server, 2026-11-30)."""
    for attempt in range(20):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == 19:
                raise
            time.sleep(0.05)


def _font(size: int, weight: int = 400) -> ImageFont.FreeTypeFont:
    key = (size, weight)
    if key in _font_cache:
        return _font_cache[key]
    f = None
    if os.path.isfile(STRAP_FONT_PATH):
        try:
            f = ImageFont.truetype(STRAP_FONT_PATH, size)
            try:
                f.set_variation_by_axes([weight])   # variable-font weight
            except Exception:  # noqa: BLE001 (static font / old PIL)
                pass
        except Exception:  # noqa: BLE001
            f = None
    if f is None:
        # Fall back to the bumper's font loader (DejaVu) so we still render.
        try:
            from krevon.coming_up_bumper import _load_font
            f = _load_font(size, bold=weight >= 600)
        except Exception:  # noqa: BLE001
            f = ImageFont.load_default()
    _font_cache[key] = f
    return f


def _draw_line(draw, x, y, text, font, fill=_WHITE, shadow_off=3):
    draw.text((x + shadow_off, y + shadow_off), text, font=font, fill=_SHADOW)
    draw.text((x, y), text, font=font, fill=fill)


def render_strap(fields: Dict[str, Any],
                 width: int = DEFAULT_WIDTH,
                 height: int = DEFAULT_HEIGHT) -> Image.Image:
    """Render the transparent MTV lower-third. `fields` = the dict from
    LibraryIO.get_music_video_info (artist/title/director/label/year)."""
    scale = height / 1080.0
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    artist = (fields.get("artist") or "").strip()
    song = (fields.get("title") or "").strip()
    album = (fields.get("album") or "").strip()
    director = (fields.get("director") or "").strip()
    label = (fields.get("label") or "").strip()

    # Authentic MTV lower-third: every line the SAME size + bold, stacked
    # tight, lower-left. Order: Artist / "Song" / Album / Label /
    # Director: Name (label before director; only director is prefixed;
    # no year line — matches the real strap).
    font = _font(int(44 * scale), weight=700)
    lines: List[str] = []
    if artist:
        lines.append(artist)
    if song:
        lines.append(f"“{song}”")
    if album:
        lines.append(album)
    if label:
        lines.append(label)
    if director:
        lines.append(f"Director: {director}")
    if not lines:
        return img

    bb = font.getbbox("Agjy")
    line_h = bb[3] - bb[1]
    gap = int(line_h * 0.34)             # tight line spacing
    step = line_h + gap
    block_h = step * len(lines) - gap

    left = int(96 * scale)
    bottom_margin = int(80 * scale)
    # Discogs' API terms: "Data provided by Discogs." next to its data
    # (the album or label line came from Discogs). Small, under the block.
    credit = "Data provided by Discogs" if fields.get("discogs") and (album or label) else ""
    small = _font(int(22 * scale), weight=400) if credit else None
    credit_h = 0
    if credit:
        cb = small.getbbox("Agjy")
        credit_h = (cb[3] - cb[1]) + int(line_h * 0.5)
    y = height - bottom_margin - block_h - credit_h
    for text in lines:
        _draw_line(draw, left, y, text, font, shadow_off=max(2, int(3 * scale)))
        y += step
    if credit:
        y += int(line_h * 0.5) - gap
        _draw_line(draw, left, y, credit, small, fill=(255, 255, 255, 190),
                   shadow_off=max(1, int(2 * scale)))
    return img


# ---------------------------------------------------------------------------
# Render-on-demand + content-keyed cache (mirrors the bumper pattern).
# ---------------------------------------------------------------------------

def _probe_render_dims(realpath: str) -> Tuple[int, int]:
    """Return (width, height) to render the strap at, matching the video's
    DISPLAY aspect ratio so the strap pillarboxes WITH the picture (4:3
    content → ~1440x1080, 16:9 → 1920x1080). Height fixed at 1080.
    Falls back to 16:9 on any probe failure."""
    h = DEFAULT_HEIGHT
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries",
             "stream=width,height,display_aspect_ratio,sample_aspect_ratio",
             "-of", "default=noprint_wrappers=1", realpath],
            capture_output=True, text=True, timeout=20,
        ).stdout
        vals = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
        dar = vals.get("display_aspect_ratio", "")
        ar = None
        if dar and ":" in dar and "N/A" not in dar:
            a, b = dar.split(":")
            if float(b) > 0:
                ar = float(a) / float(b)
        if ar is None:
            w0 = float(vals.get("width") or 0)
            h0 = float(vals.get("height") or 0)
            if w0 > 0 and h0 > 0:
                ar = w0 / h0
        if ar and ar > 0:
            w = int(round(h * ar))
            w = max(640, min(w, 3840))           # sane clamp
            return (w, h)
    except Exception as e:  # noqa: BLE001
        _log.debug("strap aspect probe failed for %s: %s", realpath, e)
    return (DEFAULT_WIDTH, DEFAULT_HEIGHT)


def _content_key(fields: Dict[str, Any], w: int, h: int) -> str:
    raw = "␟".join([
        f"v{STYLE_VERSION}", str(w), str(h),
        fields.get("artist") or "", fields.get("title") or "",
        fields.get("album") or "", fields.get("label") or "",
        fields.get("director") or "", "discogs" if fields.get("discogs") else "",
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _safe_token(realpath: str) -> str:
    base = os.path.basename(realpath)
    return hashlib.sha1(realpath.encode("utf-8")).hexdigest()[:20]


def ensure_strap_rendered(realpath: str, *, io=None) -> Optional[str]:
    """Render (or return cached) the MTV strap PNG for a music-video file.
    Returns the on-disk path, or None if the file isn't a classified music
    video (no strap). Re-renders when the resolved metadata or aspect
    changes (content-keyed, like the bumpers). Safe on the hot path: an
    unchanged strap short-circuits on the key check."""
    from krevon.library_io import LibraryIO
    io = io or LibraryIO()
    info = io.get_music_video_info(realpath)
    if not info:
        return None
    w, h = _probe_render_dims(realpath)
    key = _content_key(info, w, h)
    os.makedirs(_STRAP_CACHE_DIR, exist_ok=True)
    out = os.path.join(_STRAP_CACHE_DIR, f"{_safe_token(realpath)}.png")
    keyf = out + ".key"
    if os.path.isfile(out):
        try:
            with open(keyf, "r", encoding="utf-8") as f:
                if f.read().strip() == key:
                    return out
        except OSError:
            pass
    try:
        img = render_strap(info, width=w, height=h)
        # Each render gets its own temp names: two TVs on MTV asking
        # for the same strap at once shared one ".tmp.png", and the
        # second os.replace found it already moved (2026-10-01 warning).
        # Both renders are identical, so whichever lands last is fine.
        _atomic_write(out, lambda path: img.save(path, format="PNG"))
        def _write_key(path: str) -> None:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(key)
        _atomic_write(keyf, _write_key)
    except Exception as e:  # noqa: BLE001
        _log.warning("strap render failed for %s: %s", realpath, e)
        return out if os.path.isfile(out) else None
    return out


def _demo() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Render a sample MTV strap.")
    ap.add_argument("out")
    ap.add_argument("--bg", help="composite over this image")
    ap.add_argument("--artist", default="Nirvana")
    ap.add_argument("--title", default="Smells Like Teen Spirit")
    ap.add_argument("--album", default="Nevermind")
    ap.add_argument("--director", default="Samuel Bayer")
    ap.add_argument("--label", default="DGC Records")
    ap.add_argument("--year", default="1991")
    a = ap.parse_args()
    strap = render_strap({"artist": a.artist, "title": a.title, "album": a.album,
                          "director": a.director, "label": a.label,
                          "year": a.year})
    if a.bg and os.path.isfile(a.bg):
        base = Image.open(a.bg).convert("RGBA").resize((DEFAULT_WIDTH, DEFAULT_HEIGHT))
        base.alpha_composite(strap)
        base.convert("RGB").save(a.out)
    else:
        strap.save(a.out)
    print("wrote", a.out)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_demo())
