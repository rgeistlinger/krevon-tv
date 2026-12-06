"""Squeezed end credits on browser Live TV (station squeeze_credits,
2026-10-06). The TVs squeeze in their own players (mpv margins + a QML /
SwiftUI panel); a browser only gets the master's encoded stream, so the
master burns the same look in.

The Live TV broadcaster queues each plan entry as its own mpv loadfile.
An episode whose plan entry carries `credits_at` is queued as two items —
up to the credits, then the credits — and the credits item gets a
per-file video filter (`vf_for`) that scales the picture into the
credits box, pads it back to the full frame and lays this module's
promo image over it: the Coming Up Next panel on the left, the channel
logo under the box, a transparent hole where the box is. The frame size,
rate and colour parameters stay exactly the encoder's, so mpv's
encoder never sees a parameter change.

Same geometry and colours as the TVs (krevon/squeeze_info.py BOX).
"""
from __future__ import annotations

import datetime
import hashlib
import logging
import os
import urllib.request
from typing import Optional

from krevon import squeeze_info
from krevon.strftime_portable import strftime as _strftime

_log = logging.getLogger("Krevon.livetv_squeeze")

STYLE = 2                       # bump when the drawing changes
CACHE_DIR = os.path.join("runtime", "livetv_squeeze")
_STILL_DIR = os.path.join("runtime", "episode_stills")
_STILL_EXTS = (".jpg", ".jpeg", ".png")

_ACCENT = (62, 166, 255)        # #3ea6ff
_COLUMN = (8, 20, 40)           # #081428
_GRAD_TOP = (16, 35, 74)        # #10234a
_GRAD_BOTTOM = (6, 15, 31)      # #060f1f
_DIVIDER = (38, 64, 110)        # #26406e
_LABEL = (143, 166, 200)        # #8fa6c8
_EPISODE = (205, 216, 238)      # #cdd8ee
_STILL_BG = (22, 32, 58)        # #16203a
_WHITE = (255, 255, 255)


def box_px(w: int, h: int) -> tuple:
    """The credits box in pixels (x, y, width, height), even-sized."""
    left, right, top, bottom = squeeze_info.BOX
    bw = int(round(w * (1 - left - right))) // 2 * 2
    bh = int(round(h * (1 - top - bottom))) // 2 * 2
    bx = w - int(round(w * right)) - bw
    by = int(round(h * top))
    return bx, by, bw, bh


def vf_for(png_path: str, w: int, h: int, fps: int) -> str:
    """The credits item's mpv video filter: the broadcaster's normalising
    chain, with the picture fitted into the box and the promo on top."""
    bx, by, bw, bh = box_px(w, h)
    png = png_path.replace("\\", "/").replace(":", "\\:").replace(",", "\\,")
    return (
        "lavfi=["
        "scale=iw*sar:ih,"
        f"scale={bw}:{bh}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={bw}:{bh}:(ow-iw)/2:(oh-ih)/2:black,"
        "setsar=1,"
        f"pad={w}:{h}:{bx}:{by}:black[sq_v];"
        f"movie={png},format=rgba[sq_p];"
        "[sq_v][sq_p]overlay=0:0:eof_action=repeat:format=auto,"
        f"fps={fps},"
        "format=yuv420p,"
        "setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709"
        "]"
    )


# ---------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------

def promo_data(station: dict, boundary: datetime.datetime,
               next_path: Optional[str] = None) -> dict:
    """What the promo says, for credits that end at `boundary` (the
    block's end) — or announce `next_path`, the next show in the same
    block."""
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    net = station.get("network_name") or ""
    after = boundary - datetime.timedelta(seconds=1)
    conn = connect_db(LibraryIO().db_path)
    try:
        info = squeeze_info.next_info(conn, net, next_path, after)
        later = squeeze_info.lineup(conn, net, after,
                                    skip_first=not next_path)
    finally:
        conn.close()
    st = info.get("starts_at")
    return {
        "channel_number": int(station.get("channel_number") or 0),
        "network_name": net,
        "logo": station.get("channel_logo") or "",
        "show_title": info.get("show_title") or "",
        "episode_line": squeeze_info.episode_line(info),
        "starts_at": _strftime(st, "%-I:%M %p") if st else "",
        "still_path": info.get("still_path") or "",
        "realpath": info.get("realpath") or "",
        "later": later,
    }


def _still_file(still_path: str, realpath: str) -> Optional[str]:
    """A local image file for the episode still: the master's own
    still cache, else a TMDB image fetched once into CACHE_DIR."""
    p = (still_path or "").strip()
    if realpath:
        digest = hashlib.sha1(realpath.encode("utf-8")).hexdigest()[:16]
        for ext in _STILL_EXTS:
            f = os.path.join(_STILL_DIR, digest + ext)
            if os.path.isfile(f):
                return f
    if not p or p.startswith(("/library/", "/static/", "/media/")):
        return None
    url = p if p.startswith(("http://", "https://")) else \
        "https://image.tmdb.org/t/p/w780" + (p if p.startswith("/") else "/" + p)
    dest = os.path.join(CACHE_DIR, "still_"
                        + hashlib.sha1(url.encode("utf-8")).hexdigest()[:16])
    if os.path.isfile(dest):
        return dest
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with urllib.request.urlopen(url, timeout=4) as r:
            data = r.read(8_000_000)
        tmp = dest + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        return dest
    except Exception as e:  # noqa: BLE001
        _log.info("squeeze promo: still %s unavailable: %s", url, e)
        return None


# ---------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------

def _wrap(draw, text: str, font, width: int, lines: int) -> list:
    """Greedy word wrap into at most `lines` lines; the last is
    ellipsised if the text doesn't fit."""
    words = (text or "").split()
    out: list = []
    cur = ""
    for i, wd in enumerate(words):
        cand = (cur + " " + wd).strip()
        if draw.textlength(cand, font=font) <= width or not cur:
            cur = cand
            continue
        out.append(cur)
        cur = wd
        if len(out) == lines - 1:
            cur = " ".join([cur] + words[i + 1:])
            break
    if cur:
        out.append(cur)
    out = out[:lines]
    if out and draw.textlength(out[-1], font=font) > width:
        last = out[-1]
        while last and draw.textlength(last + "…", font=font) > width:
            last = last[:-1]
        out[-1] = last.rstrip() + "…"
    return out


def render_panel(data: dict, w: int, h: int, out_path: str) -> str:
    """Draw the promo frame (RGBA, transparent where the box is)."""
    from PIL import Image, ImageDraw
    from krevon.coming_up_bumper import _load_font, _paste_logo_contain

    k = h / 1080.0
    split = int(round(w * squeeze_info.SPLIT))
    bx, by, bw, bh = box_px(w, h)
    img = Image.new("RGBA", (w, h), _COLUMN + (255,))
    # the promo's gradient, left of the divider
    grad = Image.new("RGBA", (1, h))
    for y in range(h):
        t = y / max(1, h - 1)
        grad.putpixel((0, y), tuple(
            int(a + (b - a) * t) for a, b in zip(_GRAD_TOP, _GRAD_BOTTOM))
            + (255,))
    img.paste(grad.resize((split, h)), (0, 0))
    d = ImageDraw.Draw(img)

    x0 = int(w * 0.05)
    col_w = int(w * (squeeze_info.SPLIT - 0.09))
    y = int(h * 0.08)
    gap = int(h * 0.022)

    # header: channel badge + COMING UP NEXT
    badge = int(h * 0.07)
    hx = x0
    if data.get("channel_number"):
        d.rounded_rectangle([x0, y, x0 + badge, y + badge],
                            radius=max(2, int(8 * k)), outline=_ACCENT,
                            width=max(2, int(3 * k)))
        f = _load_font(int(h * 0.040), bold=True)
        d.text((x0 + badge / 2, y + badge / 2), str(data["channel_number"]),
               font=f, fill=_WHITE, anchor="mm")
        hx = x0 + badge + int(w * 0.012)
    f = _load_font(int(h * 0.045), bold=True)
    d.text((hx, y + badge / 2), "COMING UP NEXT", font=f, fill=_ACCENT,
           anchor="lm")
    y += badge + gap

    # the next show: still + title / episode / time
    sw = int(w * 0.19)
    sh = sw * 9 // 16
    tx = x0
    still = _still_file(data.get("still_path"), data.get("realpath"))
    if still:
        try:
            im = Image.open(still).convert("RGB")
            iw, ih = im.size
            scale = max(sw / iw, sh / ih)
            im = im.resize((max(1, int(iw * scale)), max(1, int(ih * scale))),
                           Image.LANCZOS)
            left, top = (im.width - sw) // 2, (im.height - sh) // 2
            im = im.crop((left, top, left + sw, top + sh)).convert("RGBA")
            mask = Image.new("L", (sw, sh), 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                [0, 0, sw - 1, sh - 1], radius=max(2, int(8 * k)), fill=255)
            img.paste(im, (x0, y), mask)
            tx = x0 + sw + int(w * 0.02)
        except Exception as e:  # noqa: BLE001
            _log.info("squeeze promo: still %s: %s", still, e)
    tw = x0 + col_w - tx
    f_title = _load_font(int(h * 0.058), bold=True)
    f_ep = _load_font(int(h * 0.032), bold=False)
    f_time = _load_font(int(h * 0.034), bold=True)
    title_lines = _wrap(d, data.get("show_title") or "", f_title, tw, 2)
    ep_lines = _wrap(d, data.get("episode_line") or "", f_ep, tw, 2)
    lh_t, lh_e, lh_s = int(h * 0.058 * 1.2), int(h * 0.032 * 1.25), \
        int(h * 0.034 * 1.25)
    inner = int(h * 0.012)
    text_h = len(title_lines) * lh_t + (inner + len(ep_lines) * lh_e
                                        if ep_lines else 0) + inner + lh_s
    row_h = max(sh if tx != x0 else 0, text_h)
    ty = y + (row_h - text_h) // 2
    for ln in title_lines:
        d.text((tx, ty), ln, font=f_title, fill=_WHITE)
        ty += lh_t
    if ep_lines:
        ty += inner
        for ln in ep_lines:
            d.text((tx, ty), ln, font=f_ep, fill=_EPISODE)
            ty += lh_e
    ty += inner
    d.text((tx, ty), data.get("starts_at") or "Right after this",
           font=f_time, fill=_ACCENT)
    y += row_h + gap

    # LATER: the next two, time over show over episode (2026-10-06:
    # fewer, still filling the space)
    later = (data.get("later") or [])[:2]
    if later:
        y += int(h * 0.05)
        d.rectangle([x0, y, x0 + col_w, y + max(1, int(2 * k)) - 1],
                    fill=_DIVIDER)
        y += max(1, int(2 * k)) + int(h * 0.04)
        f = _load_font(int(h * 0.026), bold=True)
        d.text((x0, y), "L A T E R", font=f, fill=_LABEL)
        y += int(h * 0.06)
        f_time = _load_font(int(h * 0.034), bold=True)
        f_show = _load_font(int(h * 0.054), bold=True)
        f_ep = _load_font(int(h * 0.030), bold=False)
        for item in later:
            d.text((x0, y), item.get("time") or "", font=f_time, fill=_ACCENT)
            y += int(h * 0.034 * 1.35)
            name = _wrap(d, item.get("title") or "", f_show, col_w, 1)
            if name:
                d.text((x0, y), name[0], font=f_show, fill=_WHITE)
            y += int(h * 0.054 * 1.25)
            ep = _wrap(d, item.get("ep") or "", f_ep, col_w, 1)
            if ep:
                d.text((x0, y), ep[0], font=f_ep, fill=_EPISODE)
                y += int(h * 0.030 * 1.3)
            y += int(h * 0.045)

    # under the box: the channel
    area_y = by + bh
    area_h = h - area_y
    logo = (data.get("logo") or "").strip()
    logo_file = os.path.abspath(logo.lstrip("/")) if logo and not \
        logo.startswith(("http://", "https://")) else None
    drawn = False
    if logo_file and os.path.isfile(logo_file):
        lw, lh = int(bw * 0.80), int(area_h * 0.60)
        try:
            from PIL import Image as _I
            with _I.open(logo_file) as li:
                iw, ih = li.size
            sc = min(lw / iw, lh / ih)
            nw = int(iw * sc)
            _paste_logo_contain(img, logo_file, bx + (bw - nw) // 2,
                                area_y + (area_h - lh) // 2, lw, lh)
            drawn = True
        except Exception as e:  # noqa: BLE001
            _log.info("squeeze promo: logo %s: %s", logo_file, e)
    if not drawn and data.get("network_name"):
        f = _load_font(int(h * 0.055), bold=True)
        d.text((bx + bw / 2, area_y + area_h / 2), data["network_name"],
               font=f, fill=_WHITE, anchor="mm")

    # the hole the credits show through
    hole = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    img.paste(hole, (bx, by))

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp = out_path + ".tmp.png"
    img.save(tmp, "PNG")
    os.replace(tmp, out_path)
    return out_path


def panel_for(station: dict, boundary: datetime.datetime,
              next_path: Optional[str], w: int, h: int) -> Optional[str]:
    """The promo image for credits ending at `boundary`, rendered once
    per (station, boundary, next show, size, style) and reused. None on
    any failure — the credits then play full-frame as before."""
    try:
        data = promo_data(station, boundary, next_path)
        key = hashlib.sha1(repr((STYLE, w, h, sorted(
            (k, str(v)) for k, v in data.items()))).encode()).hexdigest()[:20]
        out = os.path.abspath(os.path.join(CACHE_DIR, f"panel_{key}.png"))
        if not os.path.isfile(out):
            render_panel(data, w, h, out)
        _prune()
        return out
    except Exception as e:  # noqa: BLE001
        _log.info("squeeze promo for %s failed: %s",
                  station.get("network_name"), e)
        return None


def _prune(keep_hours: float = 12.0) -> None:
    """Promo images older than half a day are gone (the boundary they
    announced has passed)."""
    try:
        cutoff = datetime.datetime.now().timestamp() - keep_hours * 3600
        for name in os.listdir(CACHE_DIR):
            p = os.path.join(CACHE_DIR, name)
            if name.startswith(("panel_", "still_")) and \
                    os.path.getmtime(p) < cutoff:
                os.remove(p)
    except OSError:
        pass
