"""Render a "Coming Up Next" station bumper as a short MP4.

This is the v1 renderer for the dynamic station bumper (see
backlog/coming_up_next_bumper.md). It produces a stylized retro-TV
promo card — channel branding + three tiers of upcoming programming
(NOW / NEXT / LATER) — and encodes it to a fixed-duration MP4 that can
be dropped straight into a station's schedule plan as a
``BlockPlanEntry(content_type="bumper")``.

Why a real MP4 (not an overlay / not a served URL): every Krevon
playback path resolves a plan entry to a real media file —
HTTP-mode players stream it from the master's ``/media/stream`` path,
the Live TV broadcaster reads it from the master's disk, and the
broadcaster explicitly *rejects* http(s) paths. So the bumper has to
exist as a real file on the master before air. This module is the
"render the pixels" half; insertion + now/next/later resolution live
elsewhere (schedule-gen time, with content-tuple caching).

Design (v1 = "stylized static card"):
  - 1280x720 (16:9). Background = the one Krevon's other screens use
    (krevon/screens_render.py: navy, a blue and a violet glow, vignette,
    grain; 2026-12-07); the channel's logo on the right.
  - Header: "COMING UP NEXT" + channel name/number.
  - NOW  — the show about to start (large).
  - NEXT — the following show + its start time (medium).
  - LATER— one notable later-today pick + time (small).
  - ffmpeg loops the rendered PNG to a silent ~12s H.264 MP4 (no music
    since 2026-12-07).

Pure + dependency-light: PIL for the card, ffmpeg for the encode.
Runnable standalone for design iteration:

    python -m krevon.coming_up_bumper --demo /tmp/bumper.mp4
    python -m krevon.coming_up_bumper --demo-png /tmp/bumper.png

2026-05-30, "Coming Up Next" bumper v1.
"""
from __future__ import annotations

import dataclasses
import datetime
import hashlib
import logging
import os
import re
import subprocess
import tempfile
from typing import List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from krevon.video_encoder import CPU_ENCODER as _CPU_ENCODER
from krevon.video_encoder import video_codec_args as _video_codec_args

_log = logging.getLogger("Krevon.coming_up_bumper")

# Bump when the visual design changes so the content-tuple cache key
# invalidates old renders. (See cache_key().)
STYLE_VERSION = 3   # 3: the station screens' background, silent (2026-12-07)

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
DEFAULT_DURATION_SECONDS = 12.0

# No music under the card (2026-12-07): the track is silent. It used the
# guide channel's jazz bed; a station-chosen sound could come back here
# (audio_path) — the encoder still takes one.
DEFAULT_AUDIO_PATH: Optional[str] = None
# loudnorm target — keeps the bed comfortably under program loudness.
_LOUDNORM = "loudnorm=I=-20:TP=-2.0:LRA=11"
_AUDIO_FADE_IN = 0.6
_AUDIO_FADE_OUT = 1.2

# Retro palette — deep midnight blue → black, hot accent.
_ACCENT = (62, 166, 255)       # house blue #3ea6ff — no yellow ever
_ACCENT_DIM = (38, 64, 110)     # #26406e, the squeeze panel's divider
_TEXT = (244, 247, 255)
_TEXT_DIM = (150, 162, 196)

# Font search order. We prefer a bold condensed-ish sans for the retro
# promo look. The container (Debian-based) reliably has DejaVu; macOS
# dev boxes have Helvetica/Avenir. PIL's default bitmap font is the
# last resort (ugly but never crashes). Production note: bundle a font
# in the repo so master + Mac render identically — tracked as a v1.1
# follow-up.
_FONT_CANDIDATES_BOLD = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
]
_FONT_CANDIDATES_REG = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
]


@dataclasses.dataclass
class UpNextItem:
    """One programming slot shown on the card."""
    title: str
    time_label: str = ""          # e.g. "8:30" — blank = no time shown
    subtitle: str = ""            # e.g. "S03E14 · Drama" — optional


@dataclasses.dataclass
class BumperContext:
    """Everything the card needs. Resolved by the (separate)
    now/next/later resolver from the live schedule."""
    channel_name: str
    channel_number: Optional[int] = None
    channel_logo_path: Optional[str] = None  # station's real channel_logo
    now: Optional[UpNextItem] = None         # the show about to play
    nxt: Optional[UpNextItem] = None         # the one after that
    later: Optional[UpNextItem] = None       # a notable later-today pick
    header_text: str = "COMING UP NEXT"


# ----------------------------------------------------------------------
# Fonts
# ----------------------------------------------------------------------

_font_cache: dict = {}


def _load_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    key = (size, bold)
    if key in _font_cache:
        return _font_cache[key]
    candidates = _FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES_REG
    font = None
    for path in candidates:
        if os.path.isfile(path):
            try:
                font = ImageFont.truetype(path, size)
                break
            except Exception:
                continue
    if font is None:
        # Last resort: PIL's built-in bitmap font (fixed size, ignores
        # `size`). Keeps the renderer crash-free on a bare box.
        font = ImageFont.load_default()
    _font_cache[key] = font
    return font


def _text_size(draw: ImageDraw.ImageDraw, text: str,
               font: ImageFont.FreeTypeFont) -> Tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _fit_text(draw, text, font_path_bold, max_width, start_size, min_size=22):
    """Return the largest font (<= start_size, >= min_size) whose
    rendering of `text` fits within `max_width`, plus the possibly-
    ellipsized text. Keeps long episode titles from overrunning."""
    size = start_size
    while size >= min_size:
        font = _load_font(size, bold=font_path_bold)
        w, _ = _text_size(draw, text, font)
        if w <= max_width:
            return font, text
        size -= 2
    # Still too wide at min size → ellipsize.
    font = _load_font(min_size, bold=font_path_bold)
    ell = text
    while ell and _text_size(draw, ell + "…", font)[0] > max_width:
        ell = ell[:-1]
    return font, (ell + "…" if ell != text else text)


# ----------------------------------------------------------------------
# Card rendering
# ----------------------------------------------------------------------

def _screens_bg(w: int, h: int) -> Image.Image:
    """The background of Krevon's other screens (Station ID, Stand by:
    krevon/screens_render.py), 2026-12-07: deep navy, a soft blue glow
    top left and a violet one bottom right, a vignette and fine grain, so
    the card sits with them. The card's layout on top is as before."""
    from krevon import screens_render as R
    s = w / R.DESIGN_W
    img = Image.new("RGBA", (w, h), R.NAVY_ID + (255,))
    for dia, rgb, op, x, y in ((900 * s, (31, 95, 209), 0.55, -160 * s, -300 * s),
                               (800 * s, (109, 63, 214), 0.55, w - 560 * s, h - 440 * s)):
        o, pad = R.blurred_disc(dia, rgb, op, 110 * s, s)
        img.alpha_composite(o, (int(round(x - pad)), int(round(y - pad))))
    img.alpha_composite(R.vignette((w, h)))
    return R.apply_grain(img.convert("RGB"), opacity=0.05)


def _badge_metrics(draw: ImageDraw.ImageDraw, num: str, size: int):
    """Return (box_w, box_h, font) for the channel-number pill."""
    nf = _load_font(int(size * 0.60), bold=True)
    nw, _ = _text_size(draw, num, nf)
    pad = int(size * 0.30)
    return max(nw + pad * 2, size), size, nf


def _num_badge(draw: ImageDraw.ImageDraw, num: str, x: int, y: int,
               size: int = 46) -> int:
    """Accent-outlined channel-number pill. The number is centered via
    PIL's anchor='mm' so glyph side/top bearings don't throw it off.
    Returns its right x."""
    box_w, box_h, nf = _badge_metrics(draw, num, size)
    draw.rounded_rectangle([x, y, x + box_w, y + box_h], radius=10,
                           fill=(18, 24, 48), outline=_ACCENT, width=3)
    draw.text((x + box_w / 2, y + box_h / 2), num, font=nf,
              fill=_ACCENT, anchor="mm")
    return x + box_w


def _logo_scaled_size(path: str, max_w: int, max_h: int):
    """Size the channel logo would render at when CONTAINed in
    max_w×max_h (preserving aspect). Returns (0, 0) on failure."""
    try:
        iw, ih = Image.open(path).size
    except Exception:
        return (0, 0)
    scale = min(max_w / iw, max_h / ih)
    return (max(1, int(iw * scale)), max(1, int(ih * scale)))


def _paste_logo_contain(base: Image.Image, logo_path: str,
                        x: int, y: int, max_w: int, max_h: int) -> int:
    """Alpha-composite the channel logo, scaled to CONTAIN within
    max_w×max_h (preserving aspect + transparency), left-anchored at
    (x, y) and vertically centered in the box. Returns the logo's
    right x (or x on failure)."""
    try:
        logo = Image.open(logo_path).convert("RGBA")
    except Exception as e:
        _log.warning("channel logo load failed (%s): %s", logo_path, e)
        return x
    iw, ih = logo.size
    scale = min(max_w / iw, max_h / ih)
    nw, nh = max(1, int(iw * scale)), max(1, int(ih * scale))
    logo = logo.resize((nw, nh), Image.LANCZOS)
    py = y + (max_h - nh) // 2
    base.alpha_composite(logo, (x, py))
    return x + nw


def render_card(ctx: BumperContext, width: int = DEFAULT_WIDTH,
                height: int = DEFAULT_HEIGHT) -> Image.Image:
    """Render the full bumper card as an RGB PIL image."""
    w, h = width, height

    img = _screens_bg(w, h).convert("RGBA")
    draw = ImageDraw.Draw(img)

    margin = int(w * 0.08)
    # Text lives in a left column; the channel logo is a hero element
    # on the right. Constraining titles to the left column keeps long
    # episode names from running under the logo.
    text_col_w = int(w * 0.55)

    top_y = int(h * 0.09)

    # --- top-LEFT: channel number badge + "COMING UP NEXT" inline ---
    num = str(ctx.channel_number) if ctx.channel_number is not None else "•"
    badge_size = 52
    bx = _num_badge(draw, num, margin, top_y, size=badge_size)
    row_cy = top_y + badge_size / 2          # shared vertical centerline
    hdr_font = _load_font(36, bold=True)
    hw, hh = _text_size(draw, ctx.header_text, hdr_font)
    hx = bx + 22
    draw.text((hx, row_cy), ctx.header_text, font=hdr_font,
              fill=_ACCENT, anchor="lm")
    uy = int(row_cy + hh / 2 + 10)
    draw.line([hx, uy, hx + hw, uy], fill=_ACCENT_DIM, width=3)

    # --- channel logo: large hero on the RIGHT, vertically centered in
    #     the body so it fills the right-hand space instead of hugging
    #     the top corner. Text-name fallback when no logo is set. ---
    has_logo = bool(ctx.channel_logo_path
                    and os.path.isfile(ctx.channel_logo_path))
    logo_cy = int(h * 0.44)               # a touch higher
    logo_right_margin = int(w * 0.04)      # closer to the right edge
    logo_left = w  # left edge of the logo, for divider clamping
    if has_logo:
        nw_logo, nh_logo = _logo_scaled_size(
            ctx.channel_logo_path, int(w * 0.42), int(h * 0.54))
        logo_x = w - logo_right_margin - nw_logo
        logo_left = logo_x
        _paste_logo_contain(img, ctx.channel_logo_path, logo_x,
                            int(logo_cy - nh_logo / 2),
                            max_w=nw_logo, max_h=nh_logo)
    elif ctx.channel_name:
        nf = _load_font(44, bold=True)
        nw_logo, _ = _text_size(draw, ctx.channel_name.upper(), nf)
        draw.text((w - logo_right_margin - nw_logo, logo_cy),
                  ctx.channel_name.upper(), font=nf, fill=_TEXT, anchor="lm")

    # Helper: a small label line with the time sitting right next to
    # the label (e.g. "NOW · 8:00") — keeps each time attached to its
    # show instead of floating off at the far right edge.
    def _label_line(x: int, y: int, label: str, time_label: str,
                    label_color, font_size: int) -> None:
        lf = _load_font(font_size, bold=True)
        draw.text((x, y), label, font=lf, fill=label_color)
        if time_label:
            lw, _ = _text_size(draw, label, lf)
            draw.text((x + lw, y), "   ·   " + time_label, font=lf,
                      fill=_TEXT)

    # --- NOW (the show about to play) ---
    y = int(h * 0.30)
    if ctx.now:
        _label_line(margin, y, "NOW", ctx.now.time_label or "",
                    _ACCENT, 30)
        y += 46
        title_font, title_text = _fit_text(
            draw, ctx.now.title, True, text_col_w, start_size=76, min_size=40)
        draw.text((margin, y), title_text, font=title_font, fill=_TEXT)
        y += title_font.size + 6
        if ctx.now.subtitle:
            sf = _load_font(26, bold=False)
            draw.text((margin, y), ctx.now.subtitle, font=sf, fill=_TEXT_DIM)
            y += 34

    # --- divider (left column only — don't cross the hero logo) ---
    y = int(h * 0.62)
    div_end = min(margin + text_col_w, logo_left - 24)
    draw.line([margin, y, div_end, y], fill=(60, 70, 100), width=2)

    # --- NEXT + LATER tiers ---
    def _tier(y0: int, label: str, item: UpNextItem,
              title_size: int, label_color):
        _label_line(margin, y0, label, item.time_label or "",
                    label_color, 24)
        tfont, ttext = _fit_text(draw, item.title, True, text_col_w,
                                 start_size=title_size, min_size=26)
        draw.text((margin, y0 + 30), ttext, font=tfont, fill=_TEXT)

    yt = int(h * 0.66)
    if ctx.nxt:
        _tier(yt, "NEXT", ctx.nxt, 40, _ACCENT)
        yt += 86
    if ctx.later:
        _tier(yt, "LATER TODAY", ctx.later, 32, _TEXT_DIM)

    return img


# ----------------------------------------------------------------------
# Encode
# ----------------------------------------------------------------------

def _audio_stamp(path: Optional[str]) -> str:
    """The music file's content, briefly: its size and a hash of its
    first megabyte. The file keeps its name when it is replaced (the
    guide's music did, 2026-11-28), so the name alone would keep every
    cached bumper playing the old music."""
    if not path:
        return ""
    try:
        with open(path, "rb") as fh:
            head = fh.read(1 << 20)
        return f"{os.path.getsize(path)}:{hashlib.sha1(head).hexdigest()[:12]}"
    except OSError:
        return ""


def cache_key(ctx: BumperContext, width: int = DEFAULT_WIDTH,
              height: int = DEFAULT_HEIGHT,
              duration: float = DEFAULT_DURATION_SECONDS,
              audio_path: Optional[str] = None) -> str:
    """Stable hash of everything that affects the rendered file, so
    identical transitions across schedule regens reuse one file."""
    def _i(it: Optional[UpNextItem]) -> str:
        if not it:
            return "∅"
        return f"{it.title}|{it.time_label}|{it.subtitle}"
    raw = "␟".join([
        f"v{STYLE_VERSION}", str(width), str(height), f"{duration:.2f}",
        ctx.header_text, ctx.channel_name, str(ctx.channel_number),
        os.path.basename(ctx.channel_logo_path or ""),
        os.path.basename(audio_path or ""), _audio_stamp(audio_path),
        _i(ctx.now), _i(ctx.nxt), _i(ctx.later),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def render_bumper_mp4(ctx: BumperContext, out_path: str,
                      duration: float = DEFAULT_DURATION_SECONDS,
                      width: int = DEFAULT_WIDTH,
                      height: int = DEFAULT_HEIGHT,
                      fps: int = 30,
                      audio_path: Optional[str] = DEFAULT_AUDIO_PATH,
                      overwrite: bool = False) -> str:
    """Render the card and encode an H.264 MP4 at `out_path`. When
    `audio_path` points at a real file, a `duration`-second slice of
    it is faded in/out, loudness-normalized, and used as the audio
    bed; otherwise the track is silent. Returns out_path. If the file
    already exists and overwrite is False AND its stored content key
    still matches, returns immediately (the cache-hit path). If the key
    differs (e.g. the schedule was regenerated and now/next/later content
    at this boundary changed), the stale file is re-rendered so the
    bumper never advertises content from a previous generation."""
    use_audio = bool(audio_path and os.path.isfile(audio_path))
    # Content-aware cache key: hashes now/next/later + design version, so
    # a same-boundary file from a prior schedule generation is detected
    # as stale and re-rendered rather than blindly reused.
    key = cache_key(
        ctx, width=width, height=height, duration=duration,
        audio_path=(audio_path if use_audio else None),
    )
    keyfile = out_path + ".key"
    if os.path.isfile(out_path) and not overwrite:
        try:
            with open(keyfile, "r", encoding="utf-8") as _kf:
                _existing_key = _kf.read().strip()
        except OSError:
            _existing_key = None
        if _existing_key == key:
            return out_path
        # key missing or mismatched → content changed; fall through and
        # re-render, overwriting the stale file + key below.
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    card = render_card(ctx, width, height)
    tmp_png = None
    tmp_out = out_path + ".tmp.mp4"
    try:
        fd, tmp_png = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        card.save(tmp_png)
        # Run niced + thread-capped so a batch of renders can't peg the
        # NAS and starve the portal (same lesson as the OCR agent).
        # nice where there is one; below-normal priority on Windows.
        from krevon.low_priority import nice_prefix as _nice_prefix
        from krevon.low_priority import popen_priority as _popen_priority
        cmd = _nice_prefix(15) + ["ffmpeg", "-y", "-loglevel", "error",
                             "-threads", "2",
                             "-loop", "1", "-i", tmp_png]
        if use_audio:
            fade_out_st = max(0.0, duration - _AUDIO_FADE_OUT)
            afilter = (
                f"atrim=0:{duration:.2f},asetpts=N/SR/TB,"
                f"afade=t=in:st=0:d={_AUDIO_FADE_IN},"
                f"afade=t=out:st={fade_out_st:.2f}:d={_AUDIO_FADE_OUT},"
                f"{_LOUDNORM}"
            )
            cmd += ["-i", audio_path,
                    "-filter_complex", f"[1:a]{afilter}[a]",
                    "-map", "0:v", "-map", "[a]"]
        else:
            cmd += ["-f", "lavfi",
                    "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
        cmd += [
            "-t", f"{duration:.2f}",
            "-r", str(fps),
            # Always CPU: an NVENC encode running alongside Whisper's CUDA
            # work faults the GPU (Xid 31/109) — 2026-09-29 every whisper
            # crash overnight landed within seconds of a bumper render,
            # which fire every half hour. A ~10s veryfast render is cheap
            # on the CPU and nobody waits on it. No maxrate/profile here —
            # short bumper render, crf-only like before.
            *_video_codec_args(crf=20, preset="veryfast", maxrate_kbps=None,
                               profile=None, level=None,
                               encoder=_CPU_ENCODER),
            "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "44100",
            "-movflags", "+faststart",
            "-shortest",
            tmp_out,
        ]
        # timeout: this render can run while the live-TV registry lock is
        # held (broadcaster.start → _peek_schedule_window → here) — one
        # hung ffmpeg (e.g. NFS-stalled audio bed) used to block every
        # channel tune house-wide indefinitely. A ~10s bumper render
        # finishing in >60s is wedged, not slow. capture_output so a
        # failure surfaces the actual encoder error.
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=60,
                           **_popen_priority(15))
        except subprocess.CalledProcessError as e:
            tail = (e.stderr or b"")[-400:].decode("utf-8", "replace")
            raise RuntimeError(f"bumper ffmpeg failed (rc={e.returncode}): "
                               f"{tail}") from e
        os.replace(tmp_out, out_path)
        # Stamp the content key beside the file so a later regen that
        # changes this boundary's content re-renders instead of reusing.
        try:
            with open(keyfile, "w", encoding="utf-8") as _kf:
                _kf.write(key)
        except OSError:
            pass
        return out_path
    finally:
        if tmp_png and os.path.isfile(tmp_png):
            os.remove(tmp_png)
        # tmp_out was leaked on a failed/timed-out render.
        try:
            if os.path.isfile(tmp_out):
                os.remove(tmp_out)
        except OSError:
            pass


# ----------------------------------------------------------------------
# Resolver — build a BumperContext from the live schedule
# ----------------------------------------------------------------------

def _fmt_time(dt) -> str:
    """12-hour clock, no leading zero, no am/pm — '8:00', '10:30'.
    Portable (avoids the %-I strftime flag)."""
    try:
        hour = dt.hour % 12 or 12
        return f"{hour}:{dt.minute:02d}"
    except Exception:
        return ""


def _block_title(block) -> str:
    t = getattr(block, "title", None)
    return (str(t).strip() if t else "") or "Up Next"


def _now_subtitle(rich: Optional[dict]) -> str:
    """Build a NOW-tier subtitle from a now_showing rich-metadata dict:
    'S03E14 · The Apartment' for TV, the episode/overview-ish line for
    movies, or '' when there's nothing useful."""
    if not rich:
        return ""
    bits = []
    s, e = rich.get("season_number"), rich.get("episode_number")
    if s and e:
        bits.append(f"S{int(s):02d}E{int(e):02d}")
    et = rich.get("episode_title")
    if et:
        bits.append(str(et))
    return " · ".join(bits)


def resolve_coming_up(station_name: str, at_time, liquid=None,
                      header_text: str = "COMING UP NEXT"
                      ) -> Optional[BumperContext]:
    """Build a BumperContext for the program→program boundary at
    `at_time` (the instant the NOW show begins). NOW = the block
    starting at the boundary, NEXT = the following block, LATER = a
    notable later-today block. Returns None if the schedule has no
    block at/after the boundary.

    Operates at the LiquidBlock level (one promo per block transition);
    intra-block multi-show boundaries are a later refinement.
    """
    from krevon.liquid_manager import LiquidManager
    from krevon.station_manager import StationManager

    liquid = liquid or LiquidManager()
    blocks = liquid.get_schedule_by_name(station_name)
    if not blocks:
        return None

    ordered = sorted(blocks, key=lambda b: b.start_time)
    eps = datetime.timedelta(seconds=1)
    upcoming = [b for b in ordered if b.start_time >= at_time - eps]
    if not upcoming:
        return None
    now_block = upcoming[0]
    next_block = upcoming[1] if len(upcoming) > 1 else None

    # LATER TODAY: first block ≥ 2h after NOW on the same calendar day
    # (skipping the immediate NEXT). Falls back to None.
    later_block = None
    later_floor = now_block.start_time + datetime.timedelta(hours=2)
    for b in upcoming[2:]:
        if b.start_time.date() != now_block.start_time.date():
            break
        if b.start_time >= later_floor:
            later_block = b
            break

    # Station branding.
    channel_number = None
    channel_name = station_name
    channel_logo_path = None
    try:
        conf = StationManager().station_by_name(station_name) or {}
        channel_number = conf.get("channel_number")
        channel_name = conf.get("network_name") or station_name
        logo = conf.get("channel_logo")
        if logo:
            channel_logo_path = os.path.abspath(logo.lstrip("/"))
    except Exception as e:
        _log.debug("bumper: station conf lookup failed for %s: %s",
                   station_name, e)

    # Resolve each tier's display title via the now_showing resolver so
    # we show the SHOW name (e.g. "Star Trek: Deep Space Nine"), not the
    # raw block title which is often an episode name. Best-effort; falls
    # back to the block title. Only NOW renders the episode subtitle.
    def _tier(block):
        title = _block_title(block)
        subtitle = ""
        try:
            from krevon.server.api import now_showing as _ns
            rich = _ns._resolve_current_entry(
                liquid, station_name, block.start_time + eps)
            if rich:
                title = rich.get("show_title") or title
                subtitle = _now_subtitle(rich)
        except Exception as e:
            _log.debug("bumper: enrichment failed for %s: %s",
                       getattr(block, "title", "?"), e)
        return title, subtitle

    now_title, now_subtitle = _tier(now_block)

    return BumperContext(
        channel_name=channel_name,
        channel_number=channel_number,
        channel_logo_path=channel_logo_path,
        header_text=header_text,
        now=UpNextItem(title=now_title,
                       time_label=_fmt_time(now_block.start_time),
                       subtitle=now_subtitle),
        nxt=(UpNextItem(title=_tier(next_block)[0],
                        time_label=_fmt_time(next_block.start_time))
             if next_block else None),
        later=(UpNextItem(title=_tier(later_block)[0],
                          time_label=_fmt_time(later_block.start_time))
               if later_block else None),
    )


# ----------------------------------------------------------------------
# Output path convention + render-for-boundary
# ----------------------------------------------------------------------
#
# Bumper files MUST live under a `media/<root>/...` library root so
# HTTP-mode player boxes can stream them from master's /media/stream
# (a runtime/ path won't forward). We use a dedicated "Bumpers" root:
# the operator adds library_roots["Bumpers"] = <writable dir> on the
# master; the scheduler stores the media-relative path as a block's
# end_bump, and the render agent materializes the real file.

# Coming-Up-Next clips. The 2026-07-10 "Bumpers" -> "Coming_Up" rename:
#   * COMING_UP_PATH_PREFIX — the media/ prefix schedules write.
#   * COMING_UP_ROOT_KEY    — the library_roots key + on-disk folder
#       (runtime/Coming_Up). Installs whose main_config.json still says
#       "Bumpers" keep working through LEGACY_ROOT_KEY — the name sat next
#       to the real "bumps" category and kept being mistaken for it
#       (2026-07-10 break-pool leak; 2026-09-30 scan checkbox).
# The legacy media/Bumpers/ dual-resolve compat was REMOVED 2026-09-20 after the
# backlog gate passed (last old-prefix block ended 2026-08-09 21:00; verified
# via MAX(end_time) on prod before removal).
COMING_UP_PATH_PREFIX = "Coming_Up"
COMING_UP_ROOT_KEY = "Coming_Up"
LEGACY_ROOT_KEY = "Bumpers"
ROOT_KEYS = (COMING_UP_ROOT_KEY, LEGACY_ROOT_KEY)
# Legacy export kept for external importers.
BUMPER_ROOT_BASENAME = COMING_UP_ROOT_KEY


def root_from(roots) -> Optional[str]:
    """The configured Coming Up render dir, under either key."""
    roots = roots or {}
    for k in ROOT_KEYS:
        v = roots.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def _safe_token(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", s or "x")


def station_for_token(token: str, stations=None) -> str:
    """The real station name whose bumpers sit in Coming_Up/<token>.

    The folder is _safe_token(name): "Sitcom TV" is Sitcom_TV, and any
    name with a space or punctuation differs from its folder. Looking
    the schedule up by the folder name found nothing, so those stations
    never got their Coming Up clip on the live stream. A station named
    exactly like the folder wins; otherwise the first whose folder it
    is; the token itself when none matches (a removed station)."""
    if stations is None:
        try:
            from krevon.station_manager import StationManager
            stations = StationManager().stations
        except (Exception, SystemExit):  # noqa: BLE001 — no settings to read
            stations = []
    match = None
    for st in stations or []:
        name = st.get("network_name") if isinstance(st, dict) else None
        if not name:
            continue
        if name == token:
            return name
        if match is None and _safe_token(name) == token:
            match = name
    return match or token


def bumper_rel_path(station_name: str, boundary_time) -> str:
    """media-relative path stored in the schedule (block end_bump).
    Keyed by (station, boundary instant) so it's stable across regens
    of the same schedule and unique per transition."""
    iso = boundary_time.strftime("%Y%m%dT%H%M%S")
    return (f"media/{COMING_UP_PATH_PREFIX}/"
            f"{_safe_token(station_name)}/{iso}.mp4")


SILENT_MARKER = ".refreshed-2026-12-07"


def purge_cards_with_music_once() -> int:
    """The cards rendered before 2026-12-07 still carry the music and the
    old background: remove every rendered card (and its key) once, at a
    master's start; the Coming Up agent renders them again, silent and on
    the new background, within its window.
    A marker in the Coming Up folder says it was done. Returns the
    number of files removed."""
    root = bumpers_root_dir()
    if not root or not os.path.isdir(root):
        return 0
    marker = os.path.join(root, SILENT_MARKER)
    if os.path.exists(marker):
        return 0
    n = 0
    for st in os.listdir(root):
        d = os.path.join(root, st)
        if st.startswith(".") or not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            if name.endswith((".mp4", ".mp4.key")):
                try:
                    os.remove(os.path.join(d, name))
                    n += 1
                except OSError as e:  # noqa: PERF203
                    _log.debug("silent cards: could not remove %s: %s", name, e)
    try:
        with open(marker, "w", encoding="utf-8") as f:
            f.write("Coming Up cards: silent, the screens' background, from 2026-12-07\n")
    except OSError as e:
        _log.info("silent cards: marker not written: %s", e)
    if n:
        _log.info("Coming Up cards: removed %d old ones; they come back silent, on the new background", n)
    return n


def purge_station_bumpers(station_name: str, remove_dir: bool = False) -> int:
    """Delete EVERY generated bumper (and its .key / .tmp.mp4 siblings) for
    one station. Called on a schedule wipe/regen.

    Why this is necessary even though render_bumper_mp4 is content-keyed:
    the content-key re-render only fires when something calls
    ensure_bumper_rendered (the HLS broadcaster prep + the /media HTTP
    serve). A local TV player that reads the bumper file DIRECTLY off the
    NAS share never triggers that path, so a file left over from a prior
    generation would play as-is — advertising the old schedule's content.
    Wiping the station's bumper dir on regen guarantees no consumer, direct
    or HTTP, can serve a stale bumper; the agent re-renders fresh ones for
    the new schedule. Returns the number of files removed.

    ``remove_dir``: the station is gone (deleted), so its folder goes
    too once it is empty."""
    root = bumpers_root_dir()
    if not root:
        return 0
    sdir = os.path.join(root, _safe_token(station_name))
    if not os.path.isdir(sdir):
        return 0
    n = 0
    try:
        names = os.listdir(sdir)
    except OSError:
        return 0
    for name in names:
        fp = os.path.join(sdir, name)
        try:
            if os.path.isfile(fp):
                os.remove(fp)
                n += 1
        except OSError as e:  # noqa: PERF203
            _log.debug("bumper purge: could not remove %s: %s", fp, e)
    if remove_dir:
        try:
            os.rmdir(sdir)
        except OSError:
            pass        # something else is in there: leave it
    if n:
        _log.info("Purged %d bumper file(s) for %s%s", n, station_name,
                  " (station deleted)" if remove_dir else " on regen")
    return n


def bumpers_root_dir() -> Optional[str]:
    """The writable dir that `media/Coming_Up/...` maps to (master only):
    server_conf.library_roots' Coming_Up (or legacy Bumpers), else
    runtime/Coming_Up in the master's data folder. None on a player.

    The default (2026-12-02): nothing ever set the key on a fresh server,
    Docker or app; only servers configured by hand long ago had it, so
    "Coming Up Next" turned on for a station rendered nothing anywhere
    else."""
    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
        configured = root_from(conf.get("library_roots") or {})
        if configured:
            return configured
        if conf.get("role") != "master":
            return None
        from krevon.media_path import data_dir
        return os.path.join(data_dir(), "runtime", COMING_UP_ROOT_KEY)
    except Exception:
        return None


def is_bumper_path(path: str) -> bool:
    if not path or not isinstance(path, str):
        return False
    p = path[len("/app/"):] if path.startswith("/app/") else path
    return p.startswith(f"media/{COMING_UP_PATH_PREFIX}/")


def _abs_for_rel(rel_path: str) -> Optional[str]:
    """Map a media/Coming_Up/<station>/<file> rel path to its on-disk
    absolute path under the coming-up root."""
    root = bumpers_root_dir()
    if not root:
        return None
    p = rel_path[len("/app/"):] if rel_path.startswith("/app/") else rel_path
    prefix = f"media/{COMING_UP_PATH_PREFIX}/"
    if p.startswith(prefix):
        return os.path.join(root, p[len(prefix):])
    return None


def ensure_bumper_rendered(path: str, liquid=None) -> Optional[str]:
    """Given a media/Coming_Up/... path, return the on-disk file —
    rendering it on demand if missing. Reverses the path to
    (station, block-start), looks up that block's end_time in the live
    schedule as the boundary, and renders now/next/later. Returns the
    absolute path, or None if it can't be produced (no root, unknown
    block, nothing to resolve). Safe to call on the hot path: a cached
    file short-circuits immediately."""
    abs_path = _abs_for_rel(path)
    if not abs_path:
        return None
    # NOTE: no blind "file exists → return" short-circuit here. The path
    # is keyed by (station, boundary instant), which is stable across
    # regens — so an existing file may advertise content from a PRIOR
    # generation (e.g. the old fallback tag). We always resolve the
    # boundary and route through render_for_boundary, which re-renders
    # only when the content key changed (cheap no-op when unchanged).
    # Parse station + block-start key from media/Coming_Up/<station>/<iso>.mp4
    p = path[len("/app/"):] if path.startswith("/app/") else path
    parts = p.split("/")
    try:
        station = station_for_token(parts[2])
        iso = os.path.splitext(parts[3])[0]
        key_start = datetime.datetime.strptime(iso, "%Y%m%dT%H%M%S")
    except (IndexError, ValueError):
        return None
    from krevon.liquid_manager import LiquidManager
    liquid = liquid or LiquidManager()
    # Find the block whose start matches the key; its end is the boundary.
    try:
        blocks = liquid.get_schedule_by_name(station) or []
    except Exception:
        blocks = []
    boundary = None
    for b in blocks:
        if abs((b.start_time - key_start).total_seconds()) < 1:
            boundary = b.end_time
            break
    if boundary is None:
        return None
    try:
        return render_for_boundary(station, boundary, abs_path, liquid=liquid)
    except Exception as e:  # noqa: BLE001
        _log.warning("ensure_bumper_rendered failed for %s: %s", path, e)
        return None


def render_for_boundary(station_name: str, boundary_time, out_abs_path: str,
                        duration: float = DEFAULT_DURATION_SECONDS,
                        audio_path: Optional[str] = DEFAULT_AUDIO_PATH,
                        liquid=None, overwrite: bool = False
                        ) -> Optional[str]:
    """Resolve now/next/later for the boundary and render the bumper
    MP4 to out_abs_path. Returns the path, or None if the schedule had
    nothing to resolve (caller leaves the slot unrendered)."""
    ctx = resolve_coming_up(station_name, boundary_time, liquid=liquid)
    if ctx is None:
        return None
    return render_bumper_mp4(ctx, out_abs_path, duration=duration,
                             audio_path=audio_path, overwrite=overwrite)


# ----------------------------------------------------------------------
# Demo / CLI
# ----------------------------------------------------------------------

def _demo_context() -> BumperContext:
    return BumperContext(
        channel_name="SciFi",
        channel_number=7,
        channel_logo_path="/tmp/krevon_logos/scifi.webp",
        now=UpNextItem(title="Doctor Who", time_label="8:00",
                       subtitle="S07E11 · The Crimson Horror"),
        nxt=UpNextItem(title="Star Trek: Deep Space Nine", time_label="8:30"),
        later=UpNextItem(title="Babylon 5", time_label="10:00"),
    )


def _main(argv: List[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Render a Coming Up Next bumper.")
    ap.add_argument("--demo", metavar="OUT.mp4",
                    help="render a demo bumper MP4 to this path")
    ap.add_argument("--demo-png", metavar="OUT.png",
                    help="render just the demo card PNG to this path")
    ap.add_argument("--logo", help="override the ident/background image")
    ap.add_argument("--station", help="resolve a real bumper for this "
                    "station from the live schedule (master only)")
    ap.add_argument("--at", help="boundary time 'YYYY-MM-DD HH:MM' for "
                    "--station; defaults to the next block start")
    ap.add_argument("--no-audio", action="store_true",
                    help="encode silent (skip the guide-track bed)")
    args = ap.parse_args(argv)

    if args.station:
        import datetime as _dt
        if args.at:
            at = _dt.datetime.strptime(args.at, "%Y-%m-%d %H:%M")
        else:
            at = _dt.datetime.now()
        ctx = resolve_coming_up(args.station, at)
        if ctx is None:
            ap.error(f"no schedule block at/after {at} for {args.station}")
        print(f"resolved: NOW={ctx.now and ctx.now.title!r} "
              f"NEXT={ctx.nxt and ctx.nxt.title!r} "
              f"LATER={ctx.later and ctx.later.title!r} "
              f"logo={ctx.channel_logo_path}")
    else:
        ctx = _demo_context()
        if args.logo:
            ctx.channel_logo_path = args.logo

    audio = None if args.no_audio else DEFAULT_AUDIO_PATH
    if args.demo_png:
        render_card(ctx).save(args.demo_png)
        print("wrote", args.demo_png)
    if args.demo:
        render_bumper_mp4(ctx, args.demo, audio_path=audio, overwrite=True)
        print("wrote", args.demo)
    if not args.demo and not args.demo_png:
        ap.error("pass --demo OUT.mp4 and/or --demo-png OUT.png")
    return 0


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv[1:]))
