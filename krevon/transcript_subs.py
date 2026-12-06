"""Subtitles written from Krevon's own transcripts — the fallback when
OpenSubtitles has none for an episode (2026-10-01: Caroline in
the City has zero subtitles there, and the cartoons few).

Every transcribed file has word-level timings (faster-whisper), so the
captions are built from words, not whole segments: at most two lines of
~42 characters, at most 6 seconds on screen, a new caption at any pause
in the speech. No speaker names or sound cues — they aren't
wanted. Segments whisper hallucinates over silence ("Thank you." on end
credits) are dropped.

The sidecar is the ordinary `<video>.<lang>.srt` every player already
picks up, and `transcript_subtitles` records that Krevon wrote it, so a
real subtitle from OpenSubtitles can replace it later and the two are
never confused. Records follow the file through renames
(library_io._REALPATH_KEYED).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger("Krevon.transcript_subs")

LINE = 42          # characters per line
MAX_LINES = 2
MAX_SECONDS = 6.0
PAUSE = 0.7        # a gap this long between words starts a new caption
MIN_SECONDS = 1.0  # short captions are held a little (never into the next)

_DDL = ("CREATE TABLE IF NOT EXISTS transcript_subtitles ("
        "  path TEXT PRIMARY KEY, language TEXT, cues INTEGER,"
        "  created_at TEXT)")


RECHECK_DAYS = 30   # how often OpenSubtitles is asked again


def ensure_table(conn) -> None:
    conn.execute(_DDL)
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(transcript_subtitles)")}
    if "os_checked_at" not in cols:
        conn.execute("ALTER TABLE transcript_subtitles ADD COLUMN "
                     "os_checked_at TEXT")
    if "file_size" not in cols:
        # Size of the .srt Krevon wrote: a different file at that name
        # (dropped in by hand, carried by an upload) isn't ours.
        conn.execute("ALTER TABLE transcript_subtitles ADD COLUMN "
                     "file_size INTEGER")


def owns(conn, realpath: str, sub: str) -> bool:
    """Is `sub` (still) the subtitle Krevon wrote for `realpath`? The
    record is keyed by the video, so a real subtitle put in its place
    later used to count as Krevon's — the monthly recheck then deleted
    it (review 2026-10-01). Rows from before sizes were kept trust the
    record."""
    try:
        r = conn.execute("SELECT file_size FROM transcript_subtitles WHERE "
                         "path = ?", (realpath,)).fetchone()
    except sqlite3.OperationalError:
        try:   # an older table without file_size: trust the record
            r = conn.execute("SELECT NULL FROM transcript_subtitles WHERE "
                             "path = ?", (realpath,)).fetchone()
        except sqlite3.OperationalError:
            return False
    if r is None:
        return False
    if r[0] is None:
        return True
    try:
        return os.path.getsize(sub) == int(r[0])
    except OSError:
        return False


def _conn():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    ensure_table(conn)
    return conn


def _words(segments: List[Dict[str, Any]]) -> List[Tuple[float, float, str]]:
    out: List[Tuple[float, float, str]] = []
    last_text = None
    for s in segments:
        text = (s.get("text") or "").strip()
        # Speech over silence that isn't: high no-speech probability on a
        # short line, or the same line again and again.
        if (s.get("no_speech_prob") or 0) > 0.6 and len(text) < 40:
            continue
        if text and text == last_text:
            continue                     # the same line again: once is enough
        last_text = text
        ws = s.get("words") or []
        if ws:
            # Raw tokens keep whisper's own leading space: '30' + '-day'
            # is one word, ' the' + ' horse' two.
            for w in ws:
                t = w.get("w") or ""
                if t.strip():
                    out.append((float(w["s"]), float(w["e"]), t))
        elif text:
            out.append((float(s["start"]), float(s["end"]), " " + text))
    return out


def _fix_case(text: str, sentence_start: bool = True) -> str:
    """'i' -> 'I'; a capital first letter only where a sentence starts
    (a caption that continues one stays lower case)."""
    text = re.sub(r"\bi\b", "I", text)
    text = re.sub(r"\bi'(m|ll|ve|d)\b", lambda m: "I'" + m.group(1), text)
    return text[:1].upper() + text[1:] if sentence_start else text


def _wrap(words: List[str]) -> str:
    lines, cur = [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > LINE:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    return "\n".join(lines)


def cues(segments: List[Dict[str, Any]]) -> List[Tuple[float, float, str]]:
    """(start, end, text) captions from transcript segments."""
    out: List[Tuple[float, float, str]] = []
    cur: List[Tuple[float, float, str]] = []

    def text_of(ws):
        return "".join(x[2] for x in ws).strip()

    def flush():
        if cur:
            # A sentence starts after . ? ! — or after a real pause,
            # since many transcripts carry no punctuation at all.
            starts = (not out or out[-1][2].rstrip()[-1:] in ".?!"
                      or cur[0][0] - out[-1][1] >= 1.5)
            out.append((cur[0][0], cur[-1][1],
                        _fix_case(_wrap(text_of(cur).split()), starts)))
            cur.clear()

    for s, e, w in _words(segments):
        if cur:
            lines = _wrap(text_of(cur + [(s, e, w)]).split()).count("\n") + 1
            if (s - cur[-1][1] >= PAUSE or e - cur[0][0] > MAX_SECONDS
                    or lines > MAX_LINES):
                flush()
        cur.append((s, e, w))
    flush()
    # Hold very short captions long enough to read, never overlapping.
    held = []
    for i, (s, e, t) in enumerate(out):
        nxt = out[i + 1][0] if i + 1 < len(out) else e + MIN_SECONDS
        held.append((s, min(max(e, s + MIN_SECONDS), nxt - 0.01), t))
    return held


def _ts(t: float) -> str:
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def to_srt(captions: List[Tuple[float, float, str]]) -> str:
    return "\n".join(f"{i}\n{_ts(s)} --> {_ts(e)}\n{t}\n"
                     for i, (s, e, t) in enumerate(captions, 1))


def write_for(realpath: str, conn=None) -> Optional[str]:
    """Write `<video>.<lang>.srt` from the file's transcript. Never
    overwrites an existing sidecar. Returns the sidecar path, or None
    (no transcript, unknown language, nothing to caption, or a
    subtitle already there)."""
    from krevon import subtitle_fetch as sf
    own = conn is None
    conn = conn or _conn()
    try:
        ensure_table(conn)
        row = conn.execute(
            "SELECT json_path, language FROM transcripts_index "
            "WHERE path = ? AND status = 'ok'", (realpath,)).fetchone()
        if not row or not row[0]:
            return None
        lang = (row[1] or "").strip().lower()
        if not lang:
            return None
        if sf.has_player_pickable_subtitle(realpath):
            return None
        dest = sf.sidecar_path(realpath, lang)
        if os.path.exists(dest):
            return None
        try:
            with open(row[0]) as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            return None
        segs = d.get("segments", []) if isinstance(d, dict) else d
        caps = cues(segs)
        if len(caps) < 5:
            return None
        import tempfile
        from krevon.safe_place import move_no_clobber
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest),
                                   prefix=os.path.basename(dest) + ".",
                                   suffix=".part")
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(to_srt(caps))
        os.chmod(tmp, 0o644)
        # A real subtitle that arrived while the captions were built
        # (a manual fetch, the operator) wins — never overwritten.
        if not move_no_clobber(tmp, dest):
            os.unlink(tmp)
            return None
        conn.execute("INSERT OR REPLACE INTO transcript_subtitles "
                     "(path, language, cues, created_at, file_size) "
                     "VALUES (?, ?, ?, datetime('now'), ?)",
                     (realpath, lang, len(caps), os.path.getsize(dest)))
        conn.commit()
        _log.info("transcript subtitles: %s (%d captions)",
                  os.path.basename(dest), len(caps))
        return dest
    finally:
        if own:
            conn.close()


def _to_trash(path: str) -> None:
    """Never os.remove next to media: .Trash, like everything else."""
    from krevon import library_retire as lr
    dest = lr.trash_path(path)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    os.rename(path, dest)


def is_generated(conn, realpath: str) -> bool:
    try:
        return conn.execute("SELECT 1 FROM transcript_subtitles WHERE "
                            "path = ?", (realpath,)).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def due_for_recheck(conn, limit: int = 2) -> List[Tuple[str, str]]:
    """(realpath, language) of transcript-written subtitles OpenSubtitles
    hasn't been asked about for RECHECK_DAYS — a real subtitle may have
    been uploaded since."""
    ensure_table(conn)
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT path, language FROM transcript_subtitles WHERE "
        "COALESCE(os_checked_at, created_at) < datetime('now', ?) "
        "ORDER BY COALESCE(os_checked_at, created_at) LIMIT ?",
        (f"-{RECHECK_DAYS} days", int(limit)))]


def recheck(realpath: str, lang: str, fetch) -> str:
    """Ask OpenSubtitles again for a file carrying a transcript-written
    subtitle. `fetch()` runs the normal fetch (it only writes where no
    sidecar exists, so ours steps aside first). A real subtitle that
    passes the dialogue check replaces ours; otherwise ours goes back.
    Returns 'upgraded' | 'kept' | 'gone'."""
    from krevon import subtitle_fetch as sf
    dest = sf.sidecar_path(realpath, lang)
    aside = dest + ".transcript"
    conn = _conn()
    try:
        # A restart between "step ours aside" and "put it back" left the
        # subtitle parked: put it back first, or the next line would
        # take it for gone and forget it was generated (review
        # 2026-10-03).
        if not os.path.exists(dest) and os.path.exists(aside):
            from krevon.safe_place import move_no_clobber as _mv
            _mv(aside, dest)
        if not os.path.exists(dest) or not owns(conn, realpath, dest):
            # Gone, or replaced by a real subtitle: not ours to recheck.
            conn.execute("DELETE FROM transcript_subtitles WHERE path = ?",
                         (realpath,))
            conn.commit()
            return "gone"
        os.replace(dest, aside)
        try:
            res = fetch() or {}
        except Exception:  # noqa: BLE001
            res = {}
        # Was OpenSubtitles actually asked? A quota stop, a login
        # cooldown or a network error is not an answer — ours goes back
        # and the file stays due, instead of "checked" for a month.
        answer = str((res.get("results") or {}).get(lang) or "")
        asked = bool(answer) and not res.get("fatal") \
            and not answer.startswith("error")
        if (res.get("results") or {}).get(lang) == "fetched" \
                and os.path.exists(dest):
            _to_trash(aside)          # ours; the real one replaces it
            conn.execute("DELETE FROM transcript_subtitles WHERE path = ?",
                         (realpath,))
            outcome = "upgraded"
        else:
            from krevon.safe_place import move_no_clobber
            # The fetcher validates before it writes and writes in one
            # step, so a file at `dest` now is a real subtitle that
            # arrived from elsewhere (a manual fetch) — it wins. (This
            # used to delete it as a "half-result".)
            if move_no_clobber(aside, dest):
                if asked:
                    conn.execute("UPDATE transcript_subtitles SET "
                                 "os_checked_at = datetime('now') WHERE "
                                 "path = ?", (realpath,))
                outcome = "kept"
            else:
                _to_trash(aside)      # ours, generated
                conn.execute("DELETE FROM transcript_subtitles WHERE "
                             "path = ?", (realpath,))
                outcome = "upgraded"
        conn.commit()
        return outcome
    finally:
        conn.close()
