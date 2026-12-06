"""Does a video's content actually reach its recorded end?

A file can carry a correct-looking header and still stop early: an
interrupted copy (Lost Girl S1E12 died at 29 of 44 min), a broken rip
(Good Eats S4E05's audio ended at 1:48), or a header that claims too
much (Young Sheldon S5E03 said 60 min for a 20-min episode). Used by
tools/decode_check.py over the whole library and by the incoming queue
on every upload before it can be filed.
"""
from __future__ import annotations

import re
import subprocess
import time

_STOP_WORDS = ("invalid data", "truncat", "error while decoding",
               "end of file", "partial file", "prematurely")


def _decode(path: str, ss: float, secs: float, stream: str):
    """(frames, media seconds decoded, stderr lines) for a short window."""
    from krevon.low_priority import nice_prefix, popen_priority
    p = subprocess.run(
        nice_prefix(15) + ["ffmpeg", "-v", "error", "-ss", str(max(0, ss)),
         "-i", path, "-t", str(secs), "-map", stream, "-stats", "-f", "null",
         "-"], capture_output=True, timeout=120, **popen_priority(15))
    raw = p.stderr.decode(errors="ignore")
    frames = [int(x) for x in re.findall(r"frame=\s*(\d+)", raw)]
    times = re.findall(r"time=(\d+):(\d+):([\d.]+)", raw)
    t = (int(times[-1][0]) * 3600 + int(times[-1][1]) * 60
         + float(times[-1][2])) if times else 0.0
    lines = [ln for ln in raw.replace("\r", "\n").splitlines()
             if ln.strip() and not ln.lstrip().startswith(("frame=", "size="))]
    return (max(frames) if frames else 0), t, lines, p.returncode


def tail_ok(path: str, duration: float) -> dict:
    t0 = time.time()
    try:
        frames, _, err, rc = _decode(path, duration - 25, 4, "0:v:0?")
    except subprocess.TimeoutExpired:
        return {"path": path, "ok": False, "rc": "timeout", "frames": 0,
                "err": [], "s": 120.0}
    bad = rc != 0 or frames == 0 or any(
        k in e.lower() for e in err for k in _STOP_WORDS)
    return {"path": path, "ok": not bad, "rc": rc, "frames": frames,
            "err": err[-3:], "s": round(time.time() - t0, 1)}


def content_end(path: str, duration: float, stream: str) -> float:
    """Last second (to ~0.2 s) at which `stream` still decodes."""
    lo, hi = 0.0, float(duration)
    for _ in range(14):
        mid = (lo + hi) / 2
        _, t, _, _ = _decode(path, mid, 2, stream)
        if t > 0.5:
            lo = mid
        else:
            hi = mid
    return lo


def classify(path: str, duration: float) -> dict:
    """Where video and audio really end, and what that means.
    verdict: fine | BROKEN | black-end | length."""
    du = float(duration)
    v = content_end(path, du, "0:v:0?")
    au = content_end(path, du, "0:a:0?")
    end = max(v, au)
    has_audio = au > 0
    if end / du < 0.9 and (not has_audio or au < du - 60):
        out = "BROKEN"          # content stops well short: replace
    elif du - v >= 5 and has_audio and au >= du - 5:
        out = "black-end"       # picture stops, sound runs on
    elif du - end >= 5:
        out = "length"          # content fine; recorded length too long
    else:
        out = "fine"
    return {"verdict": out, "video_end": round(v, 1),
            "audio_end": round(au, 1)}


def verdict(path: str, duration: float) -> dict:
    """Tail check (~0.2 s), measuring the real ends only on failure."""
    t = tail_ok(path, duration)
    if t["ok"]:
        return {"verdict": "fine", "tail": t}
    return dict(classify(path, duration), tail=t)


# Audio the players' FFmpeg can't decode (2026-10-02: Netflix's
# xHE-AAC on the Goosebumps two-parters — "Not yet implemented in
# FFmpeg"; the TVs would have played them silent and Whisper failed on
# every one). Caught at the incoming door, not after filing.
_UNSUPPORTED_AUDIO_PROFILES = ("xhe-aac", "usac")
# Decoder failures only — "unsupported codec" lines also appear for
# harmless data/subtitle streams and would hold good files.
_UNSUPPORTED_MARKERS = ("not yet implemented",)
# A decoder that can't handle the codec fails EVERY packet (~1,400 in
# 30 s of AAC); one corrupt packet in an otherwise good file fails one
# or two and plays fine — it used to hold the file (review 2026-10-03 L8).
_PACKET_ERROR = "error submitting packet to decoder"
_PACKET_ERRORS_MIN = 10


def has_audio(path: str) -> bool:
    """The file has an audio track. True when ffprobe can't tell (a
    probe failure is not proof of silence)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return True
    if out.returncode != 0:
        return True
    return bool(out.stdout.strip())


def has_video(path: str) -> bool:
    """The file has a picture: a video track that isn't just cover art.
    True when ffprobe can't tell (a probe failure is not proof)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v",
             "-show_entries", "stream=index:stream_disposition=attached_pic",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return True
    if out.returncode != 0:
        return True
    # one line per stream: "<index>,<attached_pic>"
    return any(line.split(",")[-1].strip() != "1"
               for line in out.stdout.splitlines() if line.strip())


def audio_problem(path: str, secs: float = 30.0) -> "str | None":
    """Why the first audio track can't be played, or None when it can
    (or the file has no audio — not this check's business)."""
    try:
        prof = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name,profile", "-of",
             "csv=p=0", path],
            capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not prof:
        return None
    if any(p in prof.lower() for p in _UNSUPPORTED_AUDIO_PROFILES):
        codec = prof.split(",")[-1] or prof
        return (f"its audio is {codec}, which the TVs can't decode — it "
                "needs its audio converted before it can be filed")
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-t", str(secs), "-i", path,
             "-map", "0:a:0", "-f", "null", "-"],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    err = (r.stderr or "").lower()
    if any(m in err for m in _UNSUPPORTED_MARKERS) \
            or err.count(_PACKET_ERROR) >= _PACKET_ERRORS_MIN:
        return (f"its audio ({prof}) doesn't decode here — it needs its "
                "audio converted before it can be filed")
    return None
