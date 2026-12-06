"""Derive commercial break points from video signal analysis.

Algorithm inspired by Shane Mason's chapter-marker-thingy
(https://github.com/shane-mason/chapter-marker-thingy) — the
black-frame + silence + scene-change scoring approach is his idea.
Implementation here is independent (clean-room from the README, no
code from the upstream repo was read while writing this module).

What this module does
---------------------
Given a video file with no embedded chapter markers, find good
candidate timestamps to insert commercial breaks. Three signals are
combined in a single ffmpeg pass:

  1. Black frames (fade-to-black is the natural commercial-break cue)
  2. Audio silence drops (confirm a break boundary)
  3. Scene changes (cut detection, used to fill long gaps when no
     black frames exist — only counted when silence is nearby)

A scoring pass picks the best candidates, biased toward roughly
8-minute spacing. The output matches the shape consumed by
``liquid_blocks.make_plan`` — a list of segments
``{chapter_start, chapter_end, segment_duration}`` covering [0, duration].

The implementation runs ffmpeg ONCE per file with combined video +
audio filters, instead of the three-invocation approach in the
upstream tool. ~3x throughput on big batches.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from typing import Dict, List, Optional, Tuple

# Tunable thresholds. Locked to upstream tool defaults per design
# decision 2026-05-05 — easy to revisit if a deploy needs different
# numbers, but no per-file overrides yet.
DEFAULTS = {
    "black_min_duration": 0.1,        # seconds; ffmpeg blackdetect 'd' param
    "black_pixel_threshold": 0.10,    # ffmpeg blackdetect 'pix_th' param
    "black_picture_threshold": 0.95,  # ffmpeg blackdetect 'pic_th' param
    "silence_noise_db": -30,          # ffmpeg silencedetect 'noise' (dB)
    "silence_min_duration": 0.3,      # ffmpeg silencedetect 'd' param
    "scene_threshold": 0.4,           # ffmpeg select expression scene>X
    "ideal_break_spacing_s": 8 * 60,  # target ~8 min between breaks
    "min_segment_s": 60,              # drop segments shorter than 1 min
    "edge_skip_s": 60,                # ignore breaks within 1 min of file ends
    "max_gap_s": 12 * 60,             # if no black for >12min, look for scene
    "max_breaks_per_hour": None,      # None = no cap
    "min_break_spacing_s": 120,       # don't cluster: 2 min min between picks
    # No-black gap fill (2026-06-29): when a span has no fade-to-black, derive
    # candidates from scene cuts + silences instead of returning nothing.
    "fill_min_border_s": 25,          # a fill scene needs this much clear space on its wider side
    "fill_border_cap_s": 150,         # isolation score saturates here
    "fill_min_silence_s": 0.6,        # min silence length to seed a break in a no-black gap
    # Decoder thread cap (2026-06-29). None = ffmpeg auto (~nproc) — correct
    # for the live single-file paths. Bulk re-derive passes set a small value
    # so N concurrent detections don't each spawn ~nproc decode threads and
    # thrash the scheduler (55 threads x 4 procs = 200+ runnable threads,
    # 230k ctx-switches/s, throughput collapse). Capping to a few threads per
    # ffmpeg lets the batch run many files in parallel without oversubscribing.
    "ffmpeg_threads": None,
}

_log = logging.getLogger("CHAPTER_DETECTOR")

# Parser regexes for the three filter outputs ffmpeg writes to stderr.
# blackdetect line:
#   [blackdetect @ ...] black_start:12.34 black_end:14.56 black_duration:2.22
# silencedetect lines:
#   [silencedetect @ ...] silence_start: 12.345
#   [silencedetect @ ...] silence_end: 15.678 | silence_duration: 3.333
# showinfo (after select scene>X) lines:
#   [Parsed_showinfo_... @ ...] n: 42 pts:... pts_time:123.456 ...
_RE_BLACK = re.compile(
    r"black_start:(?P<start>[-\d.]+)\s+black_end:(?P<end>[-\d.]+)\s+"
    r"black_duration:(?P<dur>[-\d.]+)"
)
_RE_SIL_START = re.compile(r"silence_start:\s*(?P<start>[-\d.]+)")
_RE_SIL_END = re.compile(
    r"silence_end:\s*(?P<end>[-\d.]+)(?:\s*\|\s*silence_duration:\s*(?P<dur>[-\d.]+))?"
)
_RE_SCENE = re.compile(r"showinfo.*pts_time:(?P<t>[-\d.]+)")


def detect_chapters(
    video_path: str,
    duration_s: float,
    opts: Optional[Dict] = None,
    ffmpeg_bin: str = "ffmpeg",
) -> Optional[List[Dict]]:
    """Run signal analysis on ``video_path`` and return derived chapter segments.

    Returns a list of ``{chapter_start, chapter_end, segment_duration}``
    matching the shape ``liquid_blocks.make_plan`` expects, or ``None``
    if the file is too short or detection failed. An empty list means
    "we tried, no usable break points were found" (caller should still
    persist that fact so we don't keep re-scanning).
    """
    cfg = dict(DEFAULTS)
    if opts:
        cfg.update(opts)

    if duration_s is None or duration_s <= 0:
        return None
    # Sub-5-minute files don't need internal breaks — match the
    # behavior of MediaProcessor.chapter_detect (the intrinsic path).
    if duration_s < 5 * 60:
        _log.info("Skipping derivation for sub-5min file: %s", video_path)
        return []

    blacks, silences, scenes = _run_ffmpeg_pass(video_path, cfg, ffmpeg_bin)
    if blacks is None:
        return None

    candidates = _build_candidates(blacks, silences, scenes, duration_s, cfg)
    picked = _select_breaks(candidates, duration_s, cfg)
    segments = _to_segments(picked, duration_s, cfg)
    if not segments:
        # Absolute floor: a file with NO usable signal at all — no black, no
        # isolated scene cut, no silence (vanishingly rare for real TV) — still
        # gets evenly-spaced break points so the scheduler never falls back to a
        # blind split on "nothing detected". Marked low-confidence so anything
        # real downstream is preferred.
        segments = _even_floor_segments(duration_s, cfg)
    return segments


def _even_floor_segments(duration_s: float, cfg: Dict) -> List[Dict]:
    """Last-resort evenly-spaced break points when no signal at all was usable.
    Returns [] only for files too short to need an internal break."""
    ideal = cfg.get("ideal_break_spacing_s", 8 * 60)
    edge = cfg["edge_skip_s"]
    if duration_s - 2 * edge <= ideal:
        return []
    nbreaks = max(1, int(round(duration_s / ideal)) - 1)
    breaks = [duration_s * (k + 1) / (nbreaks + 1) for k in range(nbreaks)]
    segments: List[Dict] = []
    prev = 0.0
    # Same chapter_start-aligned confidence contract as _to_segments:
    # seg[0] opens at the file start (None); every later segment + the
    # final one opens at a floor break, scored a uniform low 0.1.
    prev_conf = None
    for b in breaks:
        segments.append({
            "chapter_start": prev, "chapter_end": b, "boundary_confidence": prev_conf,
        })
        prev = b
        prev_conf = 0.1
    segments.append({
        "chapter_start": prev, "chapter_end": duration_s, "boundary_confidence": prev_conf,
    })
    return segments


# ---------------------------------------------------------------------------
# ffmpeg one-pass invocation
# ---------------------------------------------------------------------------


def _run_ffmpeg_pass(
    video_path: str, cfg: Dict, ffmpeg_bin: str
) -> Tuple[Optional[List[Dict]], List[Dict], List[Dict]]:
    """Single ffmpeg invocation with combined video + audio filters.

    Returns (blacks, silences, scenes) where each is a list of dicts.
    The video filter chain is ``blackdetect,select(scene),showinfo``:
    blackdetect inspects every frame and emits log lines, then
    select drops everything but scene-change frames, then showinfo
    logs the surviving timestamps. silencedetect runs on the audio.
    Output is muxed to /dev/null (``-f null -``) — we only care about
    the stderr log.

    Returns ``(None, [], [])`` for a missing file so the caller treats it as a
    hard skip (not "ran cleanly, no breaks"). Without this, ffmpeg "succeeds"
    with empty output on a removed file and we'd synthesize a bogus floor +
    error-spam the log for stale rows whose media was deleted.
    """
    if not os.path.exists(video_path):
        _log.info("Chapter detection skipped — file not found: %s", video_path)
        return None, [], []

    vf = (
        "blackdetect=d={d}:pix_th={pix}:pic_th={pic},"
        "select='gt(scene\\,{scene})',"
        "showinfo"
    ).format(
        d=cfg["black_min_duration"],
        pix=cfg["black_pixel_threshold"],
        pic=cfg["black_picture_threshold"],
        scene=cfg["scene_threshold"],
    )
    af = "silencedetect=noise={n}dB:d={d}".format(
        n=cfg["silence_noise_db"], d=cfg["silence_min_duration"]
    )

    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
    ]
    # Cap threads when asked (bulk pass). `-threads` before -i bounds the
    # input DECODER; `-filter_threads` after -i bounds the simple -vf graph
    # (blackdetect/select/showinfo). Without BOTH, N concurrent detections
    # each still spawn ~nproc filter threads and thrash the scheduler.
    # Omitted entirely when None → ffmpeg auto (live single-file paths).
    _threads = cfg.get("ffmpeg_threads")
    if _threads:
        cmd += ["-threads", str(int(_threads))]
    cmd += ["-i", video_path]
    if _threads:
        cmd += ["-filter_threads", str(int(_threads))]
    cmd += [
        "-vf", vf,
        "-af", af,
        "-fps_mode", "vfr",   # -vsync is gone from ffmpeg 8+ (the apps carry 9.1)
        "-f", "null",
        "-",
    ]

    # Duration-proportional timeout. This is a FULL-DECODE pass with no
    # bound — a stale NFS handle or wedged file hung the chapter worker
    # thread forever (progress stuck 'running' until container restart).
    # 3x realtime with a 15-minute floor is generous on any host; a pass
    # exceeding it is wedged, not slow. Unknown duration → 1h cap.
    timeout_s = 3600.0
    try:
        probe = subprocess.run(
            [ffmpeg_bin.replace("ffmpeg", "ffprobe"), "-v", "error",
             "-show_entries", "format=duration", "-of",
             "default=nw=1:nk=1", video_path],
            capture_output=True, text=True, timeout=30,
        )
        dur = float((probe.stdout or "").strip())
        if dur > 0:
            timeout_s = max(900.0, dur * 3.0)
    except Exception:
        pass

    _log.info("Running one-pass detection: %s", video_path)
    try:
        # errors="replace": some files carry container metadata (e.g. a long
        # episode DESCRIPTION) that's truncated mid-UTF-8-character by the
        # muxer. ffmpeg echoes those bytes to stderr verbatim, so a strict
        # decode (text=True default) raises UnicodeDecodeError — which made
        # detection crash, store NO marker, and re-fail every scan (2 Once
        # Upon a Time eps, 2026-06-03). Decode tolerantly; the silencedetect
        # lines we actually parse are plain ASCII.
        proc = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace",
            check=False, timeout=timeout_s,
        )
    except FileNotFoundError:
        _log.error("ffmpeg binary not found at %r", ffmpeg_bin)
        return None, [], []
    except subprocess.TimeoutExpired:
        _log.warning("detection pass exceeded %.0fs on %s — killed "
                     "(wedged input?)", timeout_s, video_path)
        return None, [], []

    if proc.returncode != 0:
        # ffmpeg returns non-zero on some malformed inputs but still
        # emits useful filter output. Don't bail unless we got nothing.
        _log.warning(
            "ffmpeg exited %s on %s — proceeding with whatever stderr produced",
            proc.returncode, video_path,
        )

    return _parse_ffmpeg_stderr(proc.stderr or "")


def _parse_ffmpeg_stderr(text: str) -> Tuple[List[Dict], List[Dict], List[Dict]]:
    blacks: List[Dict] = []
    silences: List[Dict] = []
    scenes: List[Dict] = []

    # silencedetect emits start and end on separate lines, so we
    # carry the open start across iterations until we see the end.
    pending_silence_start: Optional[float] = None

    for line in text.splitlines():
        if "blackdetect" in line:
            m = _RE_BLACK.search(line)
            if m:
                start = float(m.group("start"))
                end = float(m.group("end"))
                dur = float(m.group("dur"))
                blacks.append({
                    "start": start,
                    "end": end,
                    "duration": dur,
                    "midpoint": (start + end) / 2.0,
                })
            continue

        if "silencedetect" in line:
            ms = _RE_SIL_START.search(line)
            if ms:
                pending_silence_start = float(ms.group("start"))
                continue
            me = _RE_SIL_END.search(line)
            if me and pending_silence_start is not None:
                end = float(me.group("end"))
                dur_str = me.group("dur")
                dur = float(dur_str) if dur_str else (end - pending_silence_start)
                silences.append({
                    "start": pending_silence_start,
                    "end": end,
                    "duration": dur,
                    "midpoint": (pending_silence_start + end) / 2.0,
                })
                pending_silence_start = None
            continue

        if "showinfo" in line:
            mc = _RE_SCENE.search(line)
            if mc:
                t = float(mc.group("t"))
                scenes.append({"timestamp": t})

    return blacks, silences, scenes


# ---------------------------------------------------------------------------
# candidate scoring
# ---------------------------------------------------------------------------


def _build_candidates(
    blacks: List[Dict],
    silences: List[Dict],
    scenes: List[Dict],
    duration_s: float,
    cfg: Dict,
) -> List[Dict]:
    """Combine signals into a list of scored candidate break timestamps.

    Black frames are first-class candidates. Spans with NO interior black
    coverage are filled from the OTHER signals (scene cuts by isolation +
    silence ends by duration) via `_fill_gap_candidates`, so a show with no
    fade-to-black still gets real options instead of nothing. Black-rich
    episodes have no long gaps, so the fill adds nothing to them — their
    selection is byte-for-byte unchanged. (No-black fill: 2026-06-29.)

    Each candidate carries (T1.2, 2026-05-14):
      * ``score`` — raw internal score used by ``_select_breaks`` to
        choose which candidates survive max-per-hour pruning. Bigger
        is better; range is roughly 1-20.
      * ``black_duration`` / ``silence_duration`` — original signal
        durations preserved for confidence calculation downstream.
      * ``type`` — 'black' (high-confidence) or 'scene' (low-confidence).
      * ``has_silence`` — bool corroboration.
    """
    edge = cfg["edge_skip_s"]

    candidates: List[Dict] = []

    # Black frames: high confidence baseline.
    for b in blacks:
        t = b["midpoint"]
        if t < edge or t > duration_s - edge:
            continue
        score = 10.0 + min(b["duration"], 2.0) * 5.0  # longer black = better
        sil = _silence_overlap_near(t, silences)
        candidates.append({
            "timestamp": t,
            "type": "black",
            "score": score,
            "has_silence": sil["near"],
            "black_duration": b["duration"],
            "silence_duration": sil["best_dur"],
        })

    candidates.sort(key=lambda c: c["timestamp"])

    # Fill spans with NO interior black-frame coverage from the other signals.
    # Black-frame fades are the gold standard, but a lot of content has none
    # (dissolves, streaming rips, continuous-narration cooking/talk shows). The
    # OLD code kept a single scene per gap and only if silence sat within 3s —
    # which silently returned NOTHING for any show that talks continuously
    # (Good Eats: 44 scene cuts, 1 silence → empty) or has few cuts but lots of
    # quiet (slow horror: 2 cuts, 131 silences → empty). Now each no-black gap
    # gets multiple candidates from scene cuts (scored by isolation) AND silence
    # ends (scored by duration), neither gated on the other.
    gap_limit = cfg["max_gap_s"]
    for gap_start, gap_end in _find_long_gaps(candidates, duration_s, gap_limit, edge):
        candidates.extend(
            _fill_gap_candidates(gap_start, gap_end, scenes, silences, duration_s, cfg)
        )

    candidates.sort(key=lambda c: c["timestamp"])
    return candidates


def _fill_gap_candidates(
    gap_start: float, gap_end: float, scenes: List[Dict],
    silences: List[Dict], duration_s: float, cfg: Dict,
) -> List[Dict]:
    """Break candidates inside a span with no interior black-frame coverage,
    from scene cuts AND silences — so a no-fade-to-black show still gets real
    options. Two independent signals, NEITHER gated on the other:

      * scene cuts, scored by ISOLATION — clear space on the wider side = how
        strongly the cut borders a quiet stretch / sits at a montage edge. A
        cut buried in a rapid-cut demo sequence (small space both sides) is
        noise and is dropped. (Eyeball-confirmed on Good Eats: the clean breaks
        were the isolated cuts at the cluster edges; the clustered demo cuts
        were all mid-action.)
      * silence ENDS, scored by DURATION — where a quiet/atmospheric show
        actually transitions, for content where scene detection has nothing.
    """
    edge = cfg["edge_skip_s"]
    margin = 20.0
    lo = max(gap_start + margin, edge)
    hi = min(gap_end - margin, duration_s - edge)
    min_border = cfg.get("fill_min_border_s", 25)
    border_cap = cfg.get("fill_border_cap_s", 150)
    min_sil = cfg.get("fill_min_silence_s", 0.6)
    out: List[Dict] = []

    st = sorted(s["timestamp"] for s in scenes if lo <= s["timestamp"] <= hi)
    for i, t in enumerate(st):
        left = t - (st[i - 1] if i > 0 else gap_start)
        right = (st[i + 1] if i + 1 < len(st) else gap_end) - t
        border = max(left, right)
        if border < min_border:
            continue  # buried in a cluster — demo noise, not a boundary
        sil = _silence_overlap_near(t, silences)
        score = 2.0 + min(border, border_cap) / border_cap * 6.0
        if sil["near"]:
            score += min(sil["best_dur"], 2.0)  # silence corroboration = bonus, not gate
        out.append({
            "timestamp": t, "type": "scene", "score": score,
            "has_silence": sil["near"], "black_duration": 0.0,
            "silence_duration": sil["best_dur"],
        })

    for s in silences:
        t = s["end"]
        if not (lo <= t <= hi) or s["duration"] < min_sil:
            continue
        out.append({
            "timestamp": t, "type": "silence",
            "score": 3.0 + min(s["duration"], 4.0) / 4.0 * 6.0,
            "has_silence": True, "black_duration": 0.0,
            "silence_duration": s["duration"],
        })

    return out


def _silence_near(t: float, silences: List[Dict], window_s: float = 3.0) -> bool:
    for s in silences:
        if abs(t - s["midpoint"]) < window_s:
            return True
    return False


def _silence_overlap_near(
    t: float, silences: List[Dict], window_s: float = 3.0,
) -> Dict:
    """Like ``_silence_near`` but also returns the DURATION of the
    longest silence event within the window. Used by T1.2 confidence
    scoring — co-occurring silence duration is a key act-break signal
    (real act breaks pause cleanly; mid-scene fades-to-black don't)."""
    near = False
    best_dur = 0.0
    for s in silences:
        if abs(t - s["midpoint"]) < window_s:
            near = True
            if s["duration"] > best_dur:
                best_dur = s["duration"]
    return {"near": near, "best_dur": best_dur}


def _score_scene(
    t: float, ideal_t: float, silences: List[Dict], cfg: Dict
) -> float:
    """Score a scene-change candidate at time ``t`` for break placement.

    Closer to the gap center is better; meaningful silence within 3s
    is a strong positive; baseline 1.0 so a perfectly-centered scene
    with no silence is still in the running but probably won't pass
    the >=3.0 acceptance bar.
    """
    score = 1.0
    score -= abs(t - ideal_t) / 60.0 * 2.0  # 2 points per minute off-center

    best_silence = 0.0
    for s in silences:
        d = abs(t - s["midpoint"])
        if d < 3.0:
            duration_bonus = min(s["duration"], 2.0)
            proximity_bonus = (3.0 - d) / 3.0 * 2.0
            best_silence = max(best_silence, 5.0 + duration_bonus + proximity_bonus)
    score += best_silence
    return score


def _find_long_gaps(
    candidates: List[Dict], duration_s: float, gap_limit: float, edge: float
) -> List[Tuple[float, float]]:
    """Find spans where no candidate exists for longer than ``gap_limit``."""
    gaps: List[Tuple[float, float]] = []
    if not candidates:
        if duration_s - 2 * edge > gap_limit:
            gaps.append((edge, duration_s - edge))
        return gaps

    if candidates[0]["timestamp"] - edge > gap_limit:
        gaps.append((edge, candidates[0]["timestamp"]))
    for i in range(len(candidates) - 1):
        a = candidates[i]["timestamp"]
        b = candidates[i + 1]["timestamp"]
        if b - a > gap_limit:
            gaps.append((a, b))
    last = candidates[-1]["timestamp"]
    if duration_s - edge - last > gap_limit:
        gaps.append((last, duration_s - edge))
    return gaps


# ---------------------------------------------------------------------------
# final selection (max-per-hour cap, anti-clustering)
# ---------------------------------------------------------------------------


def _select_breaks(candidates: List[Dict], duration_s: float, cfg: Dict) -> List[Dict]:
    cap = cfg.get("max_breaks_per_hour")
    min_spacing = cfg["min_break_spacing_s"]

    if cap is None:
        # No cap — just enforce min-spacing greedily by score.
        return _greedy_dedupe(candidates, min_spacing)

    import math
    duration_hours = duration_s / 3600.0
    max_breaks = max(1, math.ceil(duration_hours * cap))
    if len(candidates) <= max_breaks:
        return _greedy_dedupe(candidates, min_spacing)

    # Pick highest-scoring candidates that are at least min_spacing
    # apart. If we can't fill max_breaks under that constraint, fall
    # back to filling without it (rare — only happens when scenes
    # cluster).
    by_score = sorted(candidates, key=lambda c: c["score"], reverse=True)
    picked: List[Dict] = []
    for c in by_score:
        if len(picked) >= max_breaks:
            break
        if all(abs(c["timestamp"] - p["timestamp"]) >= min_spacing for p in picked):
            picked.append(c)

    if len(picked) < max_breaks:
        # Relax spacing to fill remaining slots
        for c in by_score:
            if len(picked) >= max_breaks:
                break
            if c not in picked:
                picked.append(c)

    return sorted(picked, key=lambda c: c["timestamp"])


def _greedy_dedupe(candidates: List[Dict], min_spacing: float) -> List[Dict]:
    by_score = sorted(candidates, key=lambda c: c["score"], reverse=True)
    picked: List[Dict] = []
    for c in by_score:
        if all(abs(c["timestamp"] - p["timestamp"]) >= min_spacing for p in picked):
            picked.append(c)
    return sorted(picked, key=lambda c: c["timestamp"])


# ---------------------------------------------------------------------------
# segment shaping (matches liquid_blocks consumer expectations)
# ---------------------------------------------------------------------------


def _confidence_for_pick(pick: Dict, picks: List[Dict]) -> float:
    """Score a picked candidate's act-break-likeness, normalized 0.0-1.0.

    T1.2 (2026-05-14) signal weighting:

      * Type — 'black' candidates start at 0.60 base, 'scene' at 0.30
        (black-frame fades are the canonical broadcast act-break
        signature; scene-cuts without a fade are weaker)
      * Black duration — up to +0.20 for a 2-second fade (longer hold
        = stronger signal). Caps at 2s to avoid runaway scoring on
        long credit fades / station-ID blocks.
      * Silence corroboration — up to +0.20 when a 3-second silence
        overlaps the candidate window. Real act breaks pause cleanly;
        mid-scene fades-to-black don't.
      * Isolation — up to +0.10 if the candidate has no other
        candidate within 60 seconds. Clusters of candidates in tight
        windows usually mean "scene-change-heavy montage" rather than
        a real act boundary.

    Returns a float in [0.0, 1.0]. Score gets stamped onto the
    segment dict in ``_to_segments`` so downstream code (clip_break_
    points in liquid_blocks) can prefer higher-confidence candidates
    when the duration bucket asks for fewer breaks than detection
    found.
    """
    base = 0.60 if pick.get("type") == "black" else 0.30

    black_dur_bonus = min(float(pick.get("black_duration") or 0), 2.0) / 2.0 * 0.20
    silence_dur = float(pick.get("silence_duration") or 0)
    if silence_dur > 0:
        silence_bonus = min(silence_dur, 3.0) / 3.0 * 0.20
    else:
        silence_bonus = 0.0
    # Isolation: gap to nearest other pick (any direction).
    me = float(pick["timestamp"])
    nearest = float("inf")
    for other in picks:
        ot = float(other["timestamp"])
        if ot == me:
            continue
        gap = abs(ot - me)
        if gap < nearest:
            nearest = gap
    if nearest == float("inf"):
        iso_bonus = 0.10  # only candidate — strongest isolation
    else:
        iso_bonus = min(nearest, 60.0) / 60.0 * 0.10

    score = base + black_dur_bonus + silence_bonus + iso_bonus
    return max(0.0, min(1.0, score))


def _to_segments(picks: List[Dict], duration_s: float, cfg: Dict) -> List[Dict]:
    """Convert break-point timestamps to the segment list shape that
    ``liquid_blocks.make_plan`` consumes. Each segment carries
    chapter_start, chapter_end, segment_duration, and (T1.2+) a
    ``confidence`` field scoring the act-break-likeness of the BOUNDARY
    that opens the segment (= the picked candidate at chapter_start).
    The first segment's chapter_start is 0 (file start, not a picked
    break) so its confidence is null.

    First segment is [0, first_break]; final segment is
    [last_break, duration].
    """
    if not picks:
        return []

    # Index picks by rounded timestamp so we can look them up after
    # the dedup pass below.
    pick_by_t: Dict[float, Dict] = {}
    for p in picks:
        pick_by_t[round(p["timestamp"], 3)] = p
    timestamps = sorted(pick_by_t.keys())

    segments: List[Dict] = []
    prev = 0.0
    # boundary_confidence describes the break that OPENS each segment
    # (the one at chapter_start) — that is the contract clip_break_points
    # reads (it scores the candidate boundary at break_points[i]
    # ["chapter_start"] using break_points[i]["boundary_confidence"]).
    # seg[0] opens at the file start (prev=0, NOT a picked break) so its
    # confidence is None; every later segment opens at the PREVIOUS
    # picked break, whose score we carry forward in prev_conf. Storing
    # the score on the segment whose chapter_END is the break (the old
    # behavior) put it off-by-one vs the consumer, which made the strong
    # first act break read as the next break's score and the last break
    # read as None — so the post-intro fade-to-black break got dropped.
    prev_conf = None
    for t in timestamps:
        pick = pick_by_t[t]
        segments.append({
            "chapter_start": prev,
            "chapter_end": t,
            "boundary_confidence": prev_conf,
        })
        prev = t
        prev_conf = _confidence_for_pick(pick, picks)
    # Final segment opens at the last picked break → carry its score so
    # the last candidate boundary keeps its (often strongest) confidence.
    segments.append({
        "chapter_start": prev,
        "chapter_end": duration_s,
        "boundary_confidence": prev_conf,
    })

    # Drop any segment shorter than min_segment_s. We accomplish this
    # by repeatedly merging the shortest segment with its neighbor
    # until the smallest segment is >= min_segment_s.
    min_seg = cfg["min_segment_s"]
    while len(segments) > 1:
        durs = [(s["chapter_end"] - s["chapter_start"], i) for i, s in enumerate(segments)]
        d, idx = min(durs)
        if d >= min_seg:
            break
        # merge idx into a neighbor (prefer left neighbor unless idx is 0)
        if idx == 0:
            segments[1]["chapter_start"] = segments[0]["chapter_start"]
            # The merged segment's boundary is now the file start →
            # boundary_confidence becomes None.
            segments[1]["boundary_confidence"] = None
            segments.pop(0)
        else:
            segments[idx - 1]["chapter_end"] = segments[idx]["chapter_end"]
            # The merge dropped a boundary, but kept idx-1's opening
            # boundary; its confidence stays.
            segments.pop(idx)

    for s in segments:
        s["segment_duration"] = s["chapter_end"] - s["chapter_start"]

    return segments
