"""Subtitle timing: every sidecar's lines appear when they're spoken.

The dialogue checks (subtitle_fetch.matches_dialogue, library_health,
subtitle_repair) ask whether a subtitle is THIS episode's — never whether
its timing fits this file. On 2026-10-04 a word-timed comparison of the
library's 6,300 English sidecars found about a third out of step:

  * shifted — every line a few seconds late or early (A-Team S04E07:
    +2.3 s throughout; another cut's leader or a trimmed intro);
  * stretched — timed for another frame rate: 25 fps PAL subtitles on a
    23.976 fps file (slope 0.959) drift 43 s early by minute 17 (Aeon
    Flux S03E01); the reverse (1.043), and 30 vs 29.97 (0.999 / 1.001).

Both are a straight line between subtitle time and speech time, so they
are retimed in place: for each cue, its first four words are found (once,
exactly) in the Whisper word timings; a robust line sub = a*speech + b is
fitted; every timestamp becomes (t - b) / a. The result is measured
again and kept only if it lines up; the original goes to .Trash.

A subtitle whose lines don't sit on one line (another cut with scenes
added or removed) is left as it is and counted. Subtitles Krevon wrote
from a transcript are that transcript's timing and are never touched.

`run()` is the nightly pass (after subtitle_repair); `check_blob()` is
the same test on a download before it's placed (subtitle_fetch).
"""
from __future__ import annotations

import collections
import json
import logging
import os
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger("Krevon.subtitle_sync")

SYNC_OK_S = 1.5      # worst error over the file still counted as in step
FIXED_OK_S = 1.0     # a retimed file must land at least this close
FIT_MIN = 0.7        # share of matched lines on the fitted line to retime
MIN_POINTS = 15      # matched lines needed to judge at all (cartoons with
                     # thin transcripts: 15 still fits at 76-100% on line)
_ON_LINE_S = 2.0     # a matched line this close to the fit is "on" it

_TS = re.compile(rb"(\d{1,2}):(\d\d):(\d\d)([,.])(\d{1,3})")
_CUE = re.compile(rb"(\d{1,2}:\d\d:\d\d[,.]\d{1,3})\s*-->\s*"
                  rb"(\d{1,2}:\d\d:\d\d[,.]\d{1,3})")
_TAGS = re.compile(r"<[^>]+>|\{[^}]*\}")
# Not speech: a speaker label at a line's start ("Carol: …", "MIKE: …",
# "- Dr. Phil: …" — Growing Pains' subtitles name the speaker on every
# line), sound/music tags ("[laughs]", "(door slams)", "♪ … ♪").
_LABEL = re.compile(r"(?m)^[\s\-–]*[A-Z][\w.'’ -]{0,24}:(?=\s)")
_NOISE = re.compile(r"\[[^\]]*\]|\([^)]*\)|[♪♫#]")


def _norm(text: str) -> List[str]:
    return re.findall(r"[a-z']+", text.lower())


def _secs(m) -> float:
    h, mi, s, _sep, ms = m.groups()
    return int(h) * 3600 + int(mi) * 60 + int(s) + int(ms.ljust(3, b"0")) / 1000


def _stamp(t: float, sep: bytes) -> bytes:
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3_600_000)
    mi, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return b"%02d:%02d:%02d%s%03d" % (h, mi, s, sep, ms)


def cues(raw: bytes) -> List[Tuple[float, str]]:
    """(start seconds, text) per cue."""
    out = []
    for blk in re.split(rb"\r?\n\s*\r?\n", raw):
        m = _CUE.search(blk)
        if not m:
            continue
        start = _secs(_TS.match(m.group(1)))
        text = blk[m.end():].decode("utf-8", "replace")
        text = _NOISE.sub(" ", _LABEL.sub(" ", _TAGS.sub(" ", text)))
        out.append((start, text))
    return out


def word_runs(transcript_json: str) -> Optional[Dict[str, List[float]]]:
    """4-word run → the times it starts at, from Whisper word timings.
    None when the transcript has no word timings."""
    try:
        with open(transcript_json) as fh:
            segs = json.load(fh).get("segments") or []
    except (OSError, ValueError, AttributeError):
        return None
    words = [(w, wd["s"]) for s in segs for wd in (s.get("words") or [])
             for w in _norm(wd.get("w") or "")]
    if len(words) < 50:
        return None
    runs: Dict[str, List[float]] = collections.defaultdict(list)
    for i in range(len(words) - 3):
        runs[" ".join(w for w, _ in words[i:i + 4])].append(words[i][1])
    return runs


def _fit(pts: List[Tuple[float, float]]) -> Optional[Tuple[float, float, float]]:
    """Theil-Sen line through (speech, sub) points: (a, b, share on it)."""
    rnd = random.Random(1)
    slopes = []
    for _ in range(800):
        (x1, y1), (x2, y2) = rnd.sample(pts, 2)
        if abs(x2 - x1) > 120:
            slopes.append((y2 - y1) / (x2 - x1))
    if len(slopes) < 20:
        return None
    slopes.sort()
    a = slopes[len(slopes) // 2]
    icpts = sorted(y - a * x for x, y in pts)
    b = icpts[len(icpts) // 2]
    on = sum(1 for x, y in pts if abs(y - (a * x + b)) < _ON_LINE_S)
    return a, b, on / len(pts)


def _points(raw: bytes, runs: Dict[str, List[float]]
            ) -> List[Tuple[float, float]]:
    """(speech time, subtitle time) for every cue whose first four words
    are said exactly once."""
    pts = []
    for t, text in cues(raw):
        w = _norm(text)
        if len(w) >= 4:
            hit = runs.get(" ".join(w[:4]))
            if hit and len(hit) == 1:
                pts.append((hit[0], t))
    return pts


def measure(raw: bytes, runs: Dict[str, List[float]],
            duration: float) -> Dict[str, Any]:
    """How far `raw`'s lines sit from the speech. verdict: in-sync /
    shifted / stretched / off-line (no single line fits) / unmatched /
    junk (a file of empty cues — Farscape S01E01's 2,270 blanks)."""
    cs = cues(raw)
    if not cs or sum(1 for _, x in cs if _norm(x)) < 0.2 * len(cs):
        return {"n": 0, "verdict": "junk"}          # empty / blank cues
    if duration and len(cs) < 30 and cs[-1][0] < 0.2 * duration:
        return {"n": 0, "verdict": "junk"}          # a sliver of the file
    pts = _points(raw, runs)
    out: Dict[str, Any] = {"n": len(pts)}
    if len(pts) < MIN_POINTS:
        # Far longer than the file and matching nothing: another file's
        # subtitle (a 22-min broadcast's on a 9-min Powerpuff segment).
        too_long = duration and cs[-1][0] > 1.5 * duration + 60
        out["verdict"] = "junk" if too_long and len(pts) < 5 else "unmatched"
        return out
    f = _fit(pts)
    if f is None:
        out["verdict"] = "unmatched"
        return out
    a, b, good = f
    worst = max(abs(b), abs((a - 1) * duration + b))
    out.update(a=a, b=b, good=good, worst=worst)
    # In step needs most lines ON the line, not just the line in place:
    # two thirds right and a third 30 s off is not in step. (Every in-
    # step subtitle in the library had >= 84% on it, 2026-10-04.)
    if good < 0.4:
        out["verdict"] = "unmatched"
    elif good < FIT_MIN:
        out["verdict"] = "off-line"
    elif worst <= SYNC_OK_S:
        out["verdict"] = "in-sync"
    else:
        out["verdict"] = ("stretched" if abs(a - 1) * duration > SYNC_OK_S
                          else "shifted")
    return out


def remap(raw: bytes, fn, duration: Optional[float] = None) -> bytes:
    """Every cue's start/end through `fn` (subtitle time → file time).
    With `duration`, a cue that now falls outside the file is dropped — a
    subtitle covering a two- or three-part broadcast, on one part's file,
    keeps just that part's lines (Cheers 'One for the Road' Part 2
    carried all 69 minutes). Cues are put in order and renumbered; their
    text is untouched."""
    nl = b"\r\n" if b"\r\n" in raw else b"\n"
    kept = []
    for blk in re.split(rb"(?:\r?\n)\s*(?:\r?\n)", raw.strip()):
        m = _CUE.search(blk)
        if not m:
            continue
        s0 = _secs(_TS.match(m.group(1)))
        s1 = _secs(_TS.match(m.group(2)))
        t0, t1 = fn(s0), fn(s1)
        if t1 <= t0:          # a step between start and end: keep length
            t1 = t0 + max(0.0, s1 - s0)
        if duration and (t1 <= 0 or t0 >= duration):
            continue
        if t1 <= 0:
            continue
        sep = _TS.match(m.group(1)).group(4)
        line = _stamp(max(0.0, t0), sep) + b" --> " + _stamp(t1, sep)
        kept.append((max(0.0, t0), blk[m.end():].lstrip(b"\r\n").rstrip(),
                     line))
    kept.sort(key=lambda k: k[0])
    return (nl + nl).join(b"%d%s%s%s%s" % (i + 1, nl, line, nl, text) if text
                   else b"%d%s%s" % (i + 1, nl, line)
                   for i, (_t, text, line) in enumerate(kept)) + nl


def retime(raw: bytes, a: float, b: float,
           duration: Optional[float] = None) -> bytes:
    """Every timestamp t → (t - b) / a (a shift and/or frame-rate
    stretch), through remap()."""
    return remap(raw, lambda t: (t - b) / a, duration)


def piecewise(pts: List[Tuple[float, float]]):
    """A subtitle timed for another CUT — scenes removed or added, so the
    offset steps (Daria S02E02: -6.5 s, then -36, -46, -51, -61, -83,
    -117 by the end): subtitle time → file time from the offsets of the
    nearest matched lines. None unless the offsets are locally steady
    (each within 1 s of its neighbours' median) for most lines."""
    import bisect
    if len(pts) < MIN_POINTS:
        return None
    pts = sorted(pts, key=lambda p: p[1])
    offs = [sub - sp for sp, sub in pts]
    keep = []
    for i, o in enumerate(offs):
        win = sorted(offs[max(0, i - 3):i + 4])
        if abs(o - win[len(win) // 2]) < 1.0:
            keep.append((pts[i][1], o))
    if len(keep) < MIN_POINTS or len(keep) < 0.6 * len(pts):
        return None
    xs = [k[0] for k in keep]

    def fn(t: float) -> float:
        j = bisect.bisect_left(xs, t)
        if j <= 0:
            return t - keep[0][1]
        if j >= len(keep):
            return t - keep[-1][1]
        (x0, o0), (x1, o1) = keep[j - 1], keep[j]
        if abs(o1 - o0) < 1.0 and x1 > x0:
            return t - (o0 + (o1 - o0) * (t - x0) / (x1 - x0))
        return t - (o0 if t - x0 <= x1 - t else o1)
    return fn


def check_blob(raw: bytes, runs: Optional[Dict[str, List[float]]],
               duration: Optional[float]) -> Tuple[str, Optional[bytes]]:
    """A subtitle before it's placed: ("ok", raw) in step, ("retimed",
    new bytes), ("bad", None) measurably out of step and not one line,
    ("unknown", raw) when there's nothing to measure against."""
    if not runs or not duration:
        return "unknown", raw
    m = measure(raw, runs, duration)
    if m["verdict"] == "in-sync":
        return "ok", raw
    if m["verdict"] == "junk":
        return "bad", None
    new = fix(raw, runs, duration, m)
    if new is not None:
        return "retimed", new
    return ("unknown", raw) if m["verdict"] == "unmatched" else ("bad", None)


def fix(raw: bytes, runs: Dict[str, List[float]], duration: float,
        m: Optional[Dict[str, Any]] = None) -> Optional[bytes]:
    """The retimed subtitle, or None: a straight shift/stretch first,
    then piecewise (another cut). Kept only if it then measures in step
    within FIXED_OK_S."""
    m = m or measure(raw, runs, duration)
    tries = []
    if m["verdict"] in ("shifted", "stretched"):
        tries.append(retime(raw, m["a"], m["b"], duration))
    if m["verdict"] in ("off-line", "unmatched", "shifted", "stretched"):
        fn = piecewise(_points(raw, runs))
        if fn is not None:
            tries.append(remap(raw, fn, duration))
    for new in tries:
        again = measure(new, runs, duration)
        if again["verdict"] == "in-sync" and again["worst"] <= FIXED_OK_S:
            return new
    return None


def timing_for(realpath: str, lang: Optional[str] = "en"
               ) -> Tuple[Optional[Dict[str, List[float]]], Optional[float]]:
    """The file's word timings + length (None, None when it has no
    word-timed transcript in `lang`)."""
    try:
        from krevon.db_util import connect_db
        from krevon.library_io import LibraryIO
        db = LibraryIO().db_path
        if not os.path.exists(db):
            return None, None
        conn = connect_db(db)
        try:
            row = conn.execute(
                "SELECT json_path, duration_s, language FROM "
                "transcripts_index WHERE path = ? AND status = 'ok'",
                (realpath,)).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None, None
    if not row or not row[0] or (lang and row[2] and row[2] != lang):
        return None, None
    return word_runs(row[0]), row[1]


# ---------------------------------------------------------------------
# The nightly pass
# ---------------------------------------------------------------------

_DDL = ("CREATE TABLE IF NOT EXISTS subtitle_sync ("
        "  path TEXT PRIMARY KEY, size INTEGER, mtime REAL, verdict TEXT,"
        "  a REAL, b REAL, worst REAL, checked_at REAL)")


def _conn():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.execute(_DDL)
    return conn


def _place(sub: str, new: bytes) -> bool:
    """Original → .Trash, retimed copy in its place (never over a file
    that appeared meanwhile)."""
    import tempfile
    from krevon import library_retire as lr
    from krevon.safe_place import move_no_clobber
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(sub),
                               prefix=".krevon-sub-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(new)
        os.chmod(tmp, 0o644)
        dest = lr.trash_path(sub)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        lr.move(sub, dest)
        if move_no_clobber(tmp, sub):
            return True
        # Something took the slot in the moment between: it wins, and
        # the original stays in .Trash.
        return False
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def run(conn=None, apply: bool = True,
        budget_seconds: Optional[float] = None) -> Dict[str, Any]:
    """Measure every English sidecar that has a word-timed transcript
    and changed since it was last measured; retime the ones that are a
    clean shift / stretch. Returns counts (+ the off-line ones)."""
    from krevon.subtitle_repair import _sidecars, _sub_lang
    own = conn is None
    conn = conn or _conn()
    conn.execute(_DDL)
    started = time.time()
    out: Dict[str, Any] = collections.Counter()
    off: List[str] = []
    try:
        ours = {r[0] for r in conn.execute(
            "SELECT path FROM transcript_subtitles")} if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='transcript_subtitles'"
        ).fetchone() else set()
        seen = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT path, size, mtime FROM subtitle_sync")}
        rows = conn.execute(
            "SELECT path, json_path, duration_s FROM transcripts_index "
            "WHERE status = 'ok' AND json_path IS NOT NULL "
            "AND (language IS NULL OR language = 'en')").fetchall()
        for video, jp, dur in rows:
            if budget_seconds and time.time() - started > budget_seconds:
                out["stopped (time budget)"] = 1
                break
            if video in ours:
                continue
            # Forced subtitles carry a few lines on purpose: never judged.
            subs = [s for s in _sidecars(video) if _sub_lang(video, s) == "en"
                    and ".forced." not in s.lower()]
            todo = []
            for s in subs:
                try:
                    st = os.stat(s)
                except OSError:
                    continue
                if seen.get(s) != (st.st_size, st.st_mtime):
                    todo.append((s, st))
            if not todo:
                continue
            runs = word_runs(jp)
            if runs is None:
                out["no word timings"] += len(todo)
                continue
            for s, st in todo:
                with open(s, "rb") as fh:
                    raw = fh.read()
                m = measure(raw, runs, float(dur or 0))
                v = m["verdict"]
                if apply and v in ("shifted", "stretched", "off-line",
                                   "unmatched"):
                    new = fix(raw, runs, float(dur or 0), m)
                    if new is not None and _place(s, new):
                        again = measure(new, runs, float(dur or 0))
                        _log.info("subtitle retimed (%s, worst %.1fs → %.1fs, "
                                  "%d lines matched): %s", v,
                                  m.get("worst") or 0, again["worst"],
                                  m["n"], s)
                        v = "retimed " + v
                        st = os.stat(s)
                        m = again
                    elif v in ("shifted", "stretched"):
                        v = v + " (retime didn't land)"
                if v in ("off-line", "junk") and apply:
                    # Not one shift or stretch and not one cut either, or
                    # a file of empty cues: nothing to retime. To .Trash
                    # and fetched again — a download now has to be in
                    # step, and the transcript's own subtitle always is.
                    from krevon import library_retire as lr
                    from krevon.subtitle_fetch_agent import request_retry
                    dest = lr.trash_path(s)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    lr.move(s, dest)
                    request_retry([video])
                    _log.info("subtitle %s (%s) → .Trash, fetching again: %s",
                              v, f"{m['worst']:.0f}s off" if m.get("worst")
                              else "no lines", s)
                    off.append(s)
                    out[v] += 1
                    conn.execute("DELETE FROM subtitle_sync WHERE path = ?",
                                 (s,))
                    continue
                if v in ("off-line", "junk"):
                    off.append(s)      # measured only (apply=False)
                out[v] += 1
                conn.execute(
                    "INSERT OR REPLACE INTO subtitle_sync VALUES "
                    "(?,?,?,?,?,?,?,?)",
                    (s, st.st_size, st.st_mtime, v, m.get("a"), m.get("b"),
                     m.get("worst"), time.time()))
            conn.commit()
    finally:
        if own:
            conn.close()
    res = dict(out)
    res["off-line"] = off      # the paths (the count is len())
    return res


def out_of_step(conn) -> List[str]:
    """Health: sidecars measured out of step that couldn't be retimed."""
    try:
        return [f"{r[1]:.0f}s off: {r[0]}" for r in conn.execute(
            "SELECT path, worst FROM subtitle_sync WHERE verdict NOT IN "
            "('in-sync', 'unmatched') AND verdict NOT LIKE 'retimed%' "
            "AND worst IS NOT NULL ORDER BY path") if os.path.exists(r[0])]
    except Exception:  # noqa: BLE001 — table not there yet
        return []
