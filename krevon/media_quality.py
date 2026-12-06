"""Which of two copies of an episode is better?

2026-09-30 showed the answer isn't "the newer one": a fresh Zelda
set was 640x480 against the library's 720x576 PAL, the Salute Your
Shorts "all" folder was VHS where the library had DVD, and the
Highlander re-pull really was better (1080p over 720p). This module
measures what decided those by hand:

  * pixels    — stored picture samples (720x576 beats 640x480);
  * sharpness — edge energy with every frame scaled to the same 640x480
                and deinterlaced, so an upscale doesn't pass for HD and
                VHS blur shows against DVD at the same resolution;
  * bits      — codec-weighted bits per pixel per frame (tie-breaker);
  * length    — a copy >5% shorter is cut or truncated.

compare() returns better / worse / tie for the NEW copy, with reasons.
A tie is for the operator: two watchable copies aren't worth guessing.
"""
from __future__ import annotations

import json
import subprocess
from typing import Any, Dict, List, Optional

_CODEC_EFF = {"hevc": 1.5, "h265": 1.5, "av1": 1.7, "vp9": 1.4,
              "h264": 1.0, "mpeg4": 0.7, "msmpeg4v3": 0.6, "mpeg2video": 0.6,
              "mpeg1video": 0.5, "wmv3": 0.7, "vc1": 0.9}
LEAD = 1.15
SAMPLES = (0.12, 0.23, 0.34, 0.45, 0.56, 0.67, 0.78, 0.89)
_W, _H = 640, 480


def probe(path: str) -> Dict[str, Any]:
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
         "-show_streams", path], capture_output=True, text=True, timeout=60)
    d = json.loads(p.stdout or "{}")
    fmt = d.get("format") or {}
    v = next((s for s in d.get("streams") or []
              if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), {})
    a = next((s for s in d.get("streams") or []
              if s.get("codec_type") == "audio"), {})

    def _f(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    num, _, den = (v.get("avg_frame_rate") or "0/1").partition("/")
    fps = (_f(num) or 0) / (_f(den) or 1) if _f(den) else 0.0
    duration = _f(fmt.get("duration")) or _f(v.get("duration")) or 0.0
    vbit = _f(v.get("bit_rate"))
    abit = _f(a.get("bit_rate"))
    if not vbit and _f(fmt.get("bit_rate")):
        vbit = _f(fmt.get("bit_rate")) - (abit or 0)
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    return {"width": w, "height": h, "pixels": w * h,
            "sar": v.get("sample_aspect_ratio"),
            "codec": v.get("codec_name"), "fps": round(fps, 3),
            "interlaced": (v.get("field_order") or "progressive")
            not in ("progressive", "unknown"),
            "video_kbps": round(vbit / 1000) if vbit else None,
            "audio_channels": a.get("channels"),
            "audio_kbps": round(abit / 1000) if abit else None,
            "duration": round(duration, 1),
            "size": int(fmt.get("size") or 0)}


def _frame(path: str, at: float):
    import numpy as np
    from krevon.low_priority import nice_prefix, popen_priority
    p = subprocess.run(
        nice_prefix(15) + ["ffmpeg", "-v", "error", "-ss", f"{at:.2f}",
         "-i", path, "-frames:v", "1", "-vf",
         f"yadif=0:-1:1,scale={_W}:{_H}:flags=area,format=gray",
         "-f", "rawvideo", "-"], capture_output=True, timeout=60,
        **popen_priority(15))
    buf = p.stdout
    if len(buf) < _W * _H:
        return None
    return np.frombuffer(buf[:_W * _H], dtype=np.uint8).reshape(
        _H, _W).astype(np.float32)


def sharpness(path: str, duration: float) -> Optional[float]:
    """Median mean-|Laplacian| over sampled frames, black bars and
    near-flat frames (fades, title cards) left out."""
    import numpy as np
    vals: List[float] = []
    for f in SAMPLES:
        img = _frame(path, duration * f)
        if img is None:
            continue
        rows = img.mean(axis=1) > 20
        cols = img.mean(axis=0) > 20
        img = img[rows][:, cols]
        if img.shape[0] < 50 or img.shape[1] < 50:
            continue
        lap = (4 * img[1:-1, 1:-1] - img[:-2, 1:-1] - img[2:, 1:-1]
               - img[1:-1, :-2] - img[1:-1, 2:])
        v = float(np.abs(lap).mean())
        if v > 0.5:
            vals.append(v)
    if not vals:
        return None
    return round(float(np.median(vals)), 3)


def measure(path: str) -> Dict[str, Any]:
    q = probe(path)
    q["sharpness"] = sharpness(path, q["duration"]) if q["duration"] else None
    eff = _CODEC_EFF.get((q.get("codec") or "").lower(), 1.0)
    if q["video_kbps"] and q["pixels"] and q["fps"]:
        q["bits_per_px"] = round(q["video_kbps"] * 1000 * eff
                                 / (q["pixels"] * q["fps"]), 4)
    else:
        q["bits_per_px"] = None
    return q


def compare(new: Dict[str, Any], old: Dict[str, Any]) -> Dict[str, Any]:
    """verdict for NEW vs OLD: better | worse | tie, with reasons."""
    reasons: List[str] = []

    def ratio(k):
        a, b = new.get(k), old.get(k)
        return (a / b) if a and b else None

    dur = ratio("duration")
    if dur is not None and (dur < 0.95 or dur > 1 / 0.95):
        shorter = "new" if dur < 1 else "existing"
        mins = abs(new["duration"] - old["duration"]) / 60
        reasons.append(f"{shorter} copy is {mins:.0f} min shorter")
        return {"verdict": "worse" if shorter == "new" else "better",
                "reasons": reasons}
    px, sh, bits = ratio("pixels"), ratio("sharpness"), ratio("bits_per_px")
    reasons.append(f"{new.get('width')}x{new.get('height')} vs "
                   f"{old.get('width')}x{old.get('height')}")
    if sh is not None:
        reasons.append(f"sharpness {new['sharpness']:.1f} vs "
                       f"{old['sharpness']:.1f}")
    if bits is not None:
        reasons.append(f"bits/px {new['bits_per_px']:.3f} vs "
                       f"{old['bits_per_px']:.3f}")

    def wins(px_r, sh_r):
        if px_r is None:
            return False
        if sh_r is None:
            return px_r >= LEAD
        return (px_r >= LEAD and sh_r >= 0.9) or \
            (sh_r >= LEAD and px_r >= 1 / LEAD)

    inv = (lambda r: 1 / r if r else None)
    new_wins = wins(px, sh)
    old_wins = wins(inv(px), inv(sh))
    if new_wins and not old_wins:
        return {"verdict": "better", "reasons": reasons}
    if old_wins and not new_wins:
        return {"verdict": "worse", "reasons": reasons}
    if not new_wins and not old_wins and bits is not None and \
            (px is None or abs(px - 1) < 0.05) and \
            (sh is None or abs(sh - 1) < 0.08):
        if bits >= 1.5:
            reasons.append("same picture, new has far more bitrate")
            return {"verdict": "better", "reasons": reasons}
        if bits <= 1 / 1.5:
            reasons.append("same picture, existing has far more bitrate")
            return {"verdict": "worse", "reasons": reasons}
    return {"verdict": "tie", "reasons": reasons}
