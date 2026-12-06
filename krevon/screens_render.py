"""Render Krevon's on-TV screens (Station ID, Goodnight, Off-air,
Stand-by) as ordinary video / image files.

The look is the owner-approved mockup (release review 2026-11-28): a
navy field lit by soft blue and violet light, Inter type, glass panels
with a highlight edge, the channel's own logo (no Krevon mark: 2026-12-04), a faint
grain and vignette. No yellow anywhere — every colour below is a blue,
violet, navy, pink, green or white, and nothing animates hue.

How a clip is made: Pillow draws the still layers once (text with the
vendored Inter font, panels, light, logos), and ffmpeg moves them with
time expressions (overlay x/y, a sliding crop) while encoding. The few
things that are not a plain slide — the receding grid and the sheen
on the Station ID tile, the twinkling stars on Goodnight — are drawn
per frame here and piped to ffmpeg as one extra layer. Everything runs
on the CPU: an NVENC encode next to Whisper's CUDA work faults the GPU
(2026-09-29), and these renders are small.

Run standalone for a look (writes the three clips + stand-by):

    python -m krevon.screens_render --demo OUTDIR [--name "Sitcom TV"
        --number 8 --logo path.webp --back "6:00 AM" --first "Title"]
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import os
import random
import subprocess
import sys
import tempfile
import threading
from typing import Callable, Iterator, List, Optional, Tuple

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from krevon import screens as _screens
from krevon.video_encoder import CPU_ENCODER as _CPU_ENCODER
from krevon.video_encoder import video_codec_args as _video_codec_args

_log = logging.getLogger("Krevon.screens_render")

# Bump when the look changes: every station's files are re-rendered.
STYLE_VERSION = 2   # 2: no Krevon mark on a household's screens (2026-12-04)

DESIGN_W, DESIGN_H = 1920, 1080
FPS = 30
ID_SECONDS = _screens.ID_SECONDS
GOODNIGHT_SECONDS = 20.0
# Off-air loops for hours; the Mac queues the file 200 times, so a
# three-minute loop covers ten hours. Every motion below repeats an
# exact whole number of times in it, so the loop has no seam.
OFFAIR_SECONDS = 180.0

_HERE = os.path.dirname(os.path.abspath(__file__))
FONT_PATH = os.path.join(_HERE, "server", "static", "fonts", "InterVariable.woff2")

# Palette (mockup). House blue #9fcaff for labels.
NAVY_ID = (6, 11, 24)
LABEL = (159, 202, 255)


@dataclasses.dataclass
class ScreenContext:
    """What a station's screens say. ``None`` everywhere = the shipped
    generic version (no channel, no time)."""
    channel_name: str = ""
    channel_number: Optional[int] = None
    logo_path: Optional[str] = None
    back_time: str = ""      # "6:00 AM"; "" = unknown
    back_day: str = ""       # "Saturday" when the return is a day away
    first_up: str = ""       # first programme after the off-air period
    daytime: bool = False    # goes off the air in the day: "for now", not "for tonight"

    @property
    def generic(self) -> bool:
        return not self.channel_name


# ---------------------------------------------------------------------
# Fonts
# ---------------------------------------------------------------------

_font_cache: dict = {}
_font_file: Optional[str] = None
_font_lock = threading.Lock()


def _font_source() -> str:
    """Path Pillow can open. Pillow reads WOFF2 directly when its
    FreeType has Brotli; otherwise the font is unpacked once to a TTF
    with fontTools (in the server image)."""
    global _font_file
    with _font_lock:
        if _font_file:
            return _font_file
        try:
            ImageFont.truetype(FONT_PATH, 12)
            _font_file = FONT_PATH
            return _font_file
        except OSError:
            pass
        from fontTools.ttLib import TTFont  # server image ships fontTools
        with open(FONT_PATH, "rb") as f:
            digest = hashlib.sha1(f.read()).hexdigest()[:12]
        out = os.path.join(tempfile.gettempdir(), f"krevon-inter-{digest}.ttf")
        if not os.path.isfile(out):
            font = TTFont(FONT_PATH)
            font.flavor = None
            tmp = out + f".{os.getpid()}.tmp"
            font.save(tmp)
            os.replace(tmp, out)
        _font_file = out
        return _font_file


def font(px: float, weight: int, css_px: Optional[float] = None) -> ImageFont.FreeTypeFont:
    """Inter at ``px`` output pixels and ``weight``. Optical size
    follows the design size like a browser does (14..32)."""
    size = max(1, int(round(px)))
    opsz = max(14.0, min(32.0, float(css_px if css_px is not None else px)))
    key = (size, weight, opsz)
    f = _font_cache.get(key)
    if f is None:
        f = ImageFont.truetype(_font_source(), size)
        try:
            axes = f.get_variation_axes()
            vals = []
            for ax in axes:
                nm = ax.get("name")
                nm = nm.decode() if isinstance(nm, bytes) else str(nm)
                if nm.lower().startswith("weight"):
                    vals.append(weight)
                elif nm.lower().startswith("optical"):
                    vals.append(opsz)
                else:
                    vals.append(ax.get("default"))
            f.set_variation_by_axes(vals)
        except Exception as e:  # noqa: BLE001
            _log.debug("Inter variation not applied (%s)", e)
        _font_cache[key] = f
    return f


def text_width(text: str, f: ImageFont.FreeTypeFont, tracking: float = 0.0) -> float:
    """CSS width: advance (with kerning) plus letter-spacing after
    every character, the last one included."""
    return f.getlength(text) + tracking * len(text)


def draw_text(img: Image.Image, x: float, baseline: float, text: str,
              f: ImageFont.FreeTypeFont, fill, tracking: float = 0.0) -> None:
    """Draw ``text`` with its baseline at ``baseline``; letter-spacing
    is added per character while keeping the font's kerning."""
    d = ImageDraw.Draw(img)
    if not tracking:
        d.text((x, baseline), text, font=f, fill=fill, anchor="ls")
        return
    for i, ch in enumerate(text):
        cx = x + f.getlength(text[:i]) + tracking * i
        d.text((cx, baseline), ch, font=f, fill=fill, anchor="ls")


def text_mask(size: Tuple[int, int], x: float, baseline: float, text: str,
              f: ImageFont.FreeTypeFont, tracking: float = 0.0) -> Image.Image:
    m = Image.new("L", size, 0)
    draw_text(m, x, baseline, text, f, 255, tracking)
    return m


def fit_font(text: str, px: float, weight: int, max_w: float,
             tracking_em: float = 0.0, css_px: Optional[float] = None,
             min_px: float = 8.0) -> Tuple[ImageFont.FreeTypeFont, str, float]:
    """Largest size <= px that fits; ellipsize at min size."""
    size = px
    while size >= min_px:
        f = font(size, weight, css_px)
        if text_width(text, f, tracking_em * size) <= max_w:
            return f, text, size
        size *= 0.94
    f = font(min_px, weight, css_px)
    t = text
    while t and text_width(t + "…", f, tracking_em * min_px) > max_w:
        t = t[:-1]
    return f, (t.rstrip() + "…") if t != text else text, min_px


# Inter's line box: ascender 0.96875 em, descender 0.2421875 em.
_ASC, _DESC = 0.96875, 0.2421875


def baseline_in_box(top: float, line_height: float, px: float) -> float:
    """Baseline of a single line laid out like CSS in a line box."""
    content = (_ASC + _DESC) * px
    return top + (line_height - content) / 2 + _ASC * px


# ---------------------------------------------------------------------
# Drawing helpers
# ---------------------------------------------------------------------

def _lerp(a, b, t):
    return a + (b - a) * t


def _stops_color(stops, t):
    """stops: [(pos 0..1, (r,g,b[,a]))]; linear interpolation."""
    if t <= stops[0][0]:
        return stops[0][1]
    for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
        if t <= p1:
            k = 0 if p1 == p0 else (t - p0) / (p1 - p0)
            return tuple(_lerp(a, b, k) for a, b in zip(c0, c1))
    return stops[-1][1]


def linear_gradient(size, stops, angle_deg: float = 180.0, mode="RGB") -> Image.Image:
    """CSS linear-gradient(angle, stops) over ``size``. Built on a small
    grid and resized (a linear ramp resizes exactly)."""
    w, h = size
    a = math.radians(angle_deg)
    dx, dy = math.sin(a), -math.cos(a)
    half = abs(w * dx) / 2 + abs(h * dy) / 2
    gw, gh = max(2, min(w, 64)), max(2, min(h, 64))
    if abs(dx) < 1e-6:      # vertical: one column, full height
        gw, gh = 1, max(2, h)
    elif abs(dy) < 1e-6:    # horizontal: one row, full width
        gw, gh = max(2, w), 1
    nb = len(mode)
    small = Image.new(mode, (gw, gh))
    px = small.load()
    for j in range(gh):
        y = (j + 0.5) / gh * h - h / 2
        for i in range(gw):
            x = (i + 0.5) / gw * w - w / 2
            t = 0.5 + (x * dx + y * dy) / (2 * half)
            c = _stops_color(stops, t)
            px[i, j] = tuple(int(round(v)) for v in c[:nb]) if nb > 1 else int(round(c[0]))
    if (gw, gh) == (w, h):
        return small
    return small.resize((w, h), Image.BILINEAR)


def smooth_field(size, fn, grid=8, mode="L") -> Image.Image:
    """Evaluate fn(x, y) -> value on a coarse grid and resize up — for
    smooth masks (vignette, radial fades)."""
    w, h = size
    gw, gh = max(2, w // grid), max(2, h // grid)
    small = Image.new(mode, (gw, gh))
    px = small.load()
    for j in range(gh):
        y = (j + 0.5) * h / gh
        for i in range(gw):
            x = (i + 0.5) * w / gw
            v = fn(x, y)
            px[i, j] = int(max(0, min(255, round(v))))
    return small.resize((w, h), Image.BICUBIC)


def rounded_mask(size, radius: float, ss: int = 4) -> Image.Image:
    """Anti-aliased rounded-rect mask (supersampled)."""
    w, h = size
    big = Image.new("L", (w * ss, h * ss), 0)
    ImageDraw.Draw(big).rounded_rectangle(
        (0, 0, w * ss - 1, h * ss - 1), radius=max(0, radius * ss), fill=255)
    return big.resize((w, h), Image.LANCZOS)


def ring_mask(size, radius: float, width: float, ss: int = 4) -> Image.Image:
    """The 1px rim of a rounded rect (for borders)."""
    outer = rounded_mask(size, radius, ss)
    w, h = size
    iw, ih = max(1, int(round(w - 2 * width))), max(1, int(round(h - 2 * width)))
    inner_small = rounded_mask((iw, ih), max(0, radius - width), ss)
    inner = Image.new("L", size, 0)
    inner.paste(inner_small, (int(round(width)), int(round(width))))
    return ImageChops.subtract(outer, inner)


def solid(size, rgba) -> Image.Image:
    return Image.new("RGBA", size, tuple(int(v) for v in rgba))


def with_alpha(img: Image.Image, mask: Image.Image, scale: float = 1.0) -> Image.Image:
    """img's colour, alpha = img alpha * mask * scale."""
    out = img.convert("RGBA")
    a = ImageChops.multiply(out.getchannel("A"), mask)
    if scale != 1.0:
        a = a.point(lambda v: int(v * scale + 0.5))
    out.putalpha(a)
    return out


def shadow(size, mask: Image.Image, pos, blur: float, rgba, spread: float = 0.0) -> Image.Image:
    """CSS box-shadow: ``mask`` placed at ``pos`` on a ``size`` canvas,
    grown by ``spread``, blurred (CSS blur radius = 2 sigma)."""
    canvas = Image.new("L", size, 0)
    m = mask
    if spread > 0:
        m = m.resize((max(1, int(m.width + 2 * spread)),
                      max(1, int(m.height + 2 * spread))), Image.BILINEAR)
        pos = (pos[0] - spread, pos[1] - spread)
    canvas.paste(m, (int(round(pos[0])), int(round(pos[1]))))
    if blur > 0:
        canvas = canvas.filter(ImageFilter.GaussianBlur(blur / 2))
    layer = Image.new("RGBA", size, tuple(rgba[:3]) + (0,))
    layer.putalpha(canvas.point(lambda v: int(v * rgba[3] / 255 + 0.5)))
    return layer


def blurred_disc(diameter: float, rgb, opacity: float, blur: float, s: float) -> Tuple[Image.Image, int]:
    """A CSS filter:blur() circle (``blur`` is the standard deviation
    there, unlike box-shadow), drawn small and scaled up — it is all
    soft light. Returns (RGBA image, padding in px)."""
    pad = int(math.ceil(blur * 3))
    full = int(math.ceil(diameter + 2 * pad))
    k = 4 if full > 64 else 1
    sm = max(2, full // k)
    m = Image.new("L", (sm, sm), 0)
    o = pad / k
    ImageDraw.Draw(m).ellipse((o, o, o + diameter / k, o + diameter / k), fill=255)
    m = m.filter(ImageFilter.GaussianBlur(blur / k))
    m = m.resize((full, full), Image.BICUBIC)
    m = m.point(lambda v: int(v * opacity + 0.5))
    img = Image.new("RGBA", (full, full), tuple(rgb) + (0,))
    img.putalpha(m)
    return img, pad


def vignette(size) -> Image.Image:
    """radial-gradient(ellipse at center, transparent 55%, rgba(0,0,0,.55))."""
    w, h = size
    rx, ry = w / 2 * math.sqrt(2), h / 2 * math.sqrt(2)

    def fn(x, y):
        r = math.hypot((x - w / 2) / rx, (y - h / 2) / ry)
        t = max(0.0, min(1.0, (r - 0.55) / 0.45))
        return 255 * 0.55 * t
    a = smooth_field(size, fn, grid=8)
    v = Image.new("RGBA", size, (0, 0, 0, 0))
    v.putalpha(a)
    return v


def apply_grain(img: Image.Image, opacity: float = 0.07) -> Image.Image:
    """Bake the mockup's grain (overlay blend, 7 %) into a still layer.
    It also dithers the dark gradients against banding."""
    base = img.convert("RGB")
    n = Image.effect_noise(base.size, 40).convert("RGB")
    over = ImageChops.overlay(base, n)
    return Image.blend(base, over, opacity)


def glass(size, radius: float, s: float, *, top=(255, 255, 255, 26),
          bottom=(255, 255, 255, 8), border=(255, 255, 255, 36),
          highlight=(255, 255, 255, 46), angle=160.0) -> Image.Image:
    """The mockup's .glass panel (without its drop shadow): a 160deg
    white sheen 10 %->3 %, a 1px rim at 14 % and a 1px top highlight."""
    w, h = size
    mask = rounded_mask(size, radius)
    fill = linear_gradient(size, [(0, top), (1, bottom)], angle, mode="RGBA")
    out = with_alpha(fill, mask)
    bw = max(1.0, 1.0 * s)
    rim = ring_mask(size, radius, bw)
    out.alpha_composite(with_alpha(solid(size, border), rim))
    # inset 0 1px 0: a light line hugging the top inside edge
    hl = Image.new("L", size, 0)
    shifted = Image.new("L", size, 0)
    shifted.paste(mask, (0, int(round(bw))))
    hl = ImageChops.subtract(mask, shifted)
    fade = linear_gradient(size, [(0, (255,)), (0.5, (0,)), (1, (0,))], 180, mode="L")
    hl = ImageChops.multiply(hl, fade.point(lambda v: min(255, v * 2)))
    out.alpha_composite(with_alpha(solid(size, highlight), hl))
    return out


def load_logo(path: Optional[str]) -> Optional[Image.Image]:
    if not path or not os.path.isfile(path):
        return None
    try:
        im = Image.open(path)
        im.load()
        im = im.convert("RGBA")
        bbox = im.getchannel("A").getbbox()
        if bbox:
            im = im.crop(bbox)
        return im
    except Exception as e:  # noqa: BLE001
        _log.info("screens: logo %s could not be read (%s) — drawn without it", path, e)
        return None


def fit_into(im: Image.Image, box_w: float, box_h: float) -> Image.Image:
    k = min(box_w / im.width, box_h / im.height)
    return im.resize((max(1, int(round(im.width * k))), max(1, int(round(im.height * k)))),
                     Image.LANCZOS)


def drop_shadow_of(im: Image.Image, dy: float, blur: float, alpha: float) -> Tuple[Image.Image, int]:
    """CSS filter: drop-shadow — shadow shaped like the image's alpha."""
    pad = int(math.ceil(blur * 1.5 + abs(dy)))
    w, h = im.width + 2 * pad, im.height + 2 * pad
    a = Image.new("L", (w, h), 0)
    a.paste(im.getchannel("A"), (pad, pad + int(round(dy))))
    a = a.filter(ImageFilter.GaussianBlur(blur / 2)).point(lambda v: int(v * alpha + 0.5))
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    out.putalpha(a)
    out.alpha_composite(im, (pad, pad))
    return out, pad


# ---------------------------------------------------------------------
# ffmpeg
# ---------------------------------------------------------------------

def _nice_prefix() -> List[str]:
    from krevon.low_priority import nice_prefix
    return nice_prefix(15)


def _encode(inputs: List[List[str]], graph: str, out_path: str, duration: float,
            fps: int, *, pipe_frames: Optional[Iterator[bytes]] = None,
            crf: int = 21, x264: str = "aq-mode=3:keyint=150:min-keyint=30",
            timeout: float = 900.0, threads: int = 2,
            key_frames: Optional[str] = None) -> None:
    """Run one ffmpeg: ``inputs`` (lists of input args), a filter graph
    that ends in [v], silent stereo AAC, H.264 into ``out_path``
    (atomically). ``pipe_frames`` feeds input ``pipe:0``."""
    cmd = _nice_prefix() + ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-filter_complex_threads", str(threads)]
    for a in inputs:
        cmd += a
    n_in = len(inputs)
    cmd += ["-f", "lavfi", "-t", f"{duration:.3f}",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    cmd += ["-filter_complex", graph, "-map", "[v]", "-map", f"{n_in}:a",
            "-t", f"{duration:.3f}", "-r", str(fps), "-threads", str(threads),
            *_video_codec_args(crf=crf, preset="medium", maxrate_kbps=None,
                               profile="high", level="4.1", encoder=_CPU_ENCODER),
            # aq-mode 3 spends bits on the dark gradients (less banding).
            "-x264-params", x264,
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
            *(["-force_key_frames", key_frames] if key_frames else []),
            "-c:a", "aac", "-b:a", "48k", "-ac", "2", "-ar", "48000",
            "-movflags", "+faststart", out_path]
    errf = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if pipe_frames is not None else subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=errf)
    killer = threading.Timer(timeout, proc.kill)
    killer.daemon = True
    killer.start()
    try:
        if pipe_frames is not None:
            try:
                for buf in pipe_frames:
                    proc.stdin.write(buf)
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        rc = proc.wait()
    finally:
        killer.cancel()
    if rc != 0:
        errf.seek(0)
        tail = errf.read()[-600:].decode("utf-8", "replace")
        raise RuntimeError(f"screens ffmpeg failed (rc={rc}): {tail}")


def _f(v: float) -> str:
    return f"{v:.4f}"


# ---------------------------------------------------------------------
# Station ID
# ---------------------------------------------------------------------

def _grid_projection(W: int, H: int):
    """The mockup's floor grid: an element the size of the screen,
    transform perspective(900px) rotateX(58deg) translateY(260px)
    scale(1.6) about its centre. Returns plane->screen functions."""
    s = W / DESIGN_W
    d = 900 * s
    th = math.radians(58)
    cx, cy = W / 2, H / 2

    def proj(x, y):
        X = 1.6 * (x - cx)
        Y = 1.6 * (y - cy) + 260 * s
        z = Y * math.sin(th)
        k = d / (d - z)
        return cx + X * k, cy + Y * math.cos(th) * k
    return proj


def _grid_layers(W: int, H: int):
    """Static parts of the grid in screen space: the vertical lines
    (they do not move) and the radial fade, both already projected."""
    s = W / DESIGN_W
    proj = _grid_projection(W, H)
    # Plane-space mask: radial-gradient(ellipse at 50% 60%, #000 20%,
    # transparent 70%) — the ellipse through the farthest corner.
    mcx, mcy = W * 0.5, H * 0.6
    k = (W / 2) / min(mcy, H - mcy)
    ry = math.hypot((W / 2) / k, mcy)
    rx = ry * k

    def plane_mask(x, y):
        r = math.hypot((x - mcx) / rx, (y - mcy) / ry)
        return max(0.0, min(1.0, (0.7 - r) / 0.5))

    # Inverse map screen -> plane by sampling the forward map densely
    # is awkward; instead draw everything in plane space at 2x and warp
    # it with Pillow's perspective transform (exact for a plane).
    ss = 2
    pw, ph = W * ss, H * ss
    # Corners: plane (0,0),(W,0),(W,H),(0,H) -> screen
    src = [(0, 0), (W, 0), (W, H), (0, H)]
    dst = [proj(x, y) for x, y in src]
    coeffs = _perspective_coeffs(dst, [(x * ss, y * ss) for x, y in src])
    mask_small = smooth_field((W, H), lambda x, y: 255 * plane_mask(x, y), grid=8)
    vlines = Image.new("L", (pw, ph), 0)
    dv = ImageDraw.Draw(vlines)
    step = 120 * s * ss
    x = 0.0
    while x <= pw:
        dv.rectangle((x, 0, x + max(1, ss * s) - 1, ph), fill=255)
        x += step
    vl = ImageChops.multiply(vlines, mask_small.resize((pw, ph), Image.BILINEAR))
    v_screen = vl.transform((W, H), Image.PERSPECTIVE, coeffs, Image.BICUBIC)
    m_screen = mask_small.resize((pw, ph), Image.BILINEAR).transform(
        (W, H), Image.PERSPECTIVE, coeffs, Image.BILINEAR)
    return v_screen, m_screen, proj, plane_mask, (mcx, mcy, rx, ry)


def _perspective_coeffs(screen_pts, plane_pts):
    """Coefficients for Image.transform(PERSPECTIVE): for each output
    (screen) pixel, where to sample in the input (plane) image."""
    A = []
    B = []
    for (x, y), (u, v) in zip(screen_pts, plane_pts):
        A.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        A.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        B += [u, v]
    return _solve8(A, B)


def _solve8(A, B):
    n = 8
    M = [row[:] + [b] for row, b in zip(A, B)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        M[c], M[p] = M[p], M[c]
        pv = M[c][c]
        M[c] = [v / pv for v in M[c]]
        for r in range(n):
            if r != c:
                f = M[r][c]
                M[r] = [a - f * b for a, b in zip(M[r], M[c])]
    return [M[i][n] for i in range(n)]


def _station_id_layers(ctx: ScreenContext, W: int, H: int):
    s = W / DESIGN_W
    # Glass tile 460x460, r96, centred at 42 % height.
    tile = int(round(460 * s))
    tx = (W - tile) / 2
    ty = 0.42 * H - tile / 2
    r = 96 * s
    tmask = rounded_mask((tile, tile), r)
    tile_img = glass((tile, tile), r, s)
    logo = load_logo(ctx.logo_path)
    if logo is not None:
        lg = fit_into(logo, 400 * s, 400 * s)
        lg, pad = drop_shadow_of(lg, 18 * s, 30 * s, 0.45)
        layer = Image.new("RGBA", (tile, tile), (0, 0, 0, 0))
        layer.alpha_composite(lg, (int(round((tile - lg.width) / 2)),
                                   int(round((tile - lg.height) / 2))))
        tile_img.alpha_composite(with_alpha(layer, tmask))
    else:
        # No logo yet: the channel number, big, in the glass.
        num = str(ctx.channel_number or "")
        if num:
            f = font(250 * s, 700, 250)
            w = text_width(num, f)
            bl = baseline_in_box(0, tile, 250 * s) - 10 * s
            draw_text(tile_img, (tile - w) / 2, bl, num, f, (232, 240, 255, 235))
    # Tile drop shadow: 0 30px 80px rgba(0,0,0,.45)
    spad = int(math.ceil(80 * s * 1.3 + 30 * s))
    tw = tile + 2 * spad
    tile_full = shadow((tw, tw), tmask, (spad, spad + 30 * s), 80 * s, (0, 0, 0, 115))
    tile_full.alpha_composite(tile_img, (spad, spad))

    # Static top layer: name, chip, brand, vignette.
    top = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    name = ctx.channel_name or "Krevon"
    f, name, px = fit_font(name, 96 * s, 650, W - 240 * s, -0.02, css_px=96)
    nw = text_width(name, f, -0.02 * px)
    nb = baseline_in_box(0.69 * H, 1.21 * px, px)
    nm = text_mask((W, H), (W - nw) / 2, nb, name, f, -0.02 * px)
    # text-shadow: 0 8px 40px rgba(31,95,209,.6)
    glow = Image.new("L", (W, H), 0)
    glow.paste(nm, (0, int(round(8 * s))))
    glow = glow.filter(ImageFilter.GaussianBlur(20 * s)).point(lambda v: int(v * 0.6 + 0.5))
    gl = Image.new("RGBA", (W, H), (31, 95, 209, 0))
    gl.putalpha(glow)
    top.alpha_composite(gl)
    top.alpha_composite(with_alpha(solid((W, H), (255, 255, 255, 255)), nm))
    # Chip "CH n"
    if ctx.channel_number is not None:
        label = f"CH {ctx.channel_number}"
        cf = font(26 * s, 700, 26)
        lw = text_width(label, cf)
        cw = int(round(lw + 60 * s))
        chh = int(round(26 * 1.21 * s + 28 * s))
        cx = int(round((W - cw) / 2))
        cy = int(round(0.81 * H))
        cmask = rounded_mask((cw, chh), chh / 2)
        top.alpha_composite(shadow((W, H), cmask, (cx, cy + 30 * s), 80 * s, (0, 0, 0, 115)))
        chip = glass((cw, chh), chh / 2, s)
        draw_text(chip, 30 * s, baseline_in_box(14 * s, 26 * 1.21 * s, 26 * s), label, cf,
                  (255, 255, 255, 255))
        top.alpha_composite(chip, (cx, cy))
    top.alpha_composite(vignette((W, H)))
    return tile_full, spad, (tx, ty), tmask, top


def _id_motion(W: int, s: float):
    """Orb drift, one out-and-back per loop: (diameter, colour, opacity, x0, y0,
    dx, dy, phase)."""
    return [
        (900 * s, (31, 95, 209), 0.75, -120 * s, -260 * s, 70 * s, 50 * s, 0.0),
        (800 * s, (109, 63, 214), 0.75, W - 600 * s, (1080 - 480) * s, -80 * s, -40 * s, 0.33),
        (520 * s, (56, 189, 248), 0.35, 0.55 * W, 0.20 * 1080 * s, 60 * s, 45 * s, 0.6),
    ]


def render_station_id(ctx: ScreenContext, out_path: str, *, width: int = DESIGN_W,
                      height: int = DESIGN_H, fps: int = FPS,
                      duration: float = ID_SECONDS, timeout: float = 600.0) -> str:
    W, H = width - width % 2, height - height % 2
    s = W / DESIGN_W
    L = float(duration)
    with tempfile.TemporaryDirectory(prefix="krevon-screens-") as td:
        tile_full, spad, (tx, ty), tmask, top = _station_id_layers(ctx, W, H)
        top_p = os.path.join(td, "top.png")
        top.save(top_p)
        inputs: List[List[str]] = [
            ["-f", "lavfi", "-i",
             f"color=c=0x{NAVY_ID[0]:02x}{NAVY_ID[1]:02x}{NAVY_ID[2]:02x}:s={W}x{H}:r={fps}:d={L:.3f}"],
        ]
        graph = ["[0:v]format=gbrp[b0]"]
        last = "b0"
        for i, (dia, rgb, op, x0, y0, dx, dy, ph) in enumerate(_id_motion(W, s)):
            img, pad = blurred_disc(dia, rgb, op, 90 * s, s)
            p = os.path.join(td, f"orb{i}.png")
            img.save(p)
            inputs.append(["-i", p])
            idx = len(inputs) - 1
            # 0 -> d -> 0 once per loop, eased (cos), phase-shifted
            ex = f"({_f(x0 - pad)}+{_f(dx)}*(1-cos(2*PI*(t/{L}+{ph})))/2)"
            ey = f"({_f(y0 - pad)}+{_f(dy)}*(1-cos(2*PI*(t/{L}+{ph})))/2)"
            graph.append(f"[{last}][{idx}:v]overlay=x='{ex}':y='{ey}':format=gbrp:eof_action=repeat[b{i + 1}]")
            last = f"b{i + 1}"
        # Per-frame layer: grid + floating tile + sheen.
        inputs.append(["-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{W}x{H}",
                       "-framerate", str(fps), "-i", "pipe:0"])
        pidx = len(inputs) - 1
        inputs.append(["-i", top_p])
        tidx = len(inputs) - 1
        graph.append(f"[{last}][{pidx}:v]overlay=format=gbrp:shortest=1[l1]")
        graph.append(f"[l1][{tidx}:v]overlay=format=gbrp:eof_action=repeat[l2]")
        graph.append("[l2]scale=out_color_matrix=bt709:out_range=tv,format=yuv420p[v]")
        frames = _id_frames(W, H, fps, L, tile_full, spad, (tx, ty), tmask)
        _encode(inputs, ";".join(graph), out_path, L, fps, pipe_frames=frames,
                crf=21, timeout=timeout)
    return out_path


def _id_frames(W, H, fps, L, tile_full, spad, tile_pos, tmask) -> Iterator[bytes]:
    s = W / DESIGN_W
    v_screen, m_screen, proj, plane_mask, _m = _grid_layers(W, H)
    tile = tmask.width
    tx, ty = tile_pos
    n = int(round(L * fps))
    step = 120 * s
    # The horizontal lines march one grid step per loop (mockup: 8 s).
    speed = step / L
    line_alpha = 0.6 * 0.10 * 255          # rgba(255,255,255,.6) at opacity .10
    v_alpha = v_screen.point(lambda v: int(v * 0.6 * 0.10 + 0.5))
    # Sheen: linear-gradient(115deg, transparent 35%, rgba(255,255,255,.28)
    # 48%, transparent 60%) sized 300 % and swept across the tile.
    band_w = tile * 3
    band = linear_gradient((band_w, tile), [(0, (0,)), (0.35, (0,)), (0.48, (int(0.28 * 255),)),
                                            (0.60, (0,)), (1, (0,))], 115, mode="L")
    sheen_period = L / 2.0           # two sweeps per loop (mockup 5.5 s)
    float_period = L / 2.0           # tile floats up 14px and back (mockup 7 s)
    white = Image.new("RGBA", (W, H), (255, 255, 255, 0))
    white_tile = Image.new("RGBA", (tile, tile), (255, 255, 255, 0))
    for i in range(n):
        t = i / fps
        # grid: horizontal lines at plane y = k*step + phase
        phase = (t * speed) % step
        hl = Image.new("L", (W, H), 0)
        dh = ImageDraw.Draw(hl)
        y = phase - step
        while y <= H + step:
            _sx0, sy0 = proj(W / 2, y)
            _sx1, sy1 = proj(W / 2, y + max(1.0, s))
            a, b = min(sy0, sy1), max(sy0, sy1)
            # anti-aliased: each pixel row gets the share of the
            # projected line that falls into it
            for row in range(int(math.floor(a)), int(math.ceil(b)) + 1):
                cov = max(0.0, min(b, row + 1) - max(a, row))
                if cov > 0 and 0 <= row < H:
                    dh.rectangle((0, row, W, row), fill=int(min(255, cov * 255)))
            y += step
        hl = ImageChops.multiply(hl, m_screen).point(lambda v: int(v * 0.06 + 0.5))
        g = ImageChops.lighter(hl, v_alpha)
        # float: translateY(-14px) at the middle of each period, eased
        fy = -14 * s * (1 - math.cos(2 * math.pi * t / float_period)) / 2
        px, py = int(round(tx)), int(round(ty + fy))
        # The glass tile blurs what is behind it: no grid under it.
        g.paste(0, (px, py, px + tile, py + tile), tmask)
        frame = white.copy()
        frame.putalpha(g)
        frame.alpha_composite(tile_full, (px - spad, py - spad))
        # sheen: background-position 120% -> -60% over the first 60 %
        ph = (t % sheen_period) / sheen_period
        if ph < 0.6:
            k = ph / 0.6
            k = k * k * (3 - 2 * k)
            pos = 1.2 + (-0.6 - 1.2) * k          # background-position %
            off = int(round(pos * (tile - band_w)))  # CSS: (container-image)*pos
            sh = band.crop((-off, 0, -off + tile, tile)) if -off >= 0 else None
            if sh is None:
                sh = Image.new("L", (tile, tile), 0)
                sh.paste(band, (off, 0))
            sh = ImageChops.multiply(sh, tmask)
            st = white_tile.copy()
            st.putalpha(sh)
            frame.alpha_composite(st, (px, py))
        yield frame.tobytes()


# ---------------------------------------------------------------------
# Goodnight
# ---------------------------------------------------------------------

def _bezier_path(cmds, s, ox, oy, steps=24):
    pts = []
    cur = None
    for c in cmds:
        if c[0] == "M":
            cur = c[1]
            pts.append(cur)
        elif c[0] == "C":
            p0 = cur
            p1, p2, p3 = c[1], c[2], c[3]
            for k in range(1, steps + 1):
                t = k / steps
                mt = 1 - t
                x = mt**3 * p0[0] + 3 * mt * mt * t * p1[0] + 3 * mt * t * t * p2[0] + t**3 * p3[0]
                y = mt**3 * p0[1] + 3 * mt * mt * t * p1[1] + 3 * mt * t * t * p2[1] + t**3 * p3[1]
                pts.append((x, y))
            cur = p3
        elif c[0] == "L":
            cur = c[1]
            pts.append(cur)
    return [(ox + x * s, oy + y * s) for x, y in pts]


_HILLS = [
    ((20, 26, 68), 0.85, [("M", (0, 260)), ("C", (220, 190), (380, 250), (560, 210)),
                          ("C", (760, 165), (920, 240), (1120, 200)),
                          ("C", (1320, 160), (1500, 230), (1700, 190)),
                          ("C", (1800, 170), (1880, 185), (1920, 175)),
                          ("L", (1920, 420)), ("L", (0, 420))]),
    ((12, 16, 48), 1.0, [("M", (0, 320)), ("C", (260, 270), (420, 330), (640, 300)),
                         ("C", (860, 270), (1000, 330), (1240, 300)),
                         ("C", (1480, 270), (1660, 330), (1920, 290)),
                         ("L", (1920, 420)), ("L", (0, 420))]),
    ((6, 8, 24), 1.0, [("M", (0, 380)), ("C", (300, 350), (520, 395), (800, 372)),
                       ("C", (1080, 350), (1300, 398), (1600, 372)),
                       ("C", (1760, 360), (1860, 370), (1920, 365)),
                       ("L", (1920, 420)), ("L", (0, 420))]),
]


def _goodnight_layers(ctx: ScreenContext, W: int, H: int, with_vignette: bool = True,
                      ground: Optional[List[Image.Image]] = None):
    s = W / DESIGN_W
    sky = linear_gradient((W, H), [(0, (4, 8, 20)), (0.45, (10, 21, 52)),
                                   (0.78, (36, 36, 94)), (1.0, (75, 44, 110))], 180)
    sky = apply_grain(sky)

    # Moon 170px at right 300 / top 170 with two soft glows.
    md = 170 * s
    pad = int(math.ceil((120 + 260) * s))
    msz = int(math.ceil(md + 2 * pad))
    moon = Image.new("RGBA", (msz, msz), (0, 0, 0, 0))
    disc = Image.new("L", (int(md), int(md)), 0)
    disc = rounded_mask((int(round(md)), int(round(md))), md / 2)
    moon.alpha_composite(shadow((msz, msz), disc, (pad, pad), 260 * s, (120, 140, 255, 38), spread=120 * s))
    moon.alpha_composite(shadow((msz, msz), disc, (pad, pad), 120 * s, (160, 190, 255, 89), spread=40 * s))
    dn = disc.width
    # radial-gradient(circle at 35% 35%, #fff, #dbe6ff 55%, #b4c6f0)
    cx, cy = 0.35 * dn, 0.35 * dn
    far = math.hypot(dn - cx, dn - cy)
    face = Image.new("RGB", (dn, dn))
    fp = face.load()
    for j in range(dn):
        for i in range(dn):
            t = math.hypot(i + 0.5 - cx, j + 0.5 - cy) / far
            c = _stops_color([(0, (255, 255, 255)), (0.55, (219, 230, 255)), (1, (180, 198, 240))], t)
            fp[i, j] = tuple(int(round(v)) for v in c)
    face = face.convert("RGBA")
    # craters
    for (px_, py_, rr, a) in ((0.62, 0.40, 0.09, 0.35), (0.40, 0.66, 0.07, 0.28), (0.70, 0.70, 0.05, 0.22)):
        ccx, ccy = px_ * dn, py_ * dn
        farc = max(math.hypot(ccx - x0, ccy - y0) for x0 in (0, dn) for y0 in (0, dn))
        rad = rr * farc
        cm = Image.new("L", (dn * 4, dn * 4), 0)
        ImageDraw.Draw(cm).ellipse(((ccx - rad) * 4, (ccy - rad) * 4, (ccx + rad) * 4, (ccy + rad) * 4),
                                   fill=int(255 * a))
        cm = cm.resize((dn, dn), Image.LANCZOS)
        cr = Image.new("RGBA", (dn, dn), (120, 140, 190, 0))
        cr.putalpha(cm)
        face.alpha_composite(cr)
    face.putalpha(disc)
    moon.alpha_composite(face, (pad, pad))
    moon_pos = (W - 300 * s - md - pad, 170 * s - pad)

    # Foreground: hills, copy, glass, vignette.
    top = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    # The hills on their own layer when asked (the off-air loop keeps them
    # still while the text drifts), else under the text as before.
    hills = top if ground is None else Image.new("RGBA", (W, H), (0, 0, 0, 0))
    if ground is not None:
        ground.append(hills)
    hills_top = H - 420 * s
    for rgb, op, cmds in _HILLS:
        ss = 4
        m = Image.new("L", (W * ss // 2, int(420 * s) * ss // 2 + 2), 0)
        pts = _bezier_path(cmds, s * ss / 2, 0, 0)
        ImageDraw.Draw(m).polygon(pts, fill=255)
        m = m.resize((W, int(420 * s) + 1), Image.LANCZOS)
        layer = Image.new("RGBA", m.size, rgb + (0,))
        layer.putalpha(m.point(lambda v: int(v * op + 0.5)))
        hills.alpha_composite(layer, (0, int(round(hills_top))))

    stars_keepout: List[Tuple[float, float, float, float]] = []
    x0 = 150 * s
    y = 300 * s
    if not ctx.generic:
        # Station row: 72px glass logo tile + NAME (28px, .2em, uppercase)
        tile = int(round(72 * s))
        lg = load_logo(ctx.logo_path)
        tx = x0
        name_x = x0
        if lg is not None:
            tmask = rounded_mask((tile, tile), 18 * s)
            top.alpha_composite(shadow((W, H), tmask, (x0, y + 30 * s), 80 * s, (0, 0, 0, 115)))
            g = glass((tile, tile), 18 * s, s)
            inner = fit_into(lg, 0.72 * (tile - 16 * s), 0.72 * (tile - 16 * s))
            g.alpha_composite(inner, (int(round((tile - inner.width) / 2)), int(round((tile - inner.height) / 2))))
            top.alpha_composite(g, (int(round(tx)), int(round(y))))
            stars_keepout.append((tx, y, tx + tile, y + tile))
            name_x = x0 + tile + 20 * s
        label = ctx.channel_name.upper()
        f, label, px = fit_font(label, 28 * s, 600, W - name_x - 200 * s, 0.2, css_px=28)
        draw_text(top, name_x, baseline_in_box(y, 72 * s, px), label, f, LABEL + (255,), 0.2 * px)
        y += 72 * s + 34 * s
    else:
        y += 40 * s
    # h1 two lines, 118px/700, -.03em, gradient #fff -> #c9d8ff
    hf = font(118 * s, 700, 118)
    lh = 118 * 1.02 * s
    hm = Image.new("L", (W, H), 0)
    # A channel that signs off in the day (2026-12-02: Test TV went dark
    # at 9:40 AM and said "That's all for tonight").
    for k, line in enumerate(("That's all", "for now" if ctx.daytime else "for tonight")):
        hm = ImageChops.lighter(hm, text_mask((W, H), x0, baseline_in_box(y + k * lh, lh, 118 * s),
                                              line, hf, -0.03 * 118 * s))
    grad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    g2 = linear_gradient((W, int(round(2 * lh))), [(0, (255, 255, 255)), (1, (201, 216, 255))], 180)
    grad.paste(g2.convert("RGBA"), (0, int(round(y))))
    top.alpha_composite(with_alpha(grad, hm))
    y += 2 * lh + 26 * s
    # back line, 40px
    bf = font(40 * s, 400, 40)
    bbf = font(40 * s, 650, 40)
    bl = baseline_in_box(y, 40 * 1.21 * s, 40 * s)
    if ctx.back_time:
        lead = f"We're back {ctx.back_day} at " if ctx.back_day else "We're back at "
        draw_text(top, x0, bl, lead, bf, (216, 227, 255, 255))
        draw_text(top, x0 + text_width(lead, bf), bl, ctx.back_time, bbf, (255, 255, 255, 255))
    else:
        draw_text(top, x0, bl, "We'll be back soon", bf, (216, 227, 255, 255))
    y += 40 * 1.21 * s
    # FIRST UP glass chip
    if ctx.first_up:
        y += 44 * s
        lf = font(20 * s, 600, 20)
        tf, title, tpx = fit_font(ctx.first_up, 30 * s, 400, 1000 * s, 0.0, css_px=30)
        lw = text_width("FIRST UP", lf, 0.25 * 20 * s)
        tw = text_width(title, tf)
        cw = int(round(34 * s + lw + 22 * s + tw + 34 * s))
        chh = int(round(36.3 * s + 40 * s))
        cmask = rounded_mask((cw, chh), 24 * s)
        top.alpha_composite(shadow((W, H), cmask, (x0, y + 30 * s), 80 * s, (0, 0, 0, 115)))
        chip = glass((cw, chh), 24 * s, s)
        inner_top = 20 * s
        draw_text(chip, 34 * s, baseline_in_box(inner_top + (36.3 - 24.2) / 2 * s, 24.2 * s, 20 * s),
                  "FIRST UP", lf, LABEL + (255,), 0.25 * 20 * s)
        draw_text(chip, 34 * s + lw + 22 * s, baseline_in_box(inner_top, 36.3 * s, tpx), title, tf,
                  (219, 230, 255, 255))
        top.alpha_composite(chip, (int(round(x0)), int(round(y))))
        stars_keepout.append((x0, y, x0 + cw, y + chh))
    if with_vignette:
        top.alpha_composite(vignette((W, H)))
    return sky, moon, moon_pos, top, stars_keepout


def _star_field(W, H, keepout, seed=42):
    s = W / DESIGN_W
    rnd = random.Random(seed)
    stars = []
    for _ in range(140):
        r = rnd.random()
        sz = (3.5 if r < 0.08 else 2.2 if r < 0.3 else 1.4) * s
        x = rnd.random() * 1.10 * W
        y = rnd.random() * 0.75 * H
        op = 0.4 + rnd.random() * 0.6
        dur = 3 + rnd.random() * 4
        delay = rnd.random() * 5
        if x > W or any(a - 8 * s <= x <= c + 8 * s and b - 8 * s <= y <= d + 8 * s
                        for a, b, c, d in keepout):
            continue
        # sub-pixel sprite
        ss = 8
        n = int(math.ceil(sz)) + 2
        m = Image.new("L", (n * ss, n * ss), 0)
        fx, fy = x - math.floor(x), y - math.floor(y)
        ImageDraw.Draw(m).ellipse(((1 + fx) * ss - sz * ss / 2,
                                   (1 + fy) * ss - sz * ss / 2,
                                   (1 + fx) * ss + sz * ss / 2,
                                   (1 + fy) * ss + sz * ss / 2), fill=255)
        m = m.resize((n, n), Image.BOX)
        stars.append((int(math.floor(x)) - 1, int(math.floor(y)) - 1, m, op, dur, delay))
    return stars


def _goodnight_frames(W, H, fps, L, stars) -> Iterator[bytes]:
    n = int(round(L * fps))
    for i in range(n):
        t = i / fps
        a = Image.new("L", (W, H), 0)
        for x, y, m, op, dur, delay in stars:
            # @keyframes tw {50% {opacity:.15}}, ease-in-out
            ph = ((t + delay) % dur) / dur
            k = 1 - abs(2 * ph - 1)            # 0 -> 1 -> 0
            k = k * k * (3 - 2 * k)
            o = op + (0.15 - op) * k
            a.paste(int(255 * o), (x, y, x + m.width, y + m.height), m)
        yield a.tobytes()


def render_goodnight(ctx: Optional[ScreenContext], out_path: str, *, width: int = DESIGN_W,
                     height: int = DESIGN_H, fps: int = FPS,
                     duration: float = GOODNIGHT_SECONDS, timeout: float = 600.0,
                     offair_seconds: float = OFFAIR_SECONDS) -> str:
    """Goodnight: fades in once, then hands over to the Off-air loop with
    no join you can see (2026-12-04, on a Mac player: the goodnight
    showed, faded, then started over). Its last
    frame is the loop's first: no fade-out, the moon rises into the spot
    the loop starts from, and the stars twinkle on the loop's own periods,
    shifted so they carry straight on."""
    ctx = ctx or ScreenContext()
    W, H = width - width % 2, height - height % 2
    s = W / DESIGN_W
    L = float(duration)
    with tempfile.TemporaryDirectory(prefix="krevon-screens-") as td:
        sky, moon, (mx, my), top, keep = _goodnight_layers(ctx, W, H)
        paths = {}
        for k, im in (("sky", sky), ("moon", moon), ("top", top)):
            paths[k] = os.path.join(td, f"{k}.png")
            im.save(paths[k])
        inputs = [
            ["-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r={fps}:d={L:.3f}"],
            ["-i", paths["sky"]],
            ["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}", "-framerate", str(fps), "-i", "pipe:0"],
            ["-f", "lavfi", "-i", f"color=c=white:s={W}x{H}:r={fps}:d={L:.3f}"],
            ["-i", paths["moon"]],
            ["-i", paths["top"]],
        ]
        # The moon rises 20px over the clip (ease-in-out; the mockup's
        # 40px in 40 s) and stops where the Off-air loop starts it.
        rise = f"({_f(my)}+{_f(20 * s)}*(1+cos(PI*t/{_f(L)}))/2)"
        graph = ";".join([
            "[0:v]format=gbrp[b]",
            "[b][1:v]overlay=format=gbrp:eof_action=repeat[sky]",
            "[3:v]format=gbrap[w]",
            "[w][2:v]alphamerge[stars]",
            "[sky][stars]overlay=format=gbrp:shortest=1[s1]",
            f"[s1][4:v]overlay=x={_f(mx)}:y='{rise}':format=gbrp:eof_action=repeat[s2]",
            "[s2][5:v]overlay=format=gbrp:eof_action=repeat[s3]",
            "[s3]fade=t=in:st=0:d=0.8,"
            "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p[v]",
        ])
        # The loop's stars, started L seconds early: at the end of this
        # clip each one is where the loop's first frame has it.
        stars = [(x, y, m, op, dur, delay - L) for x, y, m, op, dur, delay
                 in _looping_stars(_star_field(W, H, keep), float(offair_seconds))]
        # A keyframe as the fade-in ends: predicted from the dark fade
        # frames, the still sky kept faint ghosts of the letters until
        # the next keyframe.
        _encode(inputs, graph, out_path, L, fps,
                pipe_frames=_goodnight_frames(W, H, fps, L, stars), crf=21, timeout=timeout,
                key_frames="0,0.9")
    return out_path


# ---------------------------------------------------------------------
# Off-air
# ---------------------------------------------------------------------

def _looping_stars(stars, L: float):
    """The same twinkle, each star's period rounded so it repeats a whole
    number of times in the loop: no jump where the file starts again."""
    out = []
    for x, y, m, op, dur, delay in stars:
        out.append((x, y, m, op, L / max(1, round(L / dur)), delay))
    return out


def render_offair(ctx: Optional[ScreenContext], out_path: str, *, width: int = DESIGN_W,
                  height: int = DESIGN_H, fps: int = FPS,
                  duration: float = OFFAIR_SECONDS, timeout: float = 1800.0) -> str:
    """Off the air: the goodnight picture for as long as the channel is
    dark (2026-12-03: the moon screen preferred over the test card for
    the whole off-air stretch).
    Until then it was a test card. The same sky, moon, stars and text,
    without the fade in and out, so the loop never dims; the moon and the
    text each drift a few pixels in one slow circle per loop, so nothing
    stands still long enough to burn into a screen, and every motion ends
    where it began, so the loop has no seam."""
    ctx = ctx or ScreenContext()
    W, H = width - width % 2, height - height % 2
    s = W / DESIGN_W
    L = float(duration)
    with tempfile.TemporaryDirectory(prefix="krevon-screens-") as td:
        ground: List[Image.Image] = []
        sky, moon, (mx, my), top, keep = _goodnight_layers(ctx, W, H, with_vignette=False, ground=ground)
        paths = {}
        for k, im in (("sky", sky), ("moon", moon), ("ground", ground[0]), ("top", top),
                      ("vig", vignette((W, H)))):
            paths[k] = os.path.join(td, f"{k}.png")
            im.save(paths[k])
        inputs = [
            ["-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r={fps}:d={L:.3f}"],
            ["-i", paths["sky"]],
            ["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}", "-framerate", str(fps), "-i", "pipe:0"],
            ["-f", "lavfi", "-i", f"color=c=white:s={W}x{H}:r={fps}:d={L:.3f}"],
            ["-i", paths["moon"]],
            ["-i", paths["ground"]],
            ["-i", paths["top"]],
            ["-i", paths["vig"]],
        ]
        w = f"2*PI*t/{_f(L)}"
        moon_x = f"({_f(mx)}+{_f(28 * s)}*sin({w}))"
        moon_y = f"({_f(my)}-{_f(18 * s)}*(1-cos({w})))"
        text_x = f"({_f(12 * s)}*sin({w}))"
        text_y = f"({_f(8 * s)}*sin(2*{w}))"
        graph = ";".join([
            "[0:v]format=gbrp[b]",
            "[b][1:v]overlay=format=gbrp:eof_action=repeat[sky]",
            "[3:v]format=gbrap[w]",
            "[w][2:v]alphamerge[stars]",
            "[sky][stars]overlay=format=gbrp:shortest=1[s1]",
            f"[s1][4:v]overlay=x='{moon_x}':y='{moon_y}':format=gbrp:eof_action=repeat[s2]",
            "[s2][5:v]overlay=format=gbrp:eof_action=repeat[s3]",
            f"[s3][6:v]overlay=x='{text_x}':y='{text_y}':format=gbrp:eof_action=repeat[s4]",
            "[s4][7:v]overlay=format=gbrp:eof_action=repeat,"
            "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p[v]",
        ])
        stars = _looping_stars(_star_field(W, H, keep), L)
        # Slow, soft motion that is never seeked into: a long keyframe
        # interval and a gentler quality keep the three minutes small.
        _encode(inputs, graph, out_path, L, fps,
                pipe_frames=_goodnight_frames(W, H, fps, L, stars), crf=24,
                x264="aq-mode=3:keyint=600:min-keyint=60:psy-rd=0", timeout=timeout)
    return out_path


# ---------------------------------------------------------------------
# Stand-by (still)
# ---------------------------------------------------------------------

def render_standby(ctx: Optional[ScreenContext], out_path: str, *, width: int = DESIGN_W,
                   height: int = DESIGN_H) -> str:
    ctx = ctx or ScreenContext()
    W, H = width - width % 2, height - height % 2
    s = W / DESIGN_W
    img = Image.new("RGBA", (W, H), NAVY_ID + (255,))
    for dia, rgb, op, x, y in ((900 * s, (31, 95, 209), 0.55, -160 * s, -300 * s),
                               (800 * s, (109, 63, 214), 0.55, W - 560 * s, H - 440 * s)):
        o, pad = blurred_disc(dia, rgb, op, 110 * s, s)
        img.alpha_composite(o, (int(round(x - pad)), int(round(y - pad))))
    cx, cy = W / 2, 0.40 * H
    # The ring: a soft glow, a faint track and a brighter arc.
    R = 92 * s
    glow = Image.new("L", (W, H), 0)
    gd = ImageDraw.Draw(glow)
    gd.ellipse((cx - R, cy - R, cx + R, cy + R), outline=255, width=max(1, int(round(10 * s))))
    glow = glow.filter(ImageFilter.GaussianBlur(18 * s)).point(lambda v: int(v * 0.55))
    gl = Image.new("RGBA", (W, H), (79, 143, 240, 0))
    gl.putalpha(glow)
    img.alpha_composite(gl)
    ss = 4
    rm = Image.new("L", (int(2 * R + 8) * ss, int(2 * R + 8) * ss), 0)
    d = ImageDraw.Draw(rm)
    o = 4 * ss
    d.ellipse((o, o, o + 2 * R * ss, o + 2 * R * ss), outline=int(255 * 0.22),
              width=max(1, int(round(4 * s * ss))))
    d.arc((o, o, o + 2 * R * ss, o + 2 * R * ss), start=-90, end=40, fill=255,
          width=max(1, int(round(4 * s * ss))))
    rm = rm.resize((int(2 * R + 8), int(2 * R + 8)), Image.LANCZOS)
    arc = Image.new("RGBA", rm.size, (159, 202, 255, 0))
    arc.putalpha(rm)
    img.alpha_composite(arc, (int(round(cx - R - 4)), int(round(cy - R - 4))))
    # inner dot
    dot = rounded_mask((int(round(14 * s)) or 1, int(round(14 * s)) or 1), 7 * s)
    dl = Image.new("RGBA", dot.size, (159, 202, 255, 0))
    dl.putalpha(dot)
    img.alpha_composite(dl, (int(round(cx - dot.width / 2)), int(round(cy - dot.height / 2))))
    # text
    hf = font(72 * s, 650, 72)
    title = "Please stand by"
    tw = text_width(title, hf, -0.02 * 72 * s)
    ty = cy + R + 70 * s
    tm = text_mask((W, H), (W - tw) / 2, baseline_in_box(ty, 72 * 1.21 * s, 72 * s), title, hf, -0.02 * 72 * s)
    glow2 = tm.filter(ImageFilter.GaussianBlur(20 * s)).point(lambda v: int(v * 0.5))
    g2 = Image.new("RGBA", (W, H), (31, 95, 209, 0))
    g2.putalpha(glow2)
    img.alpha_composite(g2, (0, int(round(8 * s))))
    img.alpha_composite(with_alpha(solid((W, H), (255, 255, 255, 255)), tm))
    if not ctx.generic:
        sub = f"Tuning {ctx.channel_name}"
        sf, sub, spx = fit_font(sub, 30 * s, 500, W - 300 * s, 0.0, css_px=30)
        sw = text_width(sub, sf)
        draw_text(img, (W - sw) / 2, baseline_in_box(ty + 72 * 1.21 * s + 18 * s, 30 * 1.21 * s, spx),
                  sub, sf, LABEL + (255,))
    img.alpha_composite(vignette((W, H)))
    out = apply_grain(img.convert("RGB"), opacity=0.05)
    tmp = _tmp_name(out_path)
    if out_path.lower().endswith((".jpg", ".jpeg")):
        out.save(tmp, "JPEG", quality=90, optimize=True, progressive=True, subsampling=0)
    else:
        out.save(tmp, "PNG", optimize=True)
    os.replace(tmp, out_path)
    return out_path


# ---------------------------------------------------------------------
# Cache + entry points
# ---------------------------------------------------------------------

def _file_digest(path: Optional[str]) -> str:
    if not path or not os.path.isfile(path):
        return "-"
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def cache_key(kind: str, ctx: Optional[ScreenContext], width: int = DESIGN_W,
              height: int = DESIGN_H, fps: int = FPS, duration: Optional[float] = None) -> str:
    """Everything that changes the pixels. The return time and first
    show only count for Goodnight / Off-air, so a Station ID is not
    re-rendered when tonight's schedule changes."""
    c = ctx or ScreenContext()
    parts = [f"v{STYLE_VERSION}", kind, str(width), str(height), str(fps),
             f"{duration if duration is not None else _DEFAULT_DURATION.get(kind, 0):.2f}",
             c.channel_name]
    if kind in ("id",):
        parts += [str(c.channel_number), _file_digest(c.logo_path)]
    elif kind == "goodnight":
        # "joins": ends on the Off-air loop's first frame, no fade-out
        # (2026-12-04).
        parts += ["joins", _file_digest(c.logo_path), c.back_time, c.back_day, c.first_up]
        if c.daytime:   # only then, so every evening screen keeps its key
            parts.append("daytime")
    elif kind == "offair":
        # "moon": the goodnight picture, looped (2026-12-03); before, a
        # test card that showed only the return time.
        parts += ["moon", _file_digest(c.logo_path), c.back_time, c.back_day, c.first_up]
        if c.daytime:
            parts.append("daytime")
    raw = "␟".join(parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


_DEFAULT_DURATION = {"id": ID_SECONDS, "goodnight": GOODNIGHT_SECONDS,
                     "offair": OFFAIR_SECONDS, "standby": 0.0}

_RENDERERS = {
    "id": render_station_id,
    "goodnight": render_goodnight,
    "offair": render_offair,
}


def _tmp_name(out_path: str) -> str:
    d, b = os.path.split(out_path)
    root, ext = os.path.splitext(b)
    return os.path.join(d, f".{root}.tmp{ext}")


def key_path(out_path: str) -> str:
    """The content key sits beside the file as a dot file, which the
    runtime-asset listing never offers to the TVs."""
    d, b = os.path.split(out_path)
    return os.path.join(d, f".{b}.key")


def is_current(kind: str, ctx: Optional[ScreenContext], out_path: str, **kw) -> bool:
    if not os.path.isfile(out_path):
        return False
    try:
        with open(key_path(out_path), "r", encoding="utf-8") as f:
            return f.read().strip() == cache_key(kind, ctx, **kw)
    except OSError:
        return False


class FileInUse(Exception):
    """The new screen is drawn but the old file is open (Windows: Live TV
    playing it, a TV downloading it); it waits beside it as
    screens.pending_path(out) and goes in at the next pass."""


# The --job process's exit status for FileInUse (screens_agent.run_job).
EXIT_IN_USE = 3


def _pending_key(out_path: str) -> str:
    try:
        with open(key_path(_screens.pending_path(out_path)), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _take_pending(out_path: str, key: str) -> None:
    """Swap the waiting copy in, or raise FileInUse while the old is held."""
    pending = _screens.pending_path(out_path)
    try:
        os.replace(pending, out_path)
    except PermissionError:
        raise FileInUse(out_path) from None
    with open(key_path(out_path), "w", encoding="utf-8") as f:
        f.write(key)
    try:
        os.remove(key_path(pending))
    except OSError:
        pass


def render(kind: str, ctx: Optional[ScreenContext], out_path: str, *, width: int = DESIGN_W,
           height: int = DESIGN_H, fps: int = FPS, duration: Optional[float] = None,
           force: bool = False) -> bool:
    """Render ``kind`` to ``out_path`` unless the file there already
    shows exactly this content. Returns True when it rendered. Raises
    FileInUse when the old file could not be replaced (Windows): the new
    one waits beside it and the next call puts it in without drawing it
    again (release review 2026-12-04: a re-render failed with "Access is
    denied" and was not tried again for 6 hours)."""
    dur = duration if duration is not None else _DEFAULT_DURATION[kind]
    kw = dict(width=width, height=height, fps=fps, duration=dur)
    if not force and is_current(kind, ctx, out_path, **kw):
        return False
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    key = cache_key(kind, ctx, **kw)
    if (not force and os.path.isfile(_screens.pending_path(out_path))
            and _pending_key(out_path) == key):
        _take_pending(out_path, key)
        return True
    if kind == "standby":
        render_standby(ctx, out_path, width=width, height=height)
    else:
        tmp = _tmp_name(out_path)
        try:
            _RENDERERS[kind](ctx, tmp, width=width, height=height, fps=fps, duration=dur)
            try:
                os.replace(tmp, out_path)
            except PermissionError:
                if not os.path.exists(out_path):
                    raise
                pending = _screens.pending_path(out_path)
                os.replace(tmp, pending)
                with open(key_path(pending), "w", encoding="utf-8") as f:
                    f.write(key)
                raise FileInUse(out_path) from None
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    with open(key_path(out_path), "w", encoding="utf-8") as f:
        f.write(key)
    return True


def ctx_to_json(ctx: Optional[ScreenContext]) -> str:
    return json.dumps(dataclasses.asdict(ctx) if ctx else None)


def ctx_from_json(raw: str) -> Optional[ScreenContext]:
    d = json.loads(raw)
    return ScreenContext(**d) if d else None


def _main(argv: List[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m krevon.screens_render")
    ap.add_argument("--demo", metavar="OUTDIR")
    ap.add_argument("--job", metavar="JSON", help="render one screen (used by the agent)")
    ap.add_argument("--name", default="")
    ap.add_argument("--number", type=int)
    ap.add_argument("--logo")
    ap.add_argument("--back", default="")
    ap.add_argument("--day", default="")
    ap.add_argument("--first", default="")
    ap.add_argument("--kinds", default="id,goodnight,offair,standby")
    ap.add_argument("--size", default="1920x1080")
    ap.add_argument("--prefix", default="")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    if a.job:
        job = json.loads(a.job)
        ctx = ScreenContext(**job["ctx"]) if job.get("ctx") else None
        try:
            render(job["kind"], ctx, job["out"], force=bool(job.get("force")))
        except FileInUse:
            return EXIT_IN_USE
        return 0
    if not a.demo:
        ap.print_help()
        return 2
    w, h = (int(v) for v in a.size.split("x"))
    ctx = ScreenContext(a.name, a.number, a.logo, a.back, a.day, a.first) if a.name else None
    os.makedirs(a.demo, exist_ok=True)
    import time
    for kind in a.kinds.split(","):
        ext = ".jpg" if kind == "standby" and ctx else ".png" if kind == "standby" else ".mp4"
        out = os.path.join(a.demo, f"{a.prefix}{kind}{ext}")
        t0 = time.time()
        render(kind, ctx, out, width=w, height=h, force=True)
        print(f"{kind}: {time.time() - t0:.1f}s  {os.path.getsize(out) / 1e6:.2f} MB  {out}")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
