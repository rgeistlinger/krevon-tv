"""Where an episode may safely end early: inside its end credits, never
before them.

Overrun ladder step 2 (2026-10-06): an episode that runs past its
slot by less than its credits ends at the credits instead of taking the
next slot — broadcast cut credits short to get back on time. If it errs,
it errs inside the credits, never before them, so no show's ending is
cut off: the credits start alone is not trusted (the OCR reading lands ~5 s early — text appears over the last
shot; Friends' tag scene plays UNDER the credits). The cut is the later
of the credits start and the last spoken word + SPEECH_GUARD_S, from the
Whisper word timings. No transcript, no credits row → no cut. Lyrics in
an end song count as speech unless the neighbouring episodes end on the
same words — then they are the credits song, not the story (_is_song).
"""
from __future__ import annotations

import json
import logging
import re
import time as _time
from typing import Dict, Optional, Tuple

_log = logging.getLogger("Krevon.credits_cut")

SPEECH_GUARD_S = 2.0
MIN_SAVING_S = 3.0        # a cut that saves less isn't worth making
SLIVER_S = 15.0           # episode left after the last pod: rejoin it

CACHE_TTL_S = 3600.0      # OCR / audio passes add credits rows all day
_CACHE: Dict[str, Tuple[float, Optional[float], float]] = {}
_LOCAL = __import__("threading").local()
_DB_PATH: Optional[str] = None


def _db():
    """A read connection kept per thread. These lookups run inside a
    schedule generation pass, thousands of times: no IO class whose
    constructor runs DDL (the 2026-09-24 writer-lock stall), no
    connection churn."""
    global _DB_PATH
    conn = getattr(_LOCAL, "conn", None)
    if conn is None:
        if _DB_PATH is None:
            from krevon.station_manager import StationManager
            _DB_PATH = StationManager().server_conf["db_path"]
        from krevon.db_util import connect_db
        conn = connect_db(_DB_PATH)
        _LOCAL.conn = conn
    return conn


def _segments(conn, realpath: str) -> Optional[list]:
    row = conn.execute(
        "SELECT json_path FROM transcripts_index WHERE path = ? "
        "AND status = 'ok'", (realpath,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        with open(row[0]) as f:
            return json.load(f).get("segments") or []
    except (OSError, ValueError):
        return None


def _seg_end(s: dict) -> float:
    words = s.get("words") or []
    return float(words[-1]["e"]) if words else float(s.get("end") or 0)


def _bigrams(text: str) -> list:
    w = re.findall(r"[a-z0-9']+", (text or "").lower())
    return list(zip(w, w[1:]))


# A credits SONG (2026-10-06: Zelda's "Do the Mario" kept the old
# bumper — its lyrics read as talking, so the squeeze point ran into the
# last seconds): the same words at the end of neighbouring episodes.
# Real dialogue under the credits (Friends' tag scene) differs episode
# to episode and still counts. Whisper's stock phrases over music
# ("Thank you for watching") repeat too, and go the same way.
SONG_LEAD_S = 45.0        # a song may start this long before the credits
                          # (Zelda's starts ~21 s before the measured start)
SONG_MATCH = 0.6          # share of a line's word pairs heard next door
SONG_NEIGHBOURS = 3       # episodes either side to compare with
_TAILS: Dict[str, Tuple[set, float]] = {}


def _tail_bigrams(conn, realpath: str) -> set:
    """Word pairs in the last few minutes of an episode's transcript."""
    hit = _TAILS.get(realpath)
    if hit is not None and _time.monotonic() - hit[1] < CACHE_TTL_S:
        return hit[0]
    segs = _segments(conn, realpath) or []
    last = max((_seg_end(x) for x in segs), default=0.0)
    out = set()
    for x in segs:
        if float(x.get("start") or 0) >= last - 180:
            out.update(_bigrams(x.get("text") or ""))
    _TAILS[realpath] = (out, _time.monotonic())
    return out


def _neighbour_tails(conn, realpath: str) -> list:
    """Tail word pairs of the episodes nearest this one (same show)."""
    try:
        row = conn.execute(
            "SELECT derived_tag FROM library_entries WHERE realpath = ?",
            (realpath,)).fetchone()
        if not row or not row[0]:
            return []
        eps = [r[0] for r in conn.execute(
            "SELECT realpath FROM library_entries WHERE derived_tag = ? "
            "AND category = 'shows' ORDER BY realpath", (row[0],))]
    except Exception:  # noqa: BLE001 — no library here: no comparison
        return []
    if realpath not in eps:
        return []
    i = eps.index(realpath)
    near = eps[max(0, i - SONG_NEIGHBOURS):i] + eps[i + 1:i + 1 + SONG_NEIGHBOURS]
    return [t for t in (_tail_bigrams(conn, p) for p in near) if t]


def _is_song(text: str, tails: list) -> bool:
    pairs = _bigrams(text)
    if not pairs or not tails:
        return False
    best = max(sum(1 for b in pairs if b in t) for t in tails)
    return best / len(pairs) >= SONG_MATCH


LINE_GAP_S = 1.5          # a pause this long between words starts a new line


def _lines(segs: list) -> list:
    """(start, end, text) per spoken run: a Whisper segment split
    wherever its words pause LINE_GAP_S or more. House S01E05 had one
    segment from Wilson's goodnight at 41:45 to the "That's some bad
    hat, Harry" logo at 43:57 — judged whole, the logo hid inside a
    segment that started before the credits."""
    out = []
    for x in segs:
        words = x.get("words") or []
        if not words:
            out.append((float(x.get("start") or 0), _seg_end(x),
                        x.get("text") or ""))
            continue
        run = [words[0]]
        for w in words[1:]:
            if float(w["s"]) - float(run[-1]["e"]) >= LINE_GAP_S:
                out.append((float(run[0]["s"]), float(run[-1]["e"]),
                            "".join(r.get("w", "") for r in run)))
                run = []
            run.append(w)
        out.append((float(run[0]["s"]), float(run[-1]["e"]),
                    "".join(r.get("w", "") for r in run)))
    return out


def _last_speech_end(conn, realpath: str,
                     credits_start: Optional[float] = None,
                     duration: Optional[float] = None) -> Optional[float]:
    """End of the last spoken word — not counting a credits song or a
    sign-off every episode ends on (lines from SONG_LEAD_S before the
    credits that neighbouring episodes share)."""
    segs = _segments(conn, realpath)
    if segs is None:
        return None
    tails = (_neighbour_tails(conn, realpath)
             if credits_start is not None else [])
    file_end = max((_seg_end(x) for x in segs), default=0.0)
    if duration:
        file_end = float(duration)
    end = 0.0
    for start, stop, text in _lines(segs):
        if tails and start >= credits_start - SONG_LEAD_S \
                and _is_song(text, tails):
            continue
        if _is_vanity(start, stop, text, credits_start, file_end) \
                and start - end >= VANITY_SILENCE_S:
            continue
        end = max(end, stop)
    return end


# A production company's logo at the very end ("That's some bad hat,
# Harry", Archer's "Georgia.", Sunny's garbled sign-off — House S01E05
# showed only a black screen with credits and outro music): a short
# line, after the credits start, ending in the file's last seconds, after
# a stretch with no talking.
VANITY_TAIL_S = 12.0
VANITY_MAX_WORDS = 8
VANITY_MAX_S = 4.0        # a logo's voice is a second or two
# … after this much silence: a logo follows the credits music; a tag
# scene's last line follows its other lines (Friends S01E10's "Oh, my
# gosh" came 3 s after the line before — that ending stays unsqueezed).
VANITY_SILENCE_S = 15.0


def _is_vanity(start: float, stop: float, text: str,
               credits_start: Optional[float], file_end: float) -> bool:
    if credits_start is None or not file_end or start < credits_start:
        return False
    words = re.findall(r"[A-Za-z0-9']+", text or "")
    return (stop >= file_end - VANITY_TAIL_S
            and stop - start <= VANITY_MAX_S
            and 0 < len(words) <= VANITY_MAX_WORDS)


def safe_cut(realpath: str, duration: float, conn=None) -> Optional[float]:
    """Seconds into the file where the episode may end, or None."""
    if not realpath or not duration:
        return None
    hit = _CACHE.get(realpath)
    if hit is not None and abs(hit[0] - float(duration)) < 0.5 \
            and _time.monotonic() - hit[2] < CACHE_TTL_S:
        return hit[1]
    if conn is None:
        conn = _db()
    try:
        row = conn.execute(
            "SELECT start_s FROM media_segments WHERE path = ? "
            "AND segment_type = 'credits'", (realpath,)).fetchone()
        cut: Optional[float] = None
        if row and row[0] is not None:
            speech = _last_speech_end(conn, realpath, float(row[0]), duration)
            if speech is not None:
                cut = max(float(row[0]), speech + SPEECH_GUARD_S)
                if cut > float(duration) - MIN_SAVING_S:
                    cut = None
    except Exception as e:  # noqa: BLE001
        _log.info("credits_cut: %s: %s", realpath, e)
        cut = None
    _CACHE[realpath] = (float(duration), cut, _time.monotonic())
    return cut


SQUEEZE_MIN_S = 8.0       # shorter credits than this aren't squeezed
_SQUEEZE: Dict[str, Tuple[Optional[float], float]] = {}


def squeeze_point(realpath: str, duration: float,
                  conn=None) -> Optional[float]:
    """Seconds into the file where the end credits may be squeezed
    (players' cable-style credits box): the credits start, or the end
    of the last line spoken in them — a credits song and a logo voice
    don't count — with at least SQUEEZE_MIN_S of credits left. None
    otherwise, and None without a transcript (unknown).

    Credits with talking in them play out full screen: the squeeze
    goes on the first commercial after the episode instead
    (with_credits_at). 2026-10-06: a commercial carrying the squeeze
    could replace the earlier treatment of shows like Friends — no
    ending ever shrinks."""
    hit = _SQUEEZE.get(realpath)
    if hit is not None and _time.monotonic() - hit[1] < CACHE_TTL_S:
        return hit[0]
    if conn is None:
        conn = _db()
    pt: Optional[float] = None
    try:
        row = conn.execute(
            "SELECT start_s FROM media_segments WHERE path = ? "
            "AND segment_type = 'credits'", (realpath,)).fetchone()
        if row and row[0] is not None:
            speech = _last_speech_end(conn, realpath, float(row[0]), duration)
            if speech is not None:
                pt = max(float(row[0]), speech + SPEECH_GUARD_S)
                if float(duration) - pt < SQUEEZE_MIN_S:
                    pt = None
    except Exception as e:  # noqa: BLE001
        _log.info("credits_cut: squeeze %s: %s", realpath, e)
        pt = None
    _SQUEEZE[realpath] = (pt, _time.monotonic())
    return pt


_FEATURE_TYPES = (None, "feature", "carryover")


def _is_feature(e: dict) -> bool:
    return e.get("content_type") in _FEATURE_TYPES and bool(e.get("path"))


def with_credits_at(entries: list, conn=None,
                    squeeze_station: bool = False) -> list:
    """Stamp `credits_at` (file seconds) where each episode's squeeze
    starts. Entries are plan dicts; paths are library-relative or
    absolute.

      * credits a squeeze may run over (squeeze_point): on the feature /
        carryover entry holding that point;
      * otherwise, on a squeeze station (`squeeze_station`): the first
        commercial after the episode, `credits_at` = its own start —
        the players squeeze the commercial with the Coming Up Next
        panel around it. An episode with no commercial after it takes
        one from its last break (moved to just after it — the block's
        length is unchanged). 2026-10-06: every block gets its
        squeeze, no ending shrinks, no bumpers."""
    if conn is None:
        conn = _db()
    try:
        info: Dict[str, Optional[Tuple[str, float]]] = {}
        out = []
        for e in entries:
            if _is_feature(e):
                p = e["path"]
                if p not in info:
                    row = conn.execute(
                        "SELECT realpath, duration FROM library_entries "
                        "WHERE path = ? OR realpath = ? LIMIT 1",
                        (p, p)).fetchone()
                    info[p] = (row[0], float(row[1] or 0)) \
                        if row and row[0] else None
                hit = info[p]
                pt = squeeze_point(hit[0], hit[1], conn) if hit else None
                skip = float(e.get("skip") or 0)
                if pt is not None and skip <= pt < skip + float(
                        e.get("duration") or 0):
                    e = {**e, "credits_at": round(pt, 2)}
                elif "credits_at" in e:
                    e = {k: v for k, v in e.items() if k != "credits_at"}
            elif "credits_at" in e:
                e = {k: v for k, v in e.items() if k != "credits_at"}
            out.append(e)
        if squeeze_station:
            out = squeeze_on_commercials(out)
        return out
    except Exception as ex:  # noqa: BLE001
        _log.info("credits_cut: credits_at: %s", ex)
        return entries


def squeeze_on_commercials(entries: list) -> list:
    """For each episode in the plan whose credits carry no squeeze,
    stamp the first commercial after it (moving one there from the
    episode's last break when none follows). See with_credits_at."""
    out = list(entries)
    order = []
    for i, e in enumerate(out):
        if _is_feature(e) and e["path"] not in order:
            order.append(e["path"])
    for path in order:
        segs = [i for i, e in enumerate(out)
                if _is_feature(e) and e["path"] == path]
        if not segs or any("credits_at" in out[i] for i in segs):
            continue
        li = segs[-1]
        # the first commercial in the run right after the episode
        ad = None
        j = li + 1
        while j < len(out) and not _is_feature(out[j]):
            if out[j].get("content_type") == "commercial":
                ad = j
                break
            j += 1
        if ad is None:
            # none follows: a commercial from the episode's latest break
            # that has more than one (no break vanishes) plays right
            # after it instead — the last one of that break
            pods: list = []
            for k in range(segs[0], li):
                if out[k].get("content_type") == "commercial":
                    if pods and pods[-1][-1] == k - 1:
                        pods[-1].append(k)
                    else:
                        pods.append([k])
            if pods:
                pick = next((pd for pd in reversed(pods) if len(pd) > 1),
                            pods[-1])
                moved = out.pop(pick[-1])
                li -= 1
            else:
                # no break inside it either (a run-long tail opening the
                # next block, straight into the next show): the first
                # commercial later in the block plays right after it
                later: list = []
                for k in range(li + 1, len(out)):
                    if out[k].get("content_type") == "commercial":
                        if later and later[-1][-1] == k - 1:
                            later[-1].append(k)
                        else:
                            later.append([k])
                if not later:
                    continue
                pick = next((pd for pd in later if len(pd) > 1), later[0])
                moved = out.pop(pick[-1] if len(pick) > 1 else pick[0])
            out.insert(li + 1, moved)
            ad = li + 1
        out[ad] = {**out[ad],
                   "credits_at": round(float(out[ad].get("skip") or 0), 2)}
    return out


def trimmed_plan(entries: list, realpath: str, cut: float) -> list:
    """A plan (list of entry dicts) with the feature `realpath` stopped
    at `cut` seconds into the file: segments starting at or past the cut
    are dropped, the one straddling it is shortened. Everything else —
    commercials, bumps — is untouched."""
    out = []
    for e in entries:
        if e.get("path") == realpath and e.get("content_type") in (
                None, "feature"):
            skip = float(e.get("skip") or 0)
            dur = float(e.get("duration") or 0)
            if skip >= cut:
                continue
            if skip + dur > cut:
                e = dict(e)
                e["duration"] = round(cut - skip, 3)
        out.append(e)
    # A break the picker set at the final seam (the story's end is a
    # natural seam) can leave a few seconds of episode stranded after
    # the pod once the credits go: rejoin a sliver to the segment it
    # was cut from and let the pod close the block instead.
    feats = [i for i, e in enumerate(out) if e.get("path") == realpath
             and e.get("content_type") in (None, "feature")]
    if len(feats) >= 2:
        last, prev = feats[-1], feats[-2]
        tail, head = out[last], out[prev]
        if (float(tail["duration"]) < SLIVER_S and last != prev + 1
                and abs(float(head["skip"]) + float(head["duration"])
                        - float(tail["skip"])) < 0.5):
            head = dict(head)
            head["duration"] = round(float(head["duration"])
                                     + float(tail["duration"]), 3)
            out[prev] = head
            del out[last]
    return out
