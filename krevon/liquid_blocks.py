import datetime
import itertools
import os
import time

# Module-level names on purpose: tests (and liquid_manager, which
# re-exports BlockPlanEntry) reach them through this module.
from krevon.block_plan import BlockPlanEntry
from krevon.fluid_builder import FluidBuilder
from krevon.media_processor import MediaProcessor
from krevon.reel_cutter import ReelCutter


# ---------------------------------------------------------------------------
# Commercial-break count, derived from content runtime (T1.3+, 2026-05-14)
# ---------------------------------------------------------------------------

#: Edge guard — candidates within this many seconds of file start or end
#: are dropped before time-based selection. Protects against the
#: cold-open's opening fade and the closing tag-scene stinger being
#: mistaken for act breaks. Universal rule, no operator config.
EDGE_GUARD_SECONDS = 60.0

#: T1.2 (2026-05-14) — half-width of the time window the picker
#: searches around each target. Inside the window we pick by
#: (confidence, distance) combined score; outside we fall back to
#: globally-nearest. 30 seconds keeps "the right act break" within
#: reach without letting us accept candidates that are obviously
#: wrong-place.
T1_2_WINDOW_SECONDS = 30.0

#: Post-intro anchor (2026-06-29). Sitcoms (and many dramas) take a
#: commercial break right after the cold-open/theme — a strong fade-to-
#: black 1-4 min in. That break is structurally EARLIER than any evenly-
#: spaced target, so the time-based selector would always drop it (a
#: 22-min/3-break show's targets land at ~5:42/11:24/17:05, nowhere near
#: a 2:09 post-intro break). When a high-confidence (real black) break
#: sits in this early window, we pin it as break #1 and redistribute the
#: rest. MIN_CONFIDENCE is the black-break gate (scene cuts top out
#: ~0.5; a real fade-to-black scores ~0.7+) so we never anchor on a
#: weak scene cut that could land mid-dialogue.
POST_INTRO_MAX_SECONDS = 4 * 60.0
POST_INTRO_MIN_CONFIDENCE = 0.6

#: Media-segments intro feed (2026-09-28, local-LLM plan Phase 1
#: leftover). When the fingerprint scanner knows this file's intro
#: window, the intro's END is a premium break-#1 candidate — the
#: audience expects the first commercials right after the theme, and
#: the fingerprint boundary is exact where the black-frame guess is
#: approximate. An existing detector candidate within MERGE_S seconds
#: gets boosted to INTRO_BREAK_CONFIDENCE (and wins the post-intro
#: anchor); otherwise a boundary is synthesized at the intro's end.
#: Fingerprint-derived candidates also bypass POST_INTRO_MAX_SECONDS —
#: a Buffy-length teaser puts the KNOWN intro end past 4 minutes, and
#: exact knowledge outranks the heuristic window.
INTRO_BREAK_CONFIDENCE = 0.98
INTRO_BREAK_MERGE_S = 5.0
#: Furthest an intro-end break steps back when the theme is sung.
SUNG_INTRO_BACK_S = 1.5

#: The post-intro guarantee (2026-10-02): one break always lands right
#: after a show's intro sequence — the most natural place for one, and
#: how broadcast TV worked. When the fingerprint knows the intro, EVERY
#: plan path breaks at its end — detector-picked, used-as-is, synthesized
#: even splits, natural mode — and no other break may sit within
#: INTRO_CLEAR_S of it (or anywhere inside the intro): a pod on each side
#: of a 55-second theme is two breaks a minute apart (Nurse Jackie's
#: cold-open fade + intro end, 22 times in two days of Med/Drama TV).
INTRO_CLEAR_S = 120.0

#: ...except a show that OPENS on its theme (2026-10-02): in broadcast
#: TV, shows that started with their theme played act 1 before the first
#: commercial break. An intro starting in the first THEME_FIRST_S
#: seconds is theme-first: its end is NOT a break, the early-black
#: anchor stays off, and no break may land inside the theme or within
#: INTRO_CLEAR_S after it — act one plays first.
THEME_FIRST_S = 15.0

#: Break-judgment feed (2026-09-28, local-LLM plan Phase 3 rung 1).
#: When the local LLM has read the transcript around a candidate
#: boundary (krevon/break_judge.py, break_judgments table), its
#: verdict adjusts the picker: a confident MID_SCENE is vetoed inside
#: the search window (the cut lands inside an ongoing conversation —
#: the one placement everyone notices), and an ACT_BREAK lifts the
#: candidate's effective confidence (dialogue proves the show meant
#: to cut away here) so it can outscore a nearer scene cut. Data-
#: driven and fully optional: no judgments for the file → identical
#: behavior. The global-nearest fallback ignores the veto on purpose
#: — "always pick something" outranks it when the window is barren.
BREAK_JUDGE_VETO_CONF = 0.75
BREAK_JUDGE_MATCH_S = 1.5

_INTRO_END_CACHE: dict = {}

# The three per-file lookups below (intro, transcript words, break
# judgments) are cached per process: a rebuild asks thousands of times.
# But "nothing yet" is not a permanent answer — the server plans episodes
# for weeks while Whisper and the fingerprint scan are still working
# through the library, and a file planned before its data landed kept
# "no intro / no transcript" until the next restart, silently skipping
# the post-intro break and the dialogue rule (review 2026-10-03). So an
# EMPTY answer is kept only briefly, and a failed lookup (database busy)
# isn't kept at all.
_EMPTY_TTL_S = 600.0
_MISS = object()


def _cache_get(cache: dict, path):
    hit = cache.get(path)
    if hit is None:
        return _MISS
    val, expires = hit
    if expires is not None and time.monotonic() > expires:
        cache.pop(path, None)
        return _MISS
    return val


def _cache_put(cache: dict, path, val, *, empty: bool) -> None:
    if len(cache) > 4096:
        cache.clear()
    cache[path] = (val, time.monotonic() + _EMPTY_TTL_S if empty else None)


def _intro_for(path) -> tuple | None:
    """This file's detected intro window (start_s, end_s) from
    media_segments, or None. Tiny per-process cache — plan builds ask
    thousands of times per rebuild and the answer only changes on a
    rescan + restart."""
    if not path:
        return None
    hit = _cache_get(_INTRO_END_CACHE, path)
    if hit is not _MISS:
        return hit
    val = None
    failed = False
    try:
        import os as _os
        from krevon.db_util import connect_db
        from krevon.library_io import LibraryIO
        rp = _os.path.realpath(path)
        with connect_db(LibraryIO().db_path) as conn:
            row = conn.execute(
                "SELECT start_s, end_s, confidence FROM media_segments "
                "WHERE segment_type = 'intro' AND path IN (?, ?) "
                "LIMIT 1", (str(path), rp)).fetchone()
        if row and (row[2] or 0) >= 0.6:
            val = (float(row[0] or 0.0), float(row[1]))
    except Exception:  # noqa: BLE001 — table absent / DB busy → no feed
        val, failed = None, True
    if not failed:
        _cache_put(_INTRO_END_CACHE, path, val, empty=val is None)
    return val


def _intro_end_for(path) -> float | None:
    intro = _intro_for(path)
    return intro[1] if intro else None


def _theme_first(intro) -> bool:
    return isinstance(intro, tuple) and intro[0] < THEME_FIRST_S


def _intro_usable(intro, content_duration: float) -> bool:
    """A known intro whose end is a legal break (outside the first/last
    minute edge guard)."""
    if intro is None:
        return False
    end = intro[1] if isinstance(intro, tuple) else intro
    return EDGE_GUARD_SECONDS <= end <= content_duration - EDGE_GUARD_SECONDS


def _fold_intro(break_points, intro, content_duration: float) -> list:
    """Make the intro's end a flagged boundary (`intro_derived`) of an
    ordered break_points list — boost the detector candidate within
    INTRO_BREAK_MERGE_S that confirms it, or split the segment the
    detector missed it in — then drop every other boundary inside the
    intro or within INTRO_CLEAR_S of its end, so the theme never sits
    between two pods. `intro` is (start, end) or a bare end. A
    theme-first intro is never a break: only the clearing runs, from
    the top of the show to INTRO_CLEAR_S past the theme."""
    if not break_points:
        return break_points
    if _theme_first(intro):
        end = float(intro[1])
        break_points = [dict(b) for b in break_points]
        kept = [break_points[0]]
        for bp in break_points[1:]:
            if bp["chapter_start"] < end + INTRO_CLEAR_S:
                prev = kept[-1]
                prev["chapter_end"] = bp["chapter_end"]
                prev["segment_duration"] = prev["chapter_end"] - prev["chapter_start"]
                continue
            kept.append(bp)
        return kept
    if not _intro_usable(intro, content_duration):
        return break_points
    break_points = [dict(b) for b in break_points]
    if isinstance(intro, tuple):
        start, end = intro
    else:
        start, end = None, float(intro)
    nearest = None
    for i in range(1, len(break_points)):
        d = abs(break_points[i]["chapter_start"] - end)
        if d <= INTRO_BREAK_MERGE_S and (
                nearest is None
                or d < abs(break_points[nearest]["chapter_start"] - end)):
            nearest = i
    if nearest is not None:
        bp = break_points[nearest]
        bp["boundary_confidence"] = max(
            float(bp.get("boundary_confidence") or 0.0),
            INTRO_BREAK_CONFIDENCE)
        bp["intro_derived"] = True
    else:
        for i, bp in enumerate(break_points):
            if bp["chapter_start"] < end < bp["chapter_end"]:
                tail = dict(bp)
                tail["chapter_start"] = end
                tail["boundary_confidence"] = INTRO_BREAK_CONFIDENCE
                tail["intro_derived"] = True
                if "segment_duration" in tail:
                    tail["segment_duration"] = tail["chapter_end"] - end
                bp["chapter_end"] = end
                if "segment_duration" in bp:
                    bp["segment_duration"] = end - bp["chapter_start"]
                break_points.insert(i + 1, tail)
                break
    before = INTRO_CLEAR_S
    if start is not None:
        before = max(before, end - start + 30.0)
    kept = [break_points[0]]
    for bp in break_points[1:]:
        t = bp["chapter_start"]
        if not bp.get("intro_derived") and end - before < t < end + INTRO_CLEAR_S:
            prev = kept[-1]      # absorb it: one segment runs through
            prev["chapter_end"] = bp["chapter_end"]
            prev["segment_duration"] = prev["chapter_end"] - prev["chapter_start"]
            continue
        kept.append(bp)
    return kept


_BREAK_JUDGMENTS_CACHE: dict = {}


#: Dialogue-gap rule (2026-10-02).
#: Whisper's per-word timings say exactly when someone is talking. A
#: break that lands inside continuous speech — the cut everyone notices
#: — is (1) vetoed as a certain MID_SCENE in the picker, and (2) as a
#: last pass on EVERY path (picked, used-as-is, synthesized even
#: splits), moved to the nearest real pause within DIALOGUE_SNAP_S.
#: No transcript → no change. Needs no GPU, unlike the LLM judge.
DIALOGUE_MIN_PAUSE_S = 0.8     # a gap this long between words is a pause
DIALOGUE_SNAP_S = 60.0         # how far a break may move to find one
DIALOGUE_EDGE_S = 60.0         # never move a break into the first/last minute
_DIALOGUE_CACHE: dict = {}


def _will_squeeze(content) -> bool:
    """Whether this episode's end credits will be squeezed (players'
    cable-style credits box, credits_cut.squeeze_point): the credits
    are known and run long enough. False on any doubt — the caller
    then keeps the Coming Up Next end bumper."""
    try:
        from krevon import credits_cut
        rp = getattr(content, "realpath", None)
        dur = float(getattr(content, "duration", 0) or 0)
        return bool(rp and dur
                    and credits_cut.squeeze_point(rp, dur) is not None)
    except Exception:  # noqa: BLE001
        return False


def _speech_words(path) -> list:
    """[(start, end)] of every spoken word in this file's transcript,
    sorted (segments Whisper flags as probably-not-speech dropped), or
    [] without a transcript."""
    if not path:
        return []
    hit = _cache_get(_DIALOGUE_CACHE, path)
    if hit is not _MISS:
        return hit
    words: list = []
    failed = False
    try:
        import json as _json
        import os as _os
        from krevon.db_util import connect_db
        from krevon.library_io import LibraryIO
        rp = _os.path.realpath(path)
        with connect_db(LibraryIO().db_path) as conn:
            row = conn.execute(
                "SELECT json_path FROM transcripts_index WHERE path IN "
                "(?, ?) AND status = 'ok' LIMIT 1", (str(path), rp)
            ).fetchone()
        if row and row[0]:
            with open(row[0]) as fh:
                segs = (_json.load(fh) or {}).get("segments") or []
            for seg in segs:
                if float(seg.get("no_speech_prob") or 0) >= 0.6:
                    continue
                ws = seg.get("words") or []
                if ws:
                    for w in ws:
                        try:
                            words.append((float(w["s"]), float(w["e"])))
                        except (KeyError, TypeError, ValueError):
                            continue
                else:
                    words.append((float(seg.get("start") or 0),
                                  float(seg.get("end") or 0)))
        words.sort()
    except Exception:  # noqa: BLE001 — no transcript / DB busy → no rule
        words, failed = [], True
    if len(_DIALOGUE_CACHE) > 512:
        _DIALOGUE_CACHE.clear()
    if not failed:
        _cache_put(_DIALOGUE_CACHE, path, words, empty=not words)
    return words


def _mid_speech(words: list, t: float) -> bool:
    """Is a cut at `t` inside continuous speech (a word spans it, or the
    words either side are closer together than a real pause)?"""
    prev_end = next_start = None
    for s, e in words:
        if s <= t <= e:
            return True
        if e < t:
            prev_end = e if prev_end is None else max(prev_end, e)
        elif s > t:
            next_start = s
            break
    if prev_end is None or next_start is None:
        return False
    return (next_start - prev_end) < DIALOGUE_MIN_PAUSE_S


def _nearest_pause(words: list, t: float, lo: float, hi: float,
                   reach: "float | None" = DIALOGUE_SNAP_S):
    """Midpoint of the real pause nearest `t` with lo <= point <= hi and
    |point - t| <= reach (None: anywhere in range), or None. Before the
    first word and after the last count too (half a pause out)."""
    if not words:
        return None
    half = DIALOGUE_MIN_PAUSE_S / 2.0
    points = [words[0][0] - half, words[-1][1] + half]
    for (s1, e1), (s2, e2) in zip(words, words[1:]):
        if s2 - e1 >= DIALOGUE_MIN_PAUSE_S:
            points.append((e1 + s2) / 2.0)
    best = None
    for m in points:
        if not (lo <= m <= hi) or (reach is not None
                                    and abs(m - t) > reach):
            continue
        if best is None or abs(m - t) < abs(best - t):
            best = m
    return best


def _line_start_before(words: list, t: float, back: float):
    """For a cut at `t` that clips a line of dialogue: a point just
    ahead of that line (0.25 s before its first word, inside the real
    pause before it), when that is at most `back` seconds earlier; else
    None. Never moves forward."""
    k = next((i for i, (_s, e) in enumerate(words) if e >= t), None)
    if k is None:
        return None
    while k > 0 and words[k][0] - words[k - 1][1] < DIALOGUE_MIN_PAUSE_S:
        k -= 1
    m = max(0.0, words[k][0] - 0.25)
    return m if t - back <= m <= t else None


def _dialogue_judgments(path, break_points) -> list:
    """Certain MID_SCENE verdicts for candidate boundaries that land in
    continuous speech — fed to the picker ahead of the LLM's verdicts,
    so the transcript's fact wins over an opinion at the same point."""
    words = _speech_words(path)
    if not words:
        return []
    out = []
    for bp in break_points or []:
        t = float(bp.get("chapter_start") or 0)
        if t > 0 and _mid_speech(words, t):
            out.append({"point_s": t, "verdict": "MID_SCENE",
                        "confidence": 1.0, "source": "dialogue"})
    return out


def _all_judgments(path, break_points) -> list:
    return _dialogue_judgments(path, break_points) \
        + _break_judgments_for(path)


#: Two commercial breaks are never closer together than this (the same
#: two minutes the intro rules use).
MIN_BREAK_GAP_S = INTRO_CLEAR_S


def _join(prev: dict, nxt: dict) -> None:
    """Segment `prev` absorbs `nxt`: the boundary between them is gone."""
    prev["chapter_end"] = nxt["chapter_end"]
    prev["segment_duration"] = prev["chapter_end"] - prev["chapter_start"]


def _rank(bp: dict) -> int:
    """Which of two crowded breaks stays: the known intro end, then an
    authored chapter, then anything else (the earlier one)."""
    return 2 if bp.get("intro_derived") else 1 if bp.get("authored") else 0


def _space_breaks(break_points, intro=None,
                  min_gap: float = MIN_BREAK_GAP_S) -> list:
    """Drop the weaker of any two breaks less than `min_gap` apart, and
    any break a theme-first show would take before act one has run.

    The two-minute rule was only enforced where the intro is folded in.
    Three other paths could still crowd breaks: a detector set small
    enough to be used as it is (blacks at 6:40 and 7:45 both became
    breaks), the picker's nearest-candidate fallback, and the dialogue
    pass moving a break toward its neighbour (review 2026-10-03)."""
    if not break_points or len(break_points) < 2:
        return break_points
    floor = None
    if _theme_first(intro):
        floor = float(intro[1]) + INTRO_CLEAR_S
    kept = [dict(break_points[0])]
    for bp in break_points[1:]:
        bp = dict(bp)
        t = float(bp["chapter_start"])
        if floor is not None and t < floor:
            _join(kept[-1], bp)
            continue
        if len(kept) >= 2 and t - float(kept[-1]["chapter_start"]) < min_gap:
            if _rank(bp) > _rank(kept[-1]):
                # the later break is the stronger one: the earlier goes
                gone = kept.pop()
                _join(kept[-1], gone)
                kept.append(bp)
            else:
                _join(kept[-1], bp)
            continue
        kept.append(bp)
    return kept


def _top_up_theme_first(break_points, intro, want_breaks: int,
                        content_duration: float) -> list:
    """A theme-first show loses every candidate break in its theme and
    opening two minutes. If that leaves fewer breaks than the show
    should have, all the commercial time lands in what is left — one
    seven-minute pod, sometimes a minute before the end. Add even
    breaks in the longest stretches (never before act one has run,
    never within MIN_BREAK_GAP_S of another) until the count is back.
    The dialogue pass then settles each on a real pause."""
    if not _theme_first(intro) or not break_points:
        return break_points
    floor = float(intro[1]) + INTRO_CLEAR_S
    bps = [dict(b) for b in break_points]
    while len(bps) - 1 < want_breaks:
        best = None
        for i, seg in enumerate(bps):
            lo = float(seg["chapter_start"])
            if i == 0:
                lo = max(lo, floor - MIN_BREAK_GAP_S)
            hi = float(seg["chapter_end"])
            if i == len(bps) - 1:
                hi = min(hi, content_duration - EDGE_GUARD_SECONDS
                         + MIN_BREAK_GAP_S)
            room = hi - lo
            if room >= 2 * MIN_BREAK_GAP_S and (best is None or room > best[0]):
                best = (room, i, (lo + hi) / 2.0)
        if best is None:
            break
        _room, i, mid = best
        seg = bps[i]
        tail = {"chapter_start": mid, "chapter_end": seg["chapter_end"],
                "segment_duration": seg["chapter_end"] - mid}
        seg["chapter_end"] = mid
        seg["segment_duration"] = mid - seg["chapter_start"]
        bps.insert(i + 1, tail)
    return bps


def _dialogue_safe(break_points, path, content_duration: float,
                   intro=None) -> list:
    """Last pass: a break NEVER lands mid-sentence (2026-10-06). Any
    chosen break still inside continuous speech moves to the nearest
    real pause — within DIALOGUE_SNAP_S if there is one, else anywhere
    between its neighbours (a minute from the edges, two minutes from
    the breaks either side). With no pause anywhere it may go, the break
    is dropped: the two segments play as one and its commercials join
    the closing pod (ReelCutter plays leftover reels at the end), so the
    slot's time is unchanged.

    An exact intro end first steps BACK to just before a line it clips
    (act one often starts talking the instant the theme ends — The
    Office S04E02 cut 0.02 s into "I'm"); authored chapters get the same
    test as any break."""
    words = _speech_words(path)
    if not words or not break_points or len(break_points) < 2:
        return break_points
    bps = [dict(b) for b in break_points]
    i = 1
    while i < len(bps):
        prev, cur = bps[i - 1], bps[i]
        t = float(cur.get("chapter_start") or 0)
        if abs(float(prev.get("chapter_end") or 0) - t) > 0.5 \
                or not _mid_speech(words, t):
            i += 1     # a trimmed gap (not a plain seam), or a pause
            continue
        m = None
        # Room to move: a minute from the ends of the show, two minutes
        # from the break either side (it was one — a break could slide
        # to 70 s after the intro pod), and never back into a
        # theme-first show's act one.
        lo = DIALOGUE_EDGE_S
        if i >= 2:
            lo = max(lo, float(prev.get("chapter_start") or 0)
                     + MIN_BREAK_GAP_S)
        if _theme_first(intro):
            lo = max(lo, float(intro[1]) + INTRO_CLEAR_S)
        hi = content_duration - DIALOGUE_EDGE_S
        if i < len(bps) - 1:
            hi = min(hi, float(cur.get("chapter_end") or content_duration)
                     - MIN_BREAK_GAP_S)
        if cur.get("intro_derived"):
            # A sung theme (words inside the intro) that runs straight
            # into dialogue reads as one long line: stepping back the
            # full INTRO_BREAK_MERGE_S cut the song's last seconds
            # (review 2026-10-03 B8). Then only the detector's fuzz —
            # a line begun a moment before the measured end — moves it.
            # Sung = words inside the intro earlier than any line the
            # nudge could be stepping back to.
            back = INTRO_BREAK_MERGE_S
            if intro and any(intro[0] <= ws and we <= t - INTRO_BREAK_MERGE_S
                             for ws, we in words):
                back = SUNG_INTRO_BACK_S
            m = _line_start_before(words, t, back)
            if m is not None and m <= float(prev.get("chapter_start") or 0):
                m = None
            lo = max(lo, t - back)   # never further back into the theme
        if m is None:
            m = _nearest_pause(words, t, lo, hi)
        if m is None:
            m = _nearest_pause(words, t, lo, hi, reach=None)
        if m is None:
            # Nowhere it may go: no break here at all.
            nxt_end = float(cur.get("chapter_end") or content_duration)
            prev["chapter_end"] = nxt_end
            prev["segment_duration"] = (
                t - float(prev.get("chapter_start") or 0)
                + float(cur.get("segment_duration")
                        or nxt_end - t))
            prev["dialogue_dropped_break"] = t
            del bps[i]
            continue
        prev["chapter_end"] = m
        prev["segment_duration"] = m - float(prev.get("chapter_start") or 0)
        cur["chapter_start"] = m
        cur["segment_duration"] = float(cur.get("chapter_end") or 0) - m
        cur["dialogue_moved_from"] = t
        i += 1
    return bps


def _break_judgments_for(path) -> list:
    """LLM break judgments for this file (break_judgments table), or
    []. Same tiny per-process cache pattern as _intro_end_for."""
    if not path:
        return []
    hit = _cache_get(_BREAK_JUDGMENTS_CACHE, path)
    if hit is not _MISS:
        return hit
    val: list = []
    failed = False
    try:
        import os as _os
        from krevon.db_util import connect_db
        from krevon.library_io import LibraryIO
        rp = _os.path.realpath(path)
        with connect_db(LibraryIO().db_path) as conn:
            rows = conn.execute(
                "SELECT point_s, verdict, confidence FROM "
                "break_judgments WHERE path IN (?, ?)",
                (str(path), rp)).fetchall()
        val = [{"point_s": float(r[0]), "verdict": r[1],
                "confidence": float(r[2] or 0.0)} for r in rows]
    except Exception:  # noqa: BLE001 — table absent / DB busy → no feed
        val, failed = [], True
    if not failed:
        _cache_put(_BREAK_JUDGMENTS_CACHE, path, val, empty=not val)
    return val


def _breaks_for_duration_seconds(content_secs: float) -> int:
    """Default break count derived from the file's actual runtime.

    Mirrors broadcast act structures:
        <16 min    →  0 breaks (animated short / anime episode — plays through)
        16-28 min  →  3 breaks (sitcom: cold open + 3 acts)
        28-50 min  →  4 breaks (hour drama: 4 acts)
        50-90 min  →  5 breaks (extended episode / TV movie)
        >=90 min   →  6 breaks (feature film)

    The 16-min boundary is the "short vs. sitcom" line — anime shorts
    (RWBY S01 4-15 min) and Saturday-morning cartoons play through;
    syndicated 22-min sitcoms get the classic 3-break rhythm. Bumped
    from <12 → <16 on 2026-05-14 to cover anime / cartoon outliers.

    No operator configuration — break_count is fully derived. Per-show
    overrides intentionally NOT supported; the locked-in direction is
    the system should work it out without being told (2026-05-14).

    This replaces the pre-T1.3 buffer-math (``int(buffer / break_duration)``)
    which produced too-many breaks for short content in long slots
    (e.g. a 12-min RWBY episode in a 30-min slot was getting 9+
    breaks split into microscopic content segments).
    """
    if content_secs is None or content_secs <= 0:
        return 0
    mins = content_secs / 60.0
    if mins < 16:
        return 0
    if mins < 28:
        return 3
    if mins < 50:
        return 4
    if mins < 90:
        return 5
    return 6


class LiquidBlock:
    """One slot of a channel's schedule: what airs from start_time until
    end_time. make_plan turns it into `plan`, the files a TV plays one
    after the other (the show cut at its breaks, the commercial pods and
    bumps between the pieces), summing exactly to the slot."""

    def __init__(self, content, start_time, end_time, title=None, break_strategy="standard", break_info=None):
        self.content = content
        self.start_time = start_time
        self.end_time = end_time
        # A block of several clips has no one title to borrow, so it
        # keeps whatever it was given (None included).
        borrow = title is None and type(content) is not list
        self.title = content.title if borrow else title
        self.break_strategy = break_strategy
        # The very dict the caller passed (make_plan may clear its
        # end_bump when there is no room for a Coming Up card).
        self.break_info = break_info or {}
        self.sequence_key = None
        # The content of the blocks that follow, filled in by the
        # scheduler before make_plan (the bumps can name what's next).
        self.lookahead = []
        self.reel_blocks = None
        self.plan = None
        # Set by make_plan when it had to invent even break points;
        # those must survive a reel fill that comes up short.
        self._break_points_synthesized = False
        if break_info:
            # Only a block given break settings has these attributes;
            # make_plan needs them, a block read back from the
            # database (plan already made) does not.
            self.start_bump = break_info.get("start_bump")
            self.end_bump = break_info.get("end_bump")
            self.bump_override = break_info.get("bump_dir")
            self.commercial_override = break_info.get("commercial_dir")

    def __str__(self):
        when = f"{self.start_time:%m/%d %H:%M} - {self.end_time:%H:%M}"
        return f"{when} - {self.title} - {os.path.basename(self.content.path)}"

    def content_duration(self):
        """Seconds of the show's file, from first frame to last."""
        return self.content.duration

    def playback_duration(self):
        # total_seconds, not .seconds: an episode inside a stack gets a
        # fractional share of the slot (5400 s over three episodes), and
        # dropping the fraction left the stack a second or two short.
        # …and real seconds, not label arithmetic: across the spring-
        # forward gap a block's labels are an hour further apart than
        # the time it gets on air.
        from krevon.dst_utils import real_seconds
        return real_seconds(self.start_time, self.end_time)

    def buffer_duration(self):
        return self.playback_duration() - self.content_duration()

    @staticmethod
    def clip_break_points(break_points, max_breaks, content_duration,
                          intro_end=None, judgments=None,
                          quality_floor=None):
        """Reduce a long list of candidate chapter boundaries to exactly
        `max_breaks` content segments (= max_breaks - 1 commercial
        breaks), distributing the chosen breaks evenly **across TIME**
        instead of across the index of the candidate list.

        The earlier implementation here walked the candidate list with
        a fixed integer step (`i * (len-1) / num_breaks`), which silently
        assumed candidates were uniformly time-spaced. They usually
        aren't — detection tends to cluster candidates around busy
        scene-change regions and find sparser pickings during long
        monologue scenes. Index-step then picked badly-positioned
        breaks (e.g. landing mid-act on minute 11 when the actual act
        break was at minute 7).

        Time-based selection asks instead: "I want a break at roughly
        T = content_duration * i / max_breaks; which candidate
        boundary is CLOSEST to T?" — and picks that one. For a 25-min
        sitcom with candidates at {4, 7, 11, 14, 18, 22, 25} and
        max_breaks=3, the targets are 8.33 and 16.67. Closest
        candidates: 7 (dist 1.33) and 18 (dist 1.33). Breaks land at
        7 and 18 — much closer to actual act-break positions than the
        old index-step's 11 and 22.

        Returns a list of `{chapter_start, chapter_end}` dicts spanning
        [0, content_duration). Empty list if `max_breaks` <= 0 or no
        candidates exist.
        """
        # Candidates arrive as boundary times or as segments, in any
        # order: make them sorted segments covering the whole file.
        break_points = MediaProcessor.calc_black_segments(
            break_points, content_duration)

        # Media-segments intro feed + the post-intro guarantee: the
        # fingerprint-known intro end becomes a flagged boundary and its
        # neighbourhood is cleared (see _fold_intro).
        break_points = _fold_intro(break_points, intro_end, content_duration)

        # Natural-breaks mode (backlog/natural_breaks_mode.md, Phase 1
        # shipped 2026-09-28): never place a break the evidence can't
        # justify. A boundary survives only when the fingerprint knows
        # it (intro_derived), the LLM judged it an ACT_BREAK, or the
        # detector scored it at/above the station's confidence floor —
        # and a confident MID_SCENE verdict disqualifies regardless.
        # When nothing survives, the show plays uninterrupted and the
        # commercial pod lands after it (the reel flow already does
        # this for a single-segment plan). quality_floor=None keeps
        # today's behavior exactly.
        if quality_floor is not None and len(break_points) > 1:
            def _bp_judgment(t):
                best = None
                for row in (judgments or []):
                    d = abs(row["point_s"] - t)
                    if d <= BREAK_JUDGE_MATCH_S and (
                            best is None or d < abs(
                                best["point_s"] - t)):
                        best = row
                return best

            def _qualified(bp):
                if bp.get("intro_derived"):
                    return True
                jv = _bp_judgment(bp["chapter_start"])
                if jv is not None:
                    if jv["verdict"] == "MID_SCENE" and \
                            jv["confidence"] >= BREAK_JUDGE_VETO_CONF:
                        return False
                    if jv["verdict"] == "ACT_BREAK" and \
                            jv["confidence"] >= 0.6:
                        return True
                if bp.get("authored"):
                    return True
                conf = bp.get("boundary_confidence")
                return conf is not None and \
                    float(conf) >= float(quality_floor)

            kept = [dict(bp) for bp in break_points[1:]
                    if _qualified(bp)]
            last_end = break_points[-1]["chapter_end"]
            rebuilt = [dict(break_points[0])] + kept
            for i in range(len(rebuilt) - 1):
                rebuilt[i]["chapter_end"] = \
                    rebuilt[i + 1]["chapter_start"]
                rebuilt[i]["segment_duration"] = (
                    rebuilt[i]["chapter_end"]
                    - rebuilt[i]["chapter_start"])
            rebuilt[-1]["chapter_end"] = last_end
            rebuilt[-1]["segment_duration"] = (
                last_end - rebuilt[-1]["chapter_start"])
            break_points = rebuilt

        if max_breaks <= 0 or not break_points:
            return []
        if len(break_points) <= max_breaks:
            return break_points            # few enough already: keep them all

        def _whole_file():
            return {"chapter_start": break_points[0]["chapter_start"],
                    "chapter_end": break_points[-1]["chapter_end"]}

        segments_wanted = int(max_breaks)
        pods_wanted = segments_wanted - 1
        if pods_wanted <= 0:
            return [_whole_file()]         # one segment: the show plays through

        # Candidate boundary indices into break_points: every index
        # except 0 (file start) and the implicit endpoint. The boundary
        # AT index i sits at break_points[i].chapter_start.
        #
        # Edge guard (T1.3+, 2026-05-14): drop candidates within
        # EDGE_GUARD_SECONDS of file start or end. Protects against the
        # cold-open's opening fade-to-black being mistaken for an act
        # break (which would land break 1 too early) and against the
        # final tag-scene stinger doing the same at the end. Universal
        # rule, no operator config. If the guard removes ALL
        # candidates, we fall through to a single segment (no breaks)
        # — better than placing a break at second 3 of a cold open.
        all_indices = list(range(1, len(break_points)))
        edge_min = EDGE_GUARD_SECONDS
        edge_max = max(edge_min, content_duration - EDGE_GUARD_SECONDS)
        candidate_indices = [
            i for i in all_indices
            if edge_min <= break_points[i]["chapter_start"] <= edge_max
        ]
        if not candidate_indices:
            return [_whole_file()]
        candidate_times = [break_points[i]["chapter_start"] for i in candidate_indices]
        # T1.2 (2026-05-14): per-candidate boundary confidence (0.0-1.0),
        # populated by the chapter detector based on black-frame +
        # silence + isolation signals. None on legacy rows from
        # pre-T1.2 detection — picker treats those as "neutral" and
        # the selection falls through to pure nearest-time (T1.1
        # behavior).
        candidate_confidences = [
            break_points[i].get("boundary_confidence")
            for i in candidate_indices
        ]
        candidate_intro_flags = [
            bool(break_points[i].get("intro_derived"))
            for i in candidate_indices
        ]
        # Break-judgment feed: nearest LLM verdict within MATCH_S of
        # each candidate boundary (judged points are the detector's
        # own boundaries, so this is normally an exact hit).
        candidate_judgments = [None] * len(candidate_times)
        if judgments:
            for j, t in enumerate(candidate_times):
                best = None
                for row in judgments:
                    d = abs(row["point_s"] - t)
                    if d <= BREAK_JUDGE_MATCH_S and (
                            best is None or d < best[0]):
                        best = (d, row)
                if best:
                    candidate_judgments[j] = best[1]

        # Target times: evenly spaced across the full content duration.
        # For max_breaks=3 and duration=25min: targets at 8.33 and 16.67.
        targets = [
            content_duration * (i / segments_wanted)
            for i in range(1, segments_wanted)
        ]

        # For each target, pick the candidate boundary that scores
        # best on a (confidence, time-distance) combination.
        #
        # T1.1 (legacy) picked the strictly-nearest candidate by time.
        # T1.2 widens the search to a +/-T1_2_WINDOW_SECONDS window and
        # picks by:
        #   combined_score = 0.6 * confidence + 0.4 * (1 - time_dist/WINDOW)
        # When all candidates lack confidence (pre-T1.2 detection
        # data, or the file has no scored breakpoints), the per-
        # candidate score collapses to "negative time distance" so
        # the picker degrades gracefully to T1.1 nearest-time behavior.
        #
        # If NO candidates fall inside the window, fall back to the
        # strictly-nearest candidate anywhere in the file.
        chosen = []
        seen_idx = set()

        # Post-intro anchor: if a high-confidence (real fade-to-black)
        # break sits in the early post-intro window and is earlier than
        # the first even target, pin it as break #1 and redistribute the
        # remaining breaks evenly across [anchor, end]. Fires only when
        # such a break exists, so shows without a clean post-intro break
        # keep the pure even-target behavior below.
        anchor_local = None
        anchor_key = None
        # A theme-first show runs act one before its first pod: no
        # early anchor at all (the even targets place break #1).
        if targets and not _theme_first(intro_end):
            for j, t in enumerate(candidate_times):
                conf = candidate_confidences[j]
                # Fingerprint-derived intro boundaries bypass the 4-min
                # heuristic window: the intro END is known exactly, and
                # long-teaser shows (Buffy) put it past 4 minutes.
                in_window = (t <= POST_INTRO_MAX_SECONDS
                             or candidate_intro_flags[j])
                # Judgment veto applies to the anchor too — a high-
                # conf black frame 2 minutes in can still be a mid-
                # scene beat (A-Team opens ON its theme, so there is
                # no designed post-intro break at all). Fingerprint-
                # derived candidates stay exempt: exact intro-end
                # knowledge outranks the transcript's opinion.
                jv = candidate_judgments[j]
                if (jv is not None and not candidate_intro_flags[j]
                        and jv["verdict"] == "MID_SCENE"
                        and jv["confidence"] >= BREAK_JUDGE_VETO_CONF):
                    continue
                # The known intro end is break #1 even when it lands
                # after the first even target (long teaser, short show).
                if (in_window
                        and (t < targets[0] or candidate_intro_flags[j])
                        and conf is not None
                        and conf >= POST_INTRO_MIN_CONFIDENCE):
                    # Fingerprint knowledge outranks detector
                    # confidence outright: a teaser-end fade scores a
                    # perfect 1.0 yet sits BEFORE the theme — the
                    # known intro end is the doctrinal break #1.
                    key = (1 if candidate_intro_flags[j] else 0,
                           float(conf))
                    if anchor_key is None or key > anchor_key:
                        anchor_local, anchor_key = j, key
        if anchor_local is not None:
            anchor_idx = candidate_indices[anchor_local]
            chosen.append(anchor_idx)
            seen_idx.add(anchor_idx)
            anchor_time = candidate_times[anchor_local]
            remaining = pods_wanted - 1
            if remaining > 0:
                span = content_duration - anchor_time
                targets = [
                    anchor_time + span * (i / (remaining + 1))
                    for i in range(1, remaining + 1)
                ]
            else:
                targets = []

        for target in targets:
            best_local = None
            best_score = float("-inf")
            for j, t in enumerate(candidate_times):
                time_dist = abs(t - target)
                if time_dist > T1_2_WINDOW_SECONDS:
                    continue
                conf = candidate_confidences[j]
                jv = candidate_judgments[j]
                if jv is not None:
                    if jv["verdict"] == "MID_SCENE" and \
                            jv["confidence"] >= BREAK_JUDGE_VETO_CONF:
                        continue   # vetoed: cuts an ongoing scene
                    if jv["verdict"] == "ACT_BREAK":
                        # Dialogue-proven act-out: grant/raise the
                        # detector confidence so the T1.2 combined
                        # score can prefer it over a nearer scene
                        # cut (0.9-conf verdict → 0.81 floor).
                        conf = max(float(conf or 0.0),
                                   0.45 + 0.4 * jv["confidence"])
                if conf is None:
                    score = -time_dist
                else:
                    time_score = 1.0 - (time_dist / T1_2_WINDOW_SECONDS)
                    score = 0.6 * float(conf) + 0.4 * time_score
                if score > best_score:
                    best_score = score
                    best_local = j
            if best_local is None:
                # Nothing inside the window — fall back to globally
                # nearest by time. Preserves T1.1's "always pick
                # something" contract when targets fall in a candidate
                # desert. With judgments in hand the fallback prefers
                # the nearest NON-vetoed candidate first: a MID_SCENE
                # cut two minutes closer to target is a worse break
                # than a clean one farther out (break-timing accuracy
                # matters less to the viewer than not chopping a
                # conversation). Vetoed candidates stay eligible LAST,
                # so something always gets picked.
                def _vetoed(i):
                    jv = candidate_judgments[i]
                    return 1 if (jv is not None
                                 and jv["verdict"] == "MID_SCENE"
                                 and jv["confidence"]
                                 >= BREAK_JUDGE_VETO_CONF) else 0
                best_local = min(
                    range(len(candidate_times)),
                    key=lambda i: (_vetoed(i),
                                   abs(candidate_times[i] - target)),
                )
            chosen_idx = candidate_indices[best_local]
            # Dedupe: if two targets pick the same boundary (sparse
            # candidates), accept fewer breaks rather than picking a
            # worse second-choice. Better to skip a break than land it
            # on a bad moment.
            if chosen_idx not in seen_idx:
                seen_idx.add(chosen_idx)
                chosen.append(chosen_idx)

        # The chosen boundaries cut the file into the segments to air:
        # each runs from one boundary to the next, the last to the end.
        def _segment(start_idx, end_t):
            seg = {"chapter_start": break_points[start_idx]["chapter_start"],
                   "chapter_end": end_t}
            # Trust flags ride along, so the dialogue pass leaves an
            # exact intro end / authored chapter where it is.
            for flag in ("intro_derived", "authored"):
                if break_points[start_idx].get(flag):
                    seg[flag] = True
            return seg

        starts = [0] + sorted(chosen)
        ends = [break_points[i]["chapter_start"] for i in starts[1:]]
        ends.append(break_points[-1]["chapter_end"])
        return [_segment(i, t) for i, t in zip(starts, ends)]

    def make_plan(self, catalog):
        # Reset per-call state — make_plan can be invoked more than
        # once on the same LiquidBlock (e.g. when scheduler_v2
        # rebuilds a plan via a stack sub-block path). Without this
        # reset, ``_break_points_synthesized`` from a prior call
        # could survive and incorrectly route the post-fill safety
        # block (see ~line 320 below) for the next plan.
        self._break_points_synthesized = False

        # The seconds the show leaves free in its slot: commercials and
        # bumps fill them.
        diff = self.buffer_duration()

        _fluid, break_points, _from_chapters = self._candidate_points()

        # Break count derived from content runtime via the duration
        # bucket (see ``_breaks_for_duration_seconds`` at module top).
        # Replaces the pre-2026-05-14 buffer-math which produced too-
        # many breaks for short content in long slots (a 12-min RWBY
        # episode in a 30-min slot used to get 9+ microscopic breaks).
        desired_breaks = _breaks_for_duration_seconds(self.content_duration())
        desired_segments = max(1, desired_breaks + 1)
        # The fingerprint-known intro window — every path below breaks
        # at its end (the post-intro guarantee, see INTRO_CLEAR_S).
        _intro = _intro_for(getattr(self.content, "path", None))
        if not _theme_first(_intro) \
                and not _intro_usable(_intro, self.content_duration()):
            _intro = None
        # A theme-first intro clears the theme + act one's opening but
        # is never itself a break (THEME_FIRST_S).
        _intro_break = _intro if (_intro is not None
                                  and not _theme_first(_intro)) else None

        # Natural-breaks mode (per-station opt-in, station config
        # `break_mode: "natural"` + `natural_breaks_min_confidence`).
        # None = scheduled mode = today's behavior everywhere below.
        _nat_floor = None
        try:
            if str(catalog.config.get("break_mode") or
                   "scheduled").lower() == "natural":
                _nat_floor = float(
                    catalog.config.get(
                        "natural_breaks_min_confidence") or 0.7)
        except (AttributeError, TypeError, ValueError):
            _nat_floor = None
        # Authored (container/DVD) chapters carry no detector
        # confidence but ARE human-proven seams — in natural mode
        # they qualify outright (the MID_SCENE veto still outranks
        # them inside the quality gate).
        if _nat_floor is not None and _from_chapters and break_points:
            try:
                from krevon.db_util import connect_db as _cdb
                from krevon.fluid_statements import FluidStatements
                _c = _cdb(_fluid.db_path)
                _rec = FluidStatements.get_chapter_record(
                    _c, self.content.realpath)
                _c.close()
            except Exception:  # noqa: BLE001
                _rec = None
            if _rec and (_rec.get("source") or
                         "intrinsic") == "intrinsic":
                for _bp in break_points:
                    _bp["authored"] = True

        # Commercials at the end (2026-10-02): a station with
        # break_mode "end", or a show flagged on its page, plays the
        # episode through and airs the whole pod after it — the same
        # shape as short content below.
        try:
            from krevon import show_break_mode as _sbm
            # A commercial-free station (2026-12-07) plays every episode
            # through too: what is left after it is filled once, at the end.
            if _sbm.station_plays_through(catalog.config) \
                    or catalog.config.get("commercial_free") \
                    or _sbm.plays_through(
                        getattr(self.content, "realpath", None)):
                desired_breaks = 0
        except Exception:  # noqa: BLE001 — never block a plan on this
            pass

        if desired_breaks == 0:
            # Short content (under 12 min): play through uninterrupted.
            # strict_count=1 caps make_reel_fill's main loop at 1 reel
            # block — BUT make_reel_fill always appends a tail-fill
            # reel block beyond strict_count to consume residual buffer
            # (see catalog.make_reel_fill ~line 1515). cut_reels_into_base
            # then sees break_count=2 and would even-split content into
            # 2 chunks via its no-break_points fallback unless we hand
            # it a synthetic 1-segment break_points. That routes through
            # the with-break_points branch which pops the single segment
            # once, then loops appending reels at the end — producing
            # the intended [content] + [reel] + [tail-fill reel] shape.
            strict_count = 1
            break_points = [{
                "chapter_start": 0.0,
                "chapter_end": self.content_duration(),
                "segment_duration": self.content_duration(),
            }]
        elif break_points and len(break_points) >= 2:
            # Detector found enough chapter candidates. T1.1 (time-based
            # picking) clips down to the bucket-derived count, with the
            # edge guard (T1.3+) rejecting candidates within 60s of file
            # start/end before picking.
            # Natural mode must filter EVERY candidate set, not just
            # oversized ones — the quality gate lives inside
            # clip_break_points ahead of its early returns.
            # So must a known intro: a detector set already small
            # enough to use as-is still needs the intro end folded in.
            if len(break_points) > desired_segments \
                    or _nat_floor is not None or _intro is not None:
                break_points = self.clip_break_points(
                    break_points, desired_segments,
                    self.content_duration(),
                    intro_end=_intro,
                    judgments=_all_judgments(self.content.path, break_points),
                    quality_floor=_nat_floor)
            # Whatever path chose them: no two breaks under two minutes
            # apart, none before a theme-first show's act one.
            break_points = _space_breaks(break_points, _intro)
            if _nat_floor is None and len(break_points) > 1:
                break_points = _top_up_theme_first(
                    break_points, _intro, desired_breaks,
                    self.content_duration())
            strict_count = len(break_points) - 1
            if (_nat_floor is None and len(break_points) <= 1
                    and _theme_first(_intro)):
                # The theme-first clearing took every candidate (Sailor
                # Moon S01E23's only black was the one right after its
                # theme) — the even split still gives act one first.
                dur = self.content_duration()
                step = dur / desired_segments
                break_points = [
                    {"chapter_start": i * step,
                     "chapter_end": (i + 1) * step,
                     "segment_duration": step}
                    for i in range(desired_segments)
                ]
                self._break_points_synthesized = True
                strict_count = desired_breaks
            if _nat_floor is not None and len(break_points) <= 1:
                # Nothing qualified: play through, pod after the show
                # — same plan shape as the short-content path.
                strict_count = 1
        else:
            # Longer content (sitcom, drama, movie) but no usable
            # detector output. Build a synthetic ``desired_segments``-
            # segment break_points list with even time splits. Pin
            # strict_count to desired_breaks.
            #
            # The synthesized break_points must SURVIVE the safety-
            # block clip below (which is intended for the
            # detector-found-break_points case where reel count limits
            # how many breaks we can place). Flag the synthesis so the
            # safety block leaves us alone; cut_reels_into_base will
            # interleave the segments + whatever reels make_reel_fill
            # produced.
            #
            # Pre-2026-05-14 behavior: set break_points=[], let
            # cut_reels_into_base's "no break_points" fallback even-
            # split based on reel_blocks count. That worked when
            # make_reel_fill always returned strict_count reels, but
            # silently degraded to "1 content + 1 trailing pod" when
            # make_reel_fill came up short — causing ~5-15% of sitcom
            # blocks to air with zero internal breaks.
            if _nat_floor is not None:
                # Natural mode: no detector evidence means NO
                # synthetic mid-show breaks — the whole point is
                # never cutting where nothing proved a seam. Play
                # through with a single segment (same plan shape as
                # short content: [show] + [pod] + [tail fill]) and
                # flag it synthesized so the safety block below
                # leaves it alone.
                # The one exception is a known intro: its end is a
                # proven seam, so the show breaks there and nowhere else.
                strict_count = 1
                dur = self.content_duration()
                if _intro_break is not None:
                    end = _intro_break[1]
                    break_points = [
                        {"chapter_start": 0.0, "chapter_end": end,
                         "segment_duration": end},
                        {"chapter_start": end, "chapter_end": dur,
                         "segment_duration": dur - end,
                         "intro_derived": True},
                    ]
                else:
                    break_points = [{
                        "chapter_start": 0.0,
                        "chapter_end": dur,
                        "segment_duration": dur,
                    }]
                self._break_points_synthesized = True
            else:
                strict_count = desired_breaks
                dur = self.content_duration()
                if _intro_break is not None:
                    # Break #1 at the intro end, the rest evenly across
                    # what follows it.
                    end = _intro_break[1]
                    step = (dur - end) / desired_breaks
                    break_points = [{"chapter_start": 0.0,
                                     "chapter_end": end,
                                     "segment_duration": end}] + [
                        {
                            "chapter_start": end + i * step,
                            "chapter_end": end + (i + 1) * step,
                            "segment_duration": step,
                            **({"intro_derived": True} if i == 0 else {}),
                        }
                        for i in range(desired_breaks)
                    ]
                else:
                    step = dur / desired_segments
                    break_points = [
                        {
                            "chapter_start": i * step,
                            "chapter_end": (i + 1) * step,
                            "segment_duration": step,
                        }
                        for i in range(desired_segments)
                    ]
                self._break_points_synthesized = True

        # "Coming Up Next" dynamic bumper (per-station opt-in). Reserve
        # it as this block's end_bump so the math below consumes end-of-
        # block break time for it and ReelCutter plays it LAST. Hooked
        # here (not in the generator) because every build path funnels
        # through make_plan with `catalog.config` = the station conf —
        # one hook covers v2 generator, stacks, and orphan-repair. Only
        # when the station opted in and nothing already set an end_bump.
        _squeeze_card = None
        try:
            _cfg = getattr(catalog, "config", None) or {}
            _bi = self.break_info if isinstance(self.break_info, dict) else {}
            # An episode inside a STACK (several short episodes in one
            # slot) is not a schedule block: only the stack's last
            # episode carries the card, and the card is the one rendered
            # for the slot itself. Keyed by each episode's own start, the
            # end-of-slot card pointed at a file nothing ever renders (a
            # 12-second hole on Toon TV), while the one card that did
            # render aired mid-stack (review 2026-10-03).
            # A commercial-free station always ends its blocks with the
            # card (2026-12-07): it is what those stations air before a show.
            if (_cfg.get("coming_up_bumper") or _cfg.get("commercial_free")) \
                    and not self.end_bump \
                    and not _bi.get("no_coming_up"):
                from krevon import coming_up_bumper as _cub
                _net = _cfg.get("network_name")
                if _net:
                    _card = {
                        "path": _cub.bumper_rel_path(
                            _net, _bi.get("coming_up_key") or self.start_time),
                        "duration": float(_cub.DEFAULT_DURATION_SECONDS),
                        "media_type": "video",
                        "coming_up": True,
                    }
                    # Squeezed end credits ARE the Coming Up card on
                    # stations that squeeze (2026-10-06): no end
                    # bump after them. Only when this episode will
                    # actually squeeze (its credits are known) — one
                    # without keeps the bumper. The card still opens
                    # the last mid-show break (mid_show_promo).
                    if _cfg.get("squeeze_credits") and _will_squeeze(
                            self.content):
                        _squeeze_card = _card
                    else:
                        self.end_bump = _card
        except Exception:
            pass

        # The bumps that open and close the block take their seconds
        # out of the free time first.
        opening = self.start_bump["duration"] if self.start_bump else 0
        diff -= opening

        # A dynamic "Coming Up Next" end_bump (flagged `coming_up`) is
        # OPTIONAL — drop it if this block has no spare buffer to give
        # it, so we never force the slot into overrun (the diff < -2
        # raise below). Static operator-configured end_bumps are left
        # as-is (they're intentional and the operator sized the slot).
        if (self.end_bump and self.end_bump.get("coming_up")):
            # diff is already net of start_bump above.
            if diff < float(self.end_bump["duration"]) + 2:
                self.end_bump = None
                if isinstance(self.break_info, dict):
                    self.break_info["end_bump"] = None

        diff -= self.end_bump["duration"] if self.end_bump else 0

        # Mid-show promo (per-station opt-in `mid_show_promo`, rides the
        # Coming Up Next bumper — backlog/mid_show_promos.md): the same
        # "Coming Up Next" card also opens the show's LAST mid-show
        # break, the way cable ran "stay tuned for…" before the final
        # act. Its seconds come out of the commercial time up front,
        # like the end bump's, so the slot still sums exactly. Only for
        # shows with 2+ breaks and real commercial room to spare.
        _promo = None
        try:
            _cu = self.end_bump if (self.end_bump and self.end_bump.get(
                "coming_up")) else _squeeze_card
            if (_cu
                    and (getattr(catalog, "config", None) or {}).get(
                        "mid_show_promo")
                    and strict_count and strict_count >= 2
                    and diff >= float(_cu["duration"]) + 60):
                _promo = dict(_cu)
                diff -= float(_promo["duration"])
        except (TypeError, ValueError):
            _promo = None

        # Cleared first, so a refused plan leaves no pods from a
        # previous call behind.
        self.reel_blocks = None
        self.reel_blocks = self._fill_pods(catalog, diff, strict_count)

        short_of_pods = bool(strict_count) and strict_count > len(self.reel_blocks)
        if short_of_pods and not self._break_points_synthesized:
            # The pool gave fewer pods than the show has breaks. Points
            # found in the file are thinned to the pods there are, so no
            # two pieces of the show sit back to back with nothing
            # between them; with no pods at all the show plays through.
            # Invented even splits stay: the pieces then air back to back,
            # which beats one long piece and a single pod at the end.
            # More pods than breaks needs nothing: the rest air after.
            if self.reel_blocks:
                break_points = self.clip_break_points(
                    break_points, len(self.reel_blocks),
                    self.content_duration(),
                    intro_end=_intro,
                    judgments=_all_judgments(self.content.path, break_points))
            else:
                break_points = []

        try:
            break_points = _dialogue_safe(
                break_points, getattr(self.content, "path", None),
                self.content_duration(), intro=_intro)
        except Exception:  # noqa: BLE001 — never block a plan on this
            pass
        # The show's pieces with a pod after each, the bumps at the ends.
        self.plan = ReelCutter.cut_reels_into_base(
            base_clip=self.content, base_offset=0,
            base_duration=self.content_duration(),
            reel_blocks=self.reel_blocks, break_points=break_points,
            break_strategy=self.break_strategy,
            start_bump=self.start_bump, end_bump=self.end_bump)

        if _promo:
            self._insert_promo(_promo)

        # Post-build slot-fill guarantee. content_duration() reports
        # the source file's FULL length, but ReelCutter splits the
        # file at chapter markers and only plays content from
        # chapter_start to chapter_end of each segment. If the chapter
        # detector trimmed off opening credits / closing credits /
        # silent outros, the segments sum to LESS than content_duration
        # and make_reel_fill (which targets a `diff` derived from the
        # full file) under-fills the slot. Result: dead air at the
        # end of the block.
        #
        # Compute the ACTUAL plan duration after ReelCutter returns
        # and pad with BRB / standby_image if anything's missing. No
        # threshold gating — even a 1s gap is real airtime that
        # needs covering.
        try:
            slot_total = self.playback_duration()
            plan_total = sum(
                float(p.duration or 0) for p in self.plan if p
            )
            deficit = slot_total - plan_total
            if deficit > 1:
                tail_path = (
                    catalog.config.get("be_right_back_media")
                    or catalog.config.get("standby_image")
                )
                if tail_path:
                    self.plan.append(BlockPlanEntry(
                        tail_path, 0, deficit,
                        content_type="bump",
                        media_type="image",
                    ))
        except Exception:
            # Defensive: don't let the tail-fill hook break a
            # legitimate plan. Worst case the slot has the gap it
            # would have had without the fix.
            pass


    def _candidate_points(self):
        """(fluid, points, from_chapters): where the show could break.
        A file's own chapters win; without them, the black frames and
        silences the detector found."""
        fluid = FluidBuilder()
        chapters = fluid.get_chapters(self.content.realpath)
        if chapters:
            return fluid, chapters, True
        return fluid, fluid.get_breaks(self.content.realpath), False

    def _fill_pods(self, catalog, free_seconds, pods):
        """The commercial pods (ReelBlocks) for the free seconds, asking
        the catalog for `pods` of them. A show that (nearly) fills its
        slot gets none; one longer than its slot by more than two
        seconds is a scheduling mistake and is refused."""
        if free_seconds < -2:
            raise ValueError(
                f"Schedule logic error: duration requested {self.playback_duration()} "
                f"is less than content {self.content_duration()} "
                f"for show named: {self.content.title}")
        if not free_seconds > 2:
            return []
        return catalog.make_reel_fill(
            self.start_time, free_seconds,
            commercial_dir=self.commercial_override,
            bump_dir=self.bump_override,
            strict_count=pods,
            lookahead=self.lookahead,
            # Era-matched commercials: this show's decade picks the ads.
            content_decade=getattr(self.content, "era_decade", None))

    def _insert_promo(self, promo) -> None:
        """Open the last mid-show break with the promo card; with no
        mid-show break left (the reel fill came up short), open the
        end-of-show pod instead so its reserved seconds still air."""
        path = getattr(self.content, "path", None)
        segs = [i for i, e in enumerate(self.plan)
                if e and e.path == path
                and e.content_type not in ("bump", "commercial")]
        if not segs:
            return
        # The last mid-show BREAK: the last content segment (short of the
        # final one) that is followed by something other than content.
        # When the reel fill came up short two segments can sit back to
        # back, and "after the second-to-last segment" put the card alone
        # between them — a 12-second card interrupting the show with no
        # commercials around it (review 2026-10-03).
        at = segs[-1] + 1
        for i in reversed(segs[:-1]):
            if i + 1 < len(self.plan) and (i + 1) not in segs:
                at = i + 1
                break
        self.plan.insert(at, BlockPlanEntry(
            promo["path"], 0, float(promo["duration"]),
            content_type="bump",
            media_type=promo.get("media_type", "video")))


# LiquidClipBlock removed 2026-05-12 — pre-v1.5 universal-library
# "stitch multiple short clips into one block" notion that was never
# adopted by any prod station. The liquid_blocks DB on prod has
# 8446 LiquidBlock + 2396 LiquidOffAirBlock rows and zero
# LiquidClipBlock rows, confirming nothing depends on this class for
# deserialization. liquid_io.py's deserialize switch had its case
# removed in the same commit.


class LiquidOffAirBlock(LiquidBlock):
    """The hours a station is off the air: its off-air clip, again and
    again, with the sign-off (when there is one) first."""

    def __init__(self, content, start_time, end_time, title=None, break_strategy="standard", break_info=None, sign_off=None):
        super().__init__(content, start_time, end_time, title, break_strategy, break_info)
        self.sign_off = sign_off

    def make_plan(self, catalog):
        self.plan = []
        clock = self.start_time
        clip = self.sign_off or self.content
        while clock < self.end_time:
            seconds = float(clip.duration)
            clock += datetime.timedelta(seconds=seconds)
            if clock > self.end_time:
                # The copy that runs past the end stops at the end.
                seconds -= (clock - self.end_time).total_seconds()
            self.plan.append(BlockPlanEntry(
                clip.path, 0, seconds,
                content_type=clip.content_type, media_type=clip.media_type))
            clip = self.content


class LiquidLoopBlock(LiquidBlock):
    """A loop channel's slot: its clips in order, round and round, until
    the slot is full; the clip that reaches the end is cut there."""

    def make_plan(self, catalog):
        if not self.content:
            raise ValueError("LiquidLoopBlock requires content")
        entries = []
        clock = self.start_time
        for clip in itertools.cycle(self.content):
            finishes = clock + datetime.timedelta(seconds=clip.duration)
            reaches_end = finishes >= self.end_time
            seconds = (self.end_time - clock).total_seconds() if reaches_end else clip.duration
            entries.append(BlockPlanEntry(
                clip.path, 0, seconds,
                content_type=clip.content_type, media_type=clip.media_type))
            if reaches_end:
                break
            clock = finishes
        self.plan = entries


# One shared empty list as the default, as it always was: pods made
# without commercials share it (nothing ever adds to a pod's list).
_NO_COMMERCIALS = []


class ReelBlock:
    """One commercial pod: an optional bump in, the commercials, an
    optional bump out."""

    def __init__(self, start_bump=None, comms=_NO_COMMERCIALS, end_bump=None):
        self.start_bump = start_bump
        self.comms = comms
        self.end_bump = end_bump

    def _parts(self):
        """(clip, content_type) in the order they air."""
        if self.start_bump is not None:
            yield self.start_bump, "bump"
        for clip in self.comms:
            yield clip, "commercial"
        if self.end_bump is not None:
            yield self.end_bump, "bump"

    def __str__(self):
        return "ReelBlock: %s %d" % (self.duration, len(self.comms))

    @property
    def duration(self):
        """Seconds the pod runs, every part added in airing order."""
        return sum(clip.duration for clip, _kind in self._parts())

    def make_plan(self):
        return [BlockPlanEntry(clip.path, 0, clip.duration,
                               content_type=kind, media_type=clip.media_type)
                for clip, kind in self._parts()]
