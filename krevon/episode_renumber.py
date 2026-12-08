"""Renumber episode files on disk to their true episode numbers.

2026-09-29, the golden rule: files get renumbered and fixed on disk,
so that resetting Krevon and importing the media fresh gives the same
result. A fresh import matches
metadata by the SxxEyy in the filename, so a file whose number isn't
its real episode (Brimstone's scrambled S1, a shifted season) can only
be right after a reset if the NAME is right. Pins and .nfo files are
the safety net; this makes them unnecessary.

A move is proposed only for a VERIFIED identity (the caller supplies
the mapping, built from content-verify verdicts or a human check), and
only when every target number in the season is unique — two files
claiming one episode (a two-parter ripped as halves) needs a naming
decision, not a guess, and is reported instead.

Renames go through temporary names so swaps can't overwrite. Every
per-file record follows (library_io.migrate_path_keyed_rows), sidecars
move with the video, sequences are re-sorted with each cursor kept on
the same next episode, upcoming block plans and guide titles follow,
pins that the new number makes redundant are dropped, and every move
is appended to the rename log.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from typing import Any, Dict, List, Optional

_log = logging.getLogger("Krevon.episode_renumber")

_PENDING = "renumber-pending:"
_JOURNAL_DIR = "runtime"


# ---- Crash safety (wide review 2026-10-01, L3) ----------------------
# A renumber renames every file twice (to a temporary name, then to its
# final name) and commits the database last. A failed rename or a crash
# in between used to leave videos under '.renumber-…' names the scanner
# skips — episodes gone from the library with the records still on the
# old names. Now a journal is written before the first rename; any
# failure puts every file back; the database commit records the
# journal's id in the same transaction, so a restart knows whether to
# finish the renames (committed) or undo them (not).

def _journal_path(jid: str) -> str:
    return os.path.join(_JOURNAL_DIR, f"renumber_journal_{jid}.json")


def _write_journal(jid: str, staged_plan: list) -> None:
    import tempfile
    os.makedirs(_JOURNAL_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=_JOURNAL_DIR, prefix=".journal-")
    with os.fdopen(fd, "w", newline="\n") as fh:
        json.dump({"id": jid, "moves": staged_plan}, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, _journal_path(jid))


def _drop_journal(jid: str) -> None:
    try:
        os.remove(_journal_path(jid))
    except FileNotFoundError:
        pass


def _undo_renames(staged_plan: list) -> List[str]:
    """Every file back to its original name. Two steps, like the move
    itself: a swap's final names are other files' original names."""
    stuck = []
    for d, pairs in staged_plan:
        for orig, tmp, final in pairs:
            o, t, f = (os.path.join(d, x) for x in (orig, tmp, final))
            if not os.path.lexists(o) and not os.path.lexists(t) \
                    and os.path.lexists(f):
                try:
                    os.rename(f, t)
                except OSError as e:
                    stuck.append(f"{f}: {e}")
    for d, pairs in staged_plan:
        for orig, tmp, _final in pairs:
            o, t = os.path.join(d, orig), os.path.join(d, tmp)
            if os.path.lexists(t) and not os.path.lexists(o):
                try:
                    os.rename(t, o)
                except OSError as e:
                    stuck.append(f"{t}: {e}")
    return stuck


def _finish_renames(staged_plan: list) -> List[str]:
    stuck = []
    for d, pairs in staged_plan:
        for _orig, tmp, final in pairs:
            t, f = os.path.join(d, tmp), os.path.join(d, final)
            if os.path.lexists(t) and not os.path.lexists(f):
                try:
                    os.rename(t, f)
                except OSError as e:
                    stuck.append(f"{t}: {e}")
    return stuck


def _committed(conn, jid: str) -> bool:
    try:
        return conn.execute("SELECT 1 FROM renumber_commits WHERE id = ?",
                            (jid,)).fetchone() is not None
    except Exception:  # noqa: BLE001 — table not created yet
        return False


def recover_interrupted() -> List[Dict[str, Any]]:
    """Startup: settle any renumber a crash cut off — finish its renames
    when its database change committed, else put every file back."""
    import glob
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    out = []
    for jp in sorted(glob.glob(os.path.join(_JOURNAL_DIR,
                                            "renumber_journal_*.json"))):
        try:
            with open(jp) as fh:
                j = json.load(fh)
            jid, staged_plan = j["id"], j["moves"]
        except (OSError, ValueError, KeyError) as e:
            _log.warning("episode_renumber: unreadable journal %s: %s", jp, e)
            continue
        with connect_db(LibraryIO().db_path) as conn:
            done = _committed(conn, jid)
        stuck = (_finish_renames if done else _undo_renames)(staged_plan)
        if stuck:
            _log.warning("episode_renumber: interrupted renumber %s could not "
                         "be %s: %s", jid, "finished" if done else "undone",
                         "; ".join(stuck))
            out.append({"id": jid, "committed": done, "stuck": stuck})
            continue
        _drop_journal(jid)
        _log.warning("episode_renumber: an interrupted renumber was %s "
                     "(%d file group(s))", "finished" if done else "undone",
                     len(staged_plan))
        out.append({"id": jid, "committed": done, "stuck": []})
    return out


def _locked_seasons(conn) -> set:
    """(show, season) pairs the operator keeps in their own numbering —
    a season-level exception to 'match TMDB' (Buffy S3: 'Earshot' stays
    E18, story order, though TMDB lists it E22 in broadcast order). The
    files' metadata is pinned to the right TMDB episodes instead.

    Read-only (release review 2026-11-28): no table yet means nothing is
    locked. Health checks and page loads ask this, and creating the
    table here made them wait for the write lock a schedule build or a
    scan was holding."""
    try:
        return {(r[0], int(r[1])) for r in conn.execute(
            "SELECT derived_tag, season_number FROM renumber_locks")}
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
        return set()


_LOCKS_DDL = (
    "CREATE TABLE IF NOT EXISTS renumber_locks ("
    "  derived_tag TEXT NOT NULL, season_number INTEGER NOT NULL,"
    "  reason TEXT, locked_at TEXT,"
    "  PRIMARY KEY (derived_tag, season_number))")
_COMMITS_DDL = ("CREATE TABLE IF NOT EXISTS renumber_commits "
                "(id TEXT PRIMARY KEY, committed_at TIMESTAMP)")


def ensure_tables(conn) -> None:
    """Create renumber_locks and renumber_commits when missing: at start
    (krevon/db_schema.py) and before either is written."""
    conn.execute(_LOCKS_DDL)
    conn.execute(_COMMITS_DDL)


def _multi_series_tags(conn) -> set:
    """Shows whose folder holds more than one TMDB series (Josie_Pussycats:
    the 1970 original and 1972's 'in Outer Space', both S01E01..). Their
    numbers repeat by design and every renumber path here assumes one
    series per show, so they're never renumbered automatically."""
    return {r[0] for r in conn.execute(
        "SELECT derived_tag FROM library_entries WHERE category='shows' "
        "AND tmdb_show_id IS NOT NULL GROUP BY derived_tag "
        "HAVING COUNT(DISTINCT tmdb_show_id) > 1")}


def _is_locked(show_tag: str, season: Optional[int] = None) -> bool:
    from krevon.content_verify import _conn
    conn = _conn()
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='episode_match_modes'").fetchone() \
                and conn.execute("SELECT 1 FROM episode_match_modes WHERE derived_tag=? "
                                 "AND mode='filename'", (show_tag,)).fetchone():
            return True
        if show_tag in _multi_series_tags(conn):
            return True
        return season is not None and (show_tag, int(season)) in _locked_seasons(conn)
    finally:
        conn.close()


def pin_locked_titles(show_tag: Optional[str] = None) -> int:
    """Keep the DESCRIPTION right under the operator's own numbering: in
    a filename-locked show or locked season, a titled file whose title
    names a different TMDB episode of its season (part-aware: 'A
    Benihana Christmas Part 2' at E11 is TMDB E10) is pinned to it, so
    its overview/air date/still are that episode's. Titles and numbers
    stay as the operator named them. Returns pins added or changed."""
    from krevon.content_verify import _conn, _season_episodes
    from krevon.episode_pins import pin
    conn = _conn()
    n = 0
    try:
        locked = {r[0] for r in conn.execute(
            "SELECT derived_tag FROM episode_match_modes WHERE mode='filename'")} \
            if conn.execute("SELECT 1 FROM sqlite_master WHERE "
                            "name='episode_match_modes'").fetchone() else set()
        season_locks = _locked_seasons(conn)
        pins = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT path, tmdb_season, tmdb_episode FROM episode_pins")} \
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='episode_pins'").fetchone() else {}
        rows = conn.execute(
            "SELECT realpath, derived_tag, season_number, episode_number, tmdb_show_id "
            "FROM library_entries WHERE category='shows' AND tmdb_show_id IS NOT NULL "
            "AND season_number > 0 AND episode_number IS NOT NULL"
            + (" AND derived_tag=?" if show_tag else ""),
            (show_tag,) if show_tag else ()).fetchall()
        cache: Dict[tuple, list] = {}
        for rp, tag, sn, en, sid in rows:
            if tag not in locked and (tag, int(sn)) not in season_locks:
                continue
            if not _filename_tail(rp):
                continue
            key = (int(sid), int(sn))
            if key not in cache:
                cache[key] = _season_episodes(conn, *key) or []
            cands = _pick_part(rp, [e for e in cache[key]
                                    if embedded_title_confirms(rp, e["name"])])
            if len(cands) != 1:
                continue
            ep = int(cands[0]["episode"])
            if ep == int(en) and rp not in pins:
                continue
            if pins.get(rp) != (int(sn), ep):
                pin(rp, int(sn), ep, "title", conn=conn)
                n += 1
        conn.commit()
    finally:
        conn.close()
    return n


def lock_season(show_tag: str, season: int, reason: str) -> None:
    from krevon.content_verify import _conn
    conn = _conn()
    try:
        conn.execute(_LOCKS_DDL)
        conn.execute(
            "INSERT OR REPLACE INTO renumber_locks VALUES (?,?,?,?)",
            (show_tag, int(season), reason,
             __import__("datetime").datetime.now(
                 __import__("datetime").timezone.utc).isoformat(timespec="seconds")))
        conn.commit()
    finally:
        conn.close()
_PART_TAIL = re.compile(r"[\s,_\-]*\(?\b(?:part|pt\.?)\s*(\d+|one|two|three)\)?\s*$",
                        re.IGNORECASE)
_PART_WORDS = {"one": 1, "two": 2, "three": 3}
_SE = re.compile(r"([Ss])(\d{1,2})([ ._\-]?)([Ee])(\d{2,3})")
# "Season 01 Episode 03" (optionally "Episode 01 & 02") — some rips name files this way.
_SEASON_EP = re.compile(
    r"(Season )(\d{1,2})( Episode )(\d{2,3})(?:\s*&\s*\d{2,3})?",
    re.IGNORECASE)


def _new_name(basename: str, season: int, episode: int,
              title: Optional[str], sub: Optional[int] = None) -> Optional[str]:
    """Same prefix and separator style, new SxxEyy, title suffix set to
    the episode's title (whatever followed the token is replaced)."""
    from krevon.episode_rename import _safe_title
    stem, ext = os.path.splitext(basename)
    m = _SE.search(stem)
    if m:
        token = (f"{m.group(1)}{season:02d}{m.group(3)}{m.group(4)}"
                 f"{episode:0{max(2, len(m.group(5)))}d}")
    else:
        m = _SEASON_EP.search(stem)
        if not m:
            return None
        token = (f"{m.group(1)}{season:02d}{m.group(3)}"
                 f"{episode:0{max(2, len(m.group(4)))}d}")
    if sub:
        # "S10E25.1" / "S10E25.2": two real episodes TMDB lists under one
        # number, kept in air order when names sort. Parses as E25.
        token += f".{sub}"
    name = stem[:m.start()] + token
    if title:
        name += " - " + _safe_title(title)
    return name + ext


_RELEASE_TAG = re.compile(
    r"\s*[\(\[][^\)\]]*\b(?:\d{3,4}p|x26[45]|h\.?26[45]|hevc|dvd(?:rip)?|blu-?ray|"
    r"bdrip|web(?:-?dl|rip)?|hdtv|aac|ac3|10bit)\b[^\)\]]*[\)\]]\s*$", re.IGNORECASE)


def _filename_tail(realpath: str) -> str:
    """The episode title written after SxxEyy in the filename ('' when
    the file is title-less). Trailing release tags ('(480p DVD x265
    Celdra)', '[1080p WEB-DL]') are not part of the title."""
    stem = os.path.splitext(os.path.basename(realpath))[0]
    m = _SE.search(stem) or _SEASON_EP.search(stem)
    tail = stem[m.end():] if m else ""
    while _RELEASE_TAG.search(tail):
        tail = _RELEASE_TAG.sub("", tail)
    tail = re.sub(r"^[\s._\-]+", "", tail)
    tail = re.sub(r"^\d{1,2}\s*-\s*", "", tail)   # ".1 - Title" sub-number
    # Rips mark split halves in the name ("Class of Beverly Hills Part 2").
    return _PART_TAIL.sub("", tail)


def _file_part(realpath: str) -> Optional[int]:
    """The part number a rip wrote after the title ('Manchester Part 2',
    'The Ultimate Doom Pt 3'), or None."""
    stem = os.path.splitext(os.path.basename(realpath))[0]
    m = _SE.search(stem) or _SEASON_EP.search(stem)
    tail = stem[m.end():] if m else ""
    while _RELEASE_TAG.search(tail):
        tail = _RELEASE_TAG.sub("", tail)
    pm = _PART_TAIL.search(tail)
    if not pm:
        # A bare '(1)'/'(2)' after the title: 'Graduation Day (1)'.
        bare = re.search(r"\(\s*([1-3])\s*\)\s*$", tail)
        return int(bare.group(1)) if bare else None
    v = pm.group(1).lower()
    return int(v) if v.isdigit() else _PART_WORDS.get(v)


def embedded_title_confirms(realpath: str, tmdb_title: str,
                            exact: bool = False) -> bool:
    """True when the title already written in the filename is the target
    episode's title — the ripper's own label, independent evidence.
    exact: no fuzzy matching (punctuation/case/articles still ignored)."""
    tail = _filename_tail(realpath)
    if not tail:
        return False
    return _title_side(tail, tmdb_title, exact=exact) is not None


def _title_side(tail: str, tmdb_title: str, exact: bool = False) -> Optional[str]:
    """Which TMDB title (or which half of a merged 'A / B' title) the
    filename's title names, or None. Tolerant of what rips do to
    titles: dropped part markers ('Homefront (1)'), '&' for 'and',
    trailing rip tags ('Flash Pop (NTP)'), punctuation and small
    spelling drift ('80's Night' / "'80s Night") — but only at 90%+."""
    from krevon.episode_title_match import normalize, score_titles

    def norm(t: str) -> str:
        t = re.sub(r"\s*\((?:part\s*)?\d+\)\s*$", "", t or "",
                   flags=re.IGNORECASE)
        t = re.sub(r"\bbbq\b", "barbecue", t, flags=re.IGNORECASE)
        t = re.sub(r"^\s*(the|a|an)\s+", "", t, flags=re.IGNORECASE)
        return normalize(t.replace("&", " and "))
    tail_n = norm(re.sub(r"\s*\([A-Za-z]{2,5}\)\s*$", "", tail))
    sides = [tmdb_title] + [s.strip() for s in tmdb_title.split(" / ")
                            if " / " in tmdb_title]
    # A multi-part story TMDB titles 'The Ultimate Doom: Brainwash', rips
    # title 'The Ultimate Doom Pt 1' — the series name before the colon.
    if ": " in tmdb_title:
        sides.append(tmdb_title.split(": ", 1)[0])
    for side in sides:
        sn = norm(side)
        if sn and (sn == tail_n or (not exact and score_titles(tail_n, sn) >= 0.9)):
            return side
    return None


def _file_number(realpath: str) -> Optional[int]:
    from krevon.metadata.episode_parser import parse_episode_info
    p = parse_episode_info(realpath)
    return p.episode if p else None


def plan(show_tag: str, season: int, identity: Dict[str, int],
         allow_parts: bool = False) -> Dict[str, Any]:
    """identity: {realpath: true_episode_number} for the season's
    verified files. Returns moves plus anything blocking them.

    allow_parts: several VERIFIED files claiming one episode are split
    halves of it (TVDB-style rips of what TMDB lists once) — they share
    the episode number and take '(Part N)' in file order instead of
    blocking. Any unverified file in the clash still blocks."""
    from krevon.content_verify import _conn
    conn = _conn()
    try:
        rows = {r["realpath"]: dict(r) for r in conn.execute(
            "SELECT realpath, episode_number, episode_title, tmdb_show_id "
            "FROM library_entries WHERE derived_tag = ? "
            "AND season_number = ? AND category = 'shows'",
            (show_tag, season))}
        # Names come from the TARGET episode's TMDB title, never the
        # stored one — stored titles are exactly what may be wrong
        # (one season was number-matched one episode off).
        from krevon.content_verify import _season_episodes
        sid = next((r["tmdb_show_id"] for r in rows.values()
                    if r["tmdb_show_id"]), None)
        tmdb = {int(e["episode"]): e for e in (
            _season_episodes(conn, int(sid), season) or [])} if sid else {}
    finally:
        conn.close()
    # 2026-09-30: parts are never combined under one number. When
    # TMDB lists a multi-part story once ('A Benihana Christmas'), each
    # part keeps its own episode number (E10, E11) and every later
    # episode counts the extra parts (Back from Vacation = E12, TMDB
    # E11). TMDB's number decides only WHICH episode a file is; pins
    # carry the description (see apply / ensure_split_pins).
    groups: Dict[int, List[str]] = {}
    for rp, ep in identity.items():
        groups.setdefault(int(ep), []).append(rp)
    parts: Dict[str, int] = {}
    number: Dict[str, int] = {}
    extra = 0
    for ep in sorted(groups):
        ps = sorted(groups[ep], key=lambda x: (_file_number(x) or 0, x))
        if len(ps) > 1 and not allow_parts:
            ps = ps[:1]   # can't split without allow_parts — clash below
        for k, rp in enumerate(ps, start=1):
            number[rp] = ep + extra + (k - 1)
            if len(ps) > 1:
                parts[rp] = k
        extra += len(ps) - 1
    targets: Dict[int, List[str]] = {}
    for rp, n in number.items():
        targets.setdefault(n, []).append(rp)
    for ep, ps in groups.items():
        for rp in ps:
            if rp not in number:
                targets.setdefault(ep, []).append(rp)
    # Files not being identified keep their numbers (as named on disk)
    # and block those slots.
    for rp, r in rows.items():
        if rp not in identity:
            n = _file_number(rp) or r["episode_number"]
            if n is not None:
                targets.setdefault(int(n), []).append(rp)
    clashes = {n: [os.path.basename(p) for p in ps]
               for n, ps in targets.items() if len(ps) > 1}
    moves = []
    for rp, ep in sorted(identity.items(), key=lambda kv: (kv[1], number.get(kv[0], 0))):
        r = rows.get(rp)
        if not r or rp not in number:
            continue
        n = number[rp]
        target = tmdb.get(int(ep))
        part = parts.get(rp)
        # Leave correctly named files alone — the operator's naming style
        # is theirs — unless the name lacks the title or the part marker.
        if not part and _file_number(rp) == n and target \
                and embedded_title_confirms(rp, target["name"]):
            continue
        title = target["name"] if target else r["episode_title"]
        if part:
            # TMDB merged two real episodes ("Family Tree / What's in a
            # Name?"): each file takes its own half's title; otherwise
            # the part marker.
            side = None
            if " / " in title:
                side = _title_side(_filename_tail(rp), title)
            if side and side != title:
                title = side
            else:
                title = f"{_part_base(title)} (Part {part})"
            if _file_number(rp) == n and embedded_title_confirms(rp, title):
                continue
        new = _new_name(os.path.basename(rp), season, n, title)
        if new and new != os.path.basename(rp):
            moves.append({"old": rp, "new": os.path.join(
                os.path.dirname(rp), new), "episode": n, "tmdb_episode": int(ep),
                "tmdb": target, "part": part, "title": title})
    return {"moves": moves, "clashes": clashes, "parts": len(parts),
            "numbers": {rp: (number[rp], int(identity[rp])) for rp in number}}


def _resort_sequences(conn, changed: Dict[str, str]) -> int:
    """Re-sort every sequence holding a renamed file into broadcast order
    (krevon/episode_order.py), keeping current_index on the same next-up
    file."""
    # Only live sequences: deleted ones can leave entries behind
    # (3,422 across 33 dead sequences on 2026-09-29).
    seq_ids = {r[0] for r in conn.execute(
        "SELECT DISTINCT se.named_sequence_id FROM sequence_entries se "
        "JOIN named_sequence ns ON ns.id = se.named_sequence_id "
        f"WHERE se.fpath IN ({','.join('?' * len(changed))})",
        list(changed.values()))}
    return resort_sequence_ids(conn, seq_ids)


def resort_sequence_ids(conn, seq_ids) -> int:
    """Put each sequence's entries in broadcast order, keeping
    current_index on the same next-up file. Also used by the incoming
    queue after it adds an episode."""
    for sid in seq_ids:
        entries = [r[0] for r in conn.execute(
            "SELECT fpath FROM sequence_entries WHERE named_sequence_id=? "
            "ORDER BY sequence_index", (sid,))]
        cur = conn.execute("SELECT current_index FROM named_sequence "
                           "WHERE id=?", (sid,)).fetchone()[0]
        next_up = entries[cur] if 0 <= cur < len(entries) else None
        # The same broadcast order sequences are built in (specials
        # slotted where they aired); files the library doesn't know go
        # last, by path.
        from krevon.episode_order import broadcast_order
        known = {r[0]: {"realpath": r[0], "season_number": r[1],
                        "episode_number": r[2], "episode_air_date": r[3],
                        "tmdb_show_id": r[4]}
                 for r in conn.execute(
                     "SELECT realpath, season_number, episode_number, "
                     "episode_air_date, tmdb_show_id FROM library_entries "
                     f"WHERE realpath IN "
                     f"({','.join('?' * len(entries))})", entries)} if entries else {}
        from krevon.episode_order import keep_start
        ordered = keep_start(entries, [
            r["realpath"] for r in broadcast_order(list(known.values()))]) \
            + sorted(fp for fp in entries if fp not in known)
        conn.execute("DELETE FROM sequence_entries WHERE named_sequence_id=?",
                     (sid,))
        for i, fp in enumerate(ordered):
            conn.execute("INSERT INTO sequence_entries (fpath, "
                         "sequence_index, named_sequence_id) VALUES (?,?,?)",
                         (fp, i, sid))
        if next_up is not None:
            conn.execute("UPDATE named_sequence SET current_index=? "
                         "WHERE id=?", (ordered.index(next_up), sid))
    return len(seq_ids)


def apply(show_tag: str, season: int, identity: Dict[str, int],
          allow_parts: bool = False) -> Dict[str, Any]:
    from krevon.db_util import connect_db
    from krevon.episode_rename import _log_rename, _sidecars
    from krevon.library_io import (LibraryIO, migrate_path_keyed_rows,
                                   moved_relpath)
    # The operator's numbering is theirs: a filename-locked show (The
    # Office: Peacock's numbering, 'A Benihana Christmas' as E10 and E11)
    # or a locked season is never renamed, by any path.
    if _is_locked(show_tag, season):
        return {"renumbered": 0, "clashes": {}, "locked": True}
    p = plan(show_tag, season, identity, allow_parts=allow_parts)
    if p["clashes"]:
        return {"renumbered": 0, "clashes": p["clashes"]}
    moves = p["moves"]
    if not moves:
        ensure_split_pins(season, p.get("numbers") or {})
        return {"renumbered": 0, "clashes": {}}
    for m in moves:
        if os.path.exists(m["new"]) and m["new"] not in {
                x["old"] for x in moves}:
            return {"renumbered": 0,
                    "error": f"target exists: {os.path.basename(m['new'])}"}
    import time as _time
    jid = f"{os.getpid()}-{int(_time.time() * 1000)}"
    staged = []
    staged_plan = []        # the journal: [dir, [[orig, tmp, final], …]]
    for i, m in enumerate(moves):
        d = os.path.dirname(m["old"])
        old_stem = os.path.splitext(os.path.basename(m["old"]))[0]
        new_stem = os.path.splitext(os.path.basename(m["new"]))[0]
        tmp_stem = f".renumber-{jid}-{i}"
        files = [os.path.basename(m["old"])] + [
            os.path.basename(s) for s in _sidecars(m["old"])]
        pairs = [(f, tmp_stem + f[len(old_stem):]) for f in files]
        staged.append((m, d, old_stem, pairs))
        staged_plan.append([d, [[f, t, new_stem + f[len(old_stem):]]
                                for f, t in pairs]])
    # Every name this renumber will create must be free — temp names,
    # and final names (sidecars too: a subtitle already sitting at a
    # target name was overwritten) unless another file in this batch
    # is moving out of it (review 2026-10-01).
    leaving = {os.path.join(d, orig) for d, pairs in staged_plan
               for orig, _t, _f in pairs}
    for d, pairs in staged_plan:
        for _orig, tmp, final in pairs:
            for name in (tmp, final):
                path = os.path.join(d, name)
                if os.path.lexists(path) and path not in leaving:
                    return {"renumbered": 0,
                            "error": f"target exists: {name}"}
    _write_journal(jid, staged_plan)
    # Phase 1: everything (video + sidecars) to a temporary name.
    try:
        for _m, d, _old_stem, pairs in staged:
            for a, b in pairs:
                os.rename(os.path.join(d, a), os.path.join(d, b))
    except OSError:
        stuck = _undo_renames(staged_plan)
        if not stuck:
            _drop_journal(jid)
        raise
    # Phase 2: temporary names to final names.
    conn = connect_db(LibraryIO().db_path)
    changed: Dict[str, str] = {}
    relinked = []
    rename_log = []     # written once the move has committed
    try:
        for m, d, old_stem, pairs in staged:
            new_stem = os.path.splitext(os.path.basename(m["new"]))[0]
            sidecar_pairs = []
            for orig, tmp in pairs:
                final = new_stem + orig[len(old_stem):]
                os.rename(os.path.join(d, tmp), os.path.join(d, final))
                if orig != os.path.basename(m["old"]):
                    sidecar_pairs.append(orig)
            row = conn.execute("SELECT path FROM library_entries "
                               "WHERE realpath=?", (m["old"],)).fetchone()
            old_rel = row[0] if row else None
            new_rel = moved_relpath(m["old"], m["new"], old_rel)
            cur = conn.cursor()
            # Park on a placeholder first: another file in this batch
            # may still hold this realpath (UNIQUE).
            cur.execute("UPDATE library_entries SET realpath=?, "
                        "path=COALESCE(?, path), episode_number=?, "
                        "updated_at=CURRENT_TIMESTAMP, "
                        "last_seen_at=CURRENT_TIMESTAMP WHERE realpath=?",
                        (_PENDING + m["new"], new_rel, m["episode"],
                         m["old"]))
            t = m.get("tmdb")
            if t:
                # The file now IS this episode: its metadata follows
                # (hand-edited rows keep theirs).
                still = t.get("still_path")
                # `title` too: the enricher keeps it = the episode name,
                # and a renumber that left it behind made 421 rows name
                # ANOTHER episode of their season (2026-10-06).
                cur.execute(
                    "UPDATE library_entries SET episode_title=?, title=?, "
                    "episode_overview=?, episode_air_date=?, "
                    "episode_still_path=COALESCE(?, episode_still_path) "
                    "WHERE realpath=? "
                    "AND COALESCE(metadata_source, '') != 'manual'",
                    (m["title"] if m.get("part") else t["name"],
                     m["title"] if m.get("part") else t["name"],
                     t.get("overview") or None,
                     t.get("air_date") or None,
                     f"https://image.tmdb.org/t/p/w300{still}"
                     if still else None, _PENDING + m["new"]))
                if m.get("part"):
                    # Only the .nfo can carry "(Part N)" through a fresh
                    # import — both halves number-match the same episode.
                    cur.execute("UPDATE library_entries SET "
                                "metadata_source='manual' WHERE realpath=?",
                                (_PENDING + m["new"],))
            migrate_path_keyed_rows(cur, m["old"], _PENDING + m["new"],
                                    old_rel, _PENDING + (new_rel or ""))
            changed[m["old"]] = m["new"]
            relinked.append({"old_realpath": m["old"],
                             "new_realpath": m["new"],
                             "old_path": old_rel, "new_path": new_rel})
            rename_log.append((m["old"], m["new"], sidecar_pairs,
                               new_stem, old_stem))
        cur = conn.cursor()
        for old, new in changed.items():
            rel = next(r["new_path"] for r in relinked
                       if r["old_realpath"] == old)
            cur.execute("UPDATE library_entries SET realpath=?, "
                        "last_seen_at=CURRENT_TIMESTAMP "
                        "WHERE realpath=?", (new, _PENDING + new))
            migrate_path_keyed_rows(cur, _PENDING + new, new,
                                    _PENDING + (rel or ""), rel)
        # Pins whose episode now equals the file number are redundant.
        try:
            cur.execute(
                "DELETE FROM episode_pins WHERE path IN (SELECT realpath "
                "FROM library_entries WHERE derived_tag=? AND "
                "season_number=?) AND tmdb_season=? AND tmdb_episode = ("
                "SELECT episode_number FROM library_entries "
                "WHERE realpath = episode_pins.path)",
                (show_tag, season, season))
        except Exception:  # noqa: BLE001 — no pins table
            pass
        # The journal's id commits WITH the move: a restart reads it to
        # know whether to finish the renames or undo them.
        cur.execute(_COMMITS_DDL)
        cur.execute("INSERT INTO renumber_commits VALUES (?, "
                    "CURRENT_TIMESTAMP)", (jid,))
        conn.commit()
    except BaseException:
        conn.rollback()
        stuck = _undo_renames(staged_plan)
        if stuck:
            _log.warning("episode_renumber: %s failed and %d file(s) could "
                         "not be put back (journal %s kept): %s", show_tag,
                         len(stuck), jid, "; ".join(stuck))
        else:
            _drop_journal(jid)
        raise
    finally:
        conn.close()
    _drop_journal(jid)
    for entry in rename_log:
        _log_rename(*entry)
    # After the commit and on its own: the files have already moved, so
    # nothing past this point may roll back the records that follow them.
    # Split numbering: pin every file whose number isn't its TMDB episode
    # (keyed by its NEW path) before _finish writes the .nfo files.
    moved = {m["old"]: m["new"] for m in moves}
    ensure_split_pins(season, {moved.get(rp, rp): v
                               for rp, v in (p.get("numbers") or {}).items()})
    return _finish(show_tag, changed, relinked)


def _finish(show_tag: str, changed: Dict[str, str],
            relinked: List[Dict[str, Any]]) -> Dict[str, Any]:
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    seqs = 0
    conn = connect_db(LibraryIO().db_path)
    try:
        seqs = _resort_sequences(conn, changed)
        conn.commit()
    except Exception as e:  # noqa: BLE001
        _log.warning("episode_renumber: sequence re-sort failed: %s", e)
    finally:
        conn.close()
    try:
        from krevon.library_post_scan import rebuild_plans_for_relinked_paths
        rebuild_plans_for_relinked_paths(relinked)
    except Exception as e:  # noqa: BLE001
        _log.warning("episode_renumber: plan rewrite failed: %s", e)
    from krevon.block_titles import refresh_future_titles
    from krevon.episode_nfo import nfo_path, read_nfo, sync
    refresh_future_titles()
    sync(show_tag=show_tag)
    # A Krevon .nfo on a file that's no longer curated (its pin was the
    # only reason) would keep the OLD episode number for Kodi/Jellyfin;
    # the filename is the truth now, so it goes.
    conn = connect_db(LibraryIO().db_path)
    try:
        for new in changed.values():
            n = read_nfo(new)
            if not (n and n["ours"]):
                continue
            curated = conn.execute(
                "SELECT metadata_source = 'manual' OR EXISTS (SELECT 1 FROM "
                "episode_pins WHERE path = ?) FROM library_entries "
                "WHERE realpath = ?", (new, new)).fetchone()
            if curated and not curated[0]:
                os.remove(nfo_path(new))
        conn.executemany(
            "UPDATE content_verify SET episode = (SELECT episode_number "
            "FROM library_entries WHERE realpath = ?) WHERE path = ?",
            [(v, v) for v in changed.values()])
        conn.commit()
    finally:
        conn.close()
    _log.info("episode_renumber: %s — %d file(s), %d sequence(s)",
              show_tag, len(changed), seqs)
    return {"renumbered": len(changed), "sequences": seqs,
            "files": [os.path.basename(v) for v in changed.values()]}


def _part_base(title: str) -> str:
    return re.sub(r"\s*\((?:part\s*)?\d+\)\s*$", "", title or "",
                  flags=re.IGNORECASE).strip()


def name_two_parter(show_tag: str, season: int, episode: int) -> Dict[str, Any]:
    """A single file holding both halves of a TMDB two-parter (E and
    E+1) gets the standard multi-episode name 'SxxEyy-Eyy+1 - Title' —
    what Kodi, Plex and Jellyfin read — and a combined title/overview
    marked hand-curated so its .nfo carries it through a fresh import
    (Krevon's parser reads the file as episode E alone)."""
    from krevon.content_verify import _conn, _season_episodes
    from krevon.db_util import connect_db
    from krevon.episode_rename import _log_rename, _safe_title, _sidecars
    from krevon.library_io import (LibraryIO, migrate_path_keyed_rows,
                                   moved_relpath)
    if _is_locked(show_tag, season):
        return {"error": "locked: the operator's numbering"}
    conn = _conn()
    try:
        r = conn.execute(
            "SELECT realpath, path, tmdb_show_id FROM library_entries "
            "WHERE derived_tag=? AND season_number=? AND episode_number=?",
            (show_tag, season, episode)).fetchone()
        if not r:
            return {"error": "no such episode"}
        if conn.execute(
                "SELECT 1 FROM library_entries WHERE derived_tag=? AND "
                "season_number=? AND episode_number=?",
                (show_tag, season, episode + 1)).fetchone():
            return {"error": f"E{episode + 1:02d} exists as its own file"}
        eps = {int(e["episode"]): e for e in
               _season_episodes(conn, int(r["tmdb_show_id"]), season) or []}
    finally:
        conn.close()
    a, b = eps.get(episode), eps.get(episode + 1)
    if not a or not b or _part_base(a["name"]) != _part_base(b["name"]):
        return {"error": "TMDB doesn't list these as two parts of one story"}
    base = _part_base(a["name"])
    old = r["realpath"]
    stem, ext = os.path.splitext(os.path.basename(old))
    m = _SE.search(stem)
    if not m:
        return {"error": "no SxxEyy token in the filename"}
    token = f"{m.group(0)}-{m.group(4)}{episode + 1:02d}"
    new_stem = f"{stem[:m.start()]}{token} - {_safe_title(base)}"
    new = os.path.join(os.path.dirname(old), new_stem + ext)
    if os.path.exists(new):
        return {"error": "target exists"}
    old_stem = stem
    d = os.path.dirname(old)
    # A sidecar whose new name is taken stays where it is (a rename
    # would replace that file on Linux and macOS).
    sidecars = [os.path.basename(s) for s in _sidecars(old)
                if not os.path.lexists(os.path.join(
                    d, new_stem + os.path.basename(s)[len(old_stem):]))]
    renamed = []
    try:
        os.rename(old, new)
        renamed.append((old, new))
        for sc in sidecars:
            src = os.path.join(d, sc)
            dst = os.path.join(d, new_stem + sc[len(old_stem):])
            os.rename(src, dst)
            renamed.append((src, dst))
        overview = " ".join(x for x in (
            f"Part 1: {a['overview']}" if a.get("overview") else "",
            f"Part 2: {b['overview']}" if b.get("overview") else "") if x)
        old_rel = r["path"]
        # Stored in the "/" form whichever separator the server uses.
        new_rel = moved_relpath(old, new, old_rel)
        db = connect_db(LibraryIO().db_path)
        try:
            cur = db.cursor()
            cur.execute(
                "UPDATE library_entries SET realpath=?, path=COALESCE(?, path), "
                "episode_title=?, episode_overview=?, episode_air_date=?, "
                "metadata_source='manual', updated_at=CURRENT_TIMESTAMP, "
                "last_seen_at=CURRENT_TIMESTAMP WHERE realpath=?",
                (new, new_rel, f"{base} (Parts 1 & 2)", overview or None,
                 a.get("air_date") or None, old))
            migrate_path_keyed_rows(cur, old, new, old_rel, new_rel)
            db.commit()
        finally:
            db.close()
    except BaseException:
        # Files back under the names the library still has.
        for src, dst in reversed(renamed):
            try:
                os.rename(dst, src)
            except OSError as e:
                _log.warning("name_two_parter: %s not put back: %s", dst, e)
        raise
    _log_rename(old, new, sidecars, new_stem, old_stem)
    _finish(show_tag, {old: new}, [{"old_realpath": old, "new_realpath": new,
                                    "old_path": old_rel, "new_path": new_rel}])
    return {"renamed": os.path.basename(new), "title": f"{base} (Parts 1 & 2)"}


def season_identity(conn, show_tag: str, season: int,
                    tmdb_show_id: int) -> Dict[str, Any]:
    """Each file's VERIFIED true episode: its own filename title (a
    unique match in the TMDB season, including one half of a merged
    'A / B' title), else a definite content-verify verdict, else a pin
    made from content or a title match. Unverifiable files are listed,
    not guessed."""
    from krevon.content_verify import _season_episodes
    from krevon.episode_rename import _definite
    eps = _season_episodes(conn, int(tmdb_show_id), season) or []
    pins = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT p.path, p.tmdb_episode, p.source FROM episode_pins p "
        "JOIN library_entries le ON le.realpath = p.path "
        "WHERE le.derived_tag=? AND le.season_number=? AND p.tmdb_season=?",
        (show_tag, season, season))}
    ident: Dict[str, int] = {}
    unverified: List[str] = []
    for rp, en in conn.execute(
            "SELECT realpath, episode_number FROM library_entries "
            "WHERE derived_tag=? AND season_number=? AND category='shows'",
            (show_tag, season)).fetchall():
        by_title = [int(e["episode"]) for e in eps
                    if embedded_title_confirms(rp, e["name"])]
        if len(by_title) > 1:
            # 'Manchester Part 2' matches both 'Manchester (1)' and '(2)';
            # the part number decides — TMDB's own '(N)', else the Nth of
            # a consecutive run ('The Ultimate Doom: …' E5-E7, 'Pt 3').
            part = _file_part(rp)
            names = {int(e["episode"]): e["name"] for e in eps}
            if part:
                exact = [n for n in by_title if re.search(
                    rf"\(\s*(?:part\s*)?{part}\s*\)\s*$", names[n], re.IGNORECASE)]
                run = sorted(by_title)
                if len(exact) == 1:
                    by_title = exact
                elif run == list(range(run[0], run[0] + len(run))) \
                        and part <= len(run):
                    by_title = [run[part - 1]]
        cv = conn.execute(
            "SELECT verdict, claimed_score, evidence FROM content_verify "
            "WHERE path=?", (rp,)).fetchone()
        tgt, src = pins.get(rp, (en, None))
        if cv and cv[0] == "confirmed":
            # The operator checked it: the file is what it's labeled.
            ident[rp] = int(tgt)
        elif cv and cv[0] == "mismatch":
            # The dialogue contradicts the file's claimed identity — a
            # ripper can swap titles as easily as numbers (AbFab S1).
            # Never move it automatically; it's flagged for review.
            unverified.append(rp)
        elif len(by_title) == 1:
            ident[rp] = by_title[0]
        elif cv and cv[0] == "aligned" and _definite(cv[1] or 0, cv[2]):
            ident[rp] = int(tgt)
        elif src in ("content", "title"):
            ident[rp] = int(tgt)
        else:
            unverified.append(rp)
    return {"identity": ident, "unverified": unverified}


def pair_parts(conn, show_tag: str, season: int,
               si: Dict[str, Any]) -> Dict[str, Any]:
    """Part 1 of a two-parter TMDB lists once. A verified file marked as
    part 2 ('An Old-Fashioned Wedding (2)') maps to TMDB episode N; the
    file numbered right before it is part 1 when its own dialogue's best
    match is also N (Cheers S10E25: 3 of the episode's names, but short
    of a 'definite' lead on its own)."""
    out, why = {}, {}
    files = {}
    for (rp,) in conn.execute(
            "SELECT realpath FROM library_entries WHERE derived_tag=? AND "
            "season_number=? AND category='shows'", (show_tag, season)):
        n = _file_number(rp)
        if n is not None:
            files[n] = rp
    for g, ep in si["identity"].items():
        stem = os.path.splitext(os.path.basename(g))[0]
        marked2 = _file_part(g) == 2 or re.search(r"\(\s*2\s*\)\s*$", stem)
        n = _file_number(g)
        f = files.get(n - 1) if marked2 and n else None
        if not f or f in si["identity"]:
            continue
        cv = conn.execute("SELECT best_episode, best_score FROM content_verify "
                          "WHERE path=?", (f,)).fetchone()
        if cv and cv[0] == ep and (cv[1] or 0) >= 2:
            out[f] = int(ep)
            why[f] = f"part 1 of '{os.path.basename(g)}' — its dialogue matches the same episode"
    return {"identity": out, "why": why}


def infer_sequence(conn, show_tag: str, season: int, tmdb_show_id: int,
                   si: Dict[str, Any]) -> Dict[str, Any]:
    """Verify files the dialogue alone couldn't pin down, from the season's
    SHAPE. A TMDB merge or split shifts every later file by the same
    offset (Friends S6: TMDB lists both 'Could Have Been' halves as E15,
    so files E17-E24 are each one ahead). Definitely-identified files
    anchor that step pattern; a file between two anchors with the same
    offset takes it, unless its own dialogue (2+ names) points elsewhere;
    a file at the step takes its own best guess if that fits one side.

    Guards: only title-less files are inferred, and only when the shift
    MOVES them (offset 0 means no claim is written); the anchors'
    offsets must form ONE monotone step pattern
    (else nothing is inferred); a definite content mismatch anchors only
    on a title-less file (a ripper's title contradicted by the dialogue
    stays flag-only — AbFab S1) and only when another anchor shares its
    offset; nothing before the first anchor is inferred, and after the
    last only when the remaining files fill TMDB's remaining episodes
    one-for-one; targets must exist in TMDB's season. Placements repeat
    until nothing changes (a placed file anchors its neighbours).
    Returns {"identity": {path: ep}, "why": {path: reason}}."""
    from krevon.content_verify import _season_episodes
    from krevon.episode_rename import DEFINITE_LEAD, DEFINITE_NAMES
    tmdb_eps = {int(e["episode"]) for e in
                (_season_episodes(conn, int(tmdb_show_id), season) or [])}
    files = {}
    for rp, en in conn.execute(
            "SELECT realpath, episode_number FROM library_entries "
            "WHERE derived_tag=? AND season_number=? AND category='shows'",
            (show_tag, season)).fetchall():
        n = _file_number(rp) or en
        if n is not None:
            files[rp] = int(n)
    cv = {}
    for rp in files:
        r = conn.execute(
            "SELECT verdict, claimed_score, best_episode, best_score, evidence "
            "FROM content_verify WHERE path=?", (rp,)).fetchone()
        if r:
            cv[rp] = r
    anchors: Dict[str, int] = {rp: int(ep) - files[rp]
                               for rp, ep in si["identity"].items() if rp in files}
    for rp, r in cv.items():
        if rp in anchors or r[0] != "mismatch" or _filename_tail(rp):
            continue
        try:
            ru = json.loads(r[4] or "{}").get("runner_up") or []
        except ValueError:
            ru = []
        top = max([int(sc) for _, sc in ru] + [int(r[1] or 0)])
        if (r[3] or 0) >= DEFINITE_NAMES and (r[3] or 0) - top >= DEFINITE_LEAD \
                and r[2] is not None:
            anchors[rp] = int(r[2]) - files[rp]
    # A mismatch anchor needs another anchor with the same offset.
    offs = [anchors[rp] for rp in anchors]
    anchors = {rp: d for rp, d in anchors.items()
               if rp in si["identity"] or offs.count(d) >= 2}
    seq = sorted((files[rp], d, rp) for rp, d in anchors.items())
    if len(seq) < 2:
        return {"identity": {}, "why": {}}
    ds = [d for _, d, _ in seq]
    monotone = all(a >= b for a, b in zip(ds, ds[1:])) or \
        all(a <= b for a, b in zip(ds, ds[1:]))
    if not monotone:
        return {"identity": {}, "why": {}}
    out, why = {}, {}
    for rp, d in anchors.items():
        if rp not in si["identity"]:
            out[rp] = files[rp] + d
            why[rp] = "definite dialogue match, same shift as its neighbours"
    # Repeat until nothing changes: a file placed by its own evidence at
    # the step (DuckTales E55-E56) anchors the files after it (E57-E59).
    placed: Dict[str, int] = {}          # includes offset-0 placements
    changed = True
    while changed:
        changed = False
        seq = sorted([(files[rp], d, rp) for rp, d in anchors.items()]
                     + [(files[rp], d, rp) for rp, d in placed.items()])
        for rp, n in files.items():
            # A titled file carries its own claim (verified by
            # season_identity when it matches TMDB) — never re-identify it
            # from structure.
            if rp in anchors or rp in placed or _filename_tail(rp):
                continue
            before = [x for x in seq if x[0] < n]
            after = [x for x in seq if x[0] > n]
            if not before or not after:
                continue
            da, db = before[-1][1], after[0][1]
            r = cv.get(rp)
            own = int(r[2]) if r and r[2] is not None and (r[3] or 0) >= 2 else None
            if da == db:
                tgt = n + da
                if own is not None and own != tgt:
                    continue   # its own dialogue says otherwise
                reason = f"between files shifted by {da:+d}"
            elif own is not None and own in (n + da, n + db):
                tgt, reason = own, "its dialogue fits the shift point"
            else:
                continue
            if tgt not in tmdb_eps:
                continue
            placed[rp] = tgt - n
            changed = True
            # Only files the shift actually MOVES: one staying at its own
            # number doesn't block anything, and writing a title into it
            # would claim more than the structure proves.
            if tgt != n:
                out[rp] = tgt
                why[rp] = reason
    # The season's tail: after the last anchor (shifted by d), when the
    # remaining title-less files fill TMDB's remaining episodes exactly,
    # one for one (DuckTales: 2 files left, E65 and E66 left), they take
    # them — unless a file's own dialogue says otherwise.
    seq = sorted([(files[rp], d) for rp, d in anchors.items()]
                 + [(files[rp], d) for rp, d in placed.items()])
    # Also when the season isn't shifted but a trailing file is numbered
    # past TMDB's last episode (The A-Team S04E23; TMDB ends at 22).
    top = max(tmdb_eps) if tmdb_eps else 0
    if seq and (seq[-1][1] != 0 or any(n > top for n in files.values())):
        last_n, d = seq[-1]
        trailing = sorted((n, rp) for rp, n in files.items() if n > last_n)
        remaining = sorted(e for e in tmdb_eps if e > last_n + d)
        if trailing and len(trailing) == len(remaining) \
                and remaining == list(range(last_n + d + 1, last_n + d + 1 + len(remaining))) \
                and not any(_filename_tail(rp) for _, rp in trailing):
            ok = True
            for (n, rp), tgt in zip(trailing, remaining):
                r = cv.get(rp)
                own = int(r[2]) if r and r[2] is not None and (r[3] or 0) >= 2 else None
                if own is not None and own != tgt:
                    ok = False
            if ok:
                for (n, rp), tgt in zip(trailing, remaining):
                    out[rp] = tgt
                    why[rp] = (f"season tail: the last {len(trailing)} files fill "
                               f"TMDB's last {len(remaining)} episodes exactly")
    return {"identity": out, "why": why}


def _pick_part(rp: str, cands: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Narrow several title matches by the rip's part number: TMDB's own
    '(N)', else the Nth of a consecutive run."""
    part = _file_part(rp)
    if len(cands) < 2 or not part:
        return cands
    exact = [e for e in cands if re.search(
        rf"\(\s*(?:part\s*)?{part}\s*\)\s*$", e["name"], re.IGNORECASE)]
    if len(exact) == 1:
        return exact
    run = sorted(cands, key=lambda e: int(e["episode"]))
    nums = [int(e["episode"]) for e in run]
    if nums == list(range(nums[0], nums[0] + len(nums))) and part <= len(run):
        return [run[part - 1]]
    return cands


def specials_fix(apply_changes: bool = False,
                 show_tag: Optional[str] = None) -> List[Dict[str, Any]]:
    """File episodes TMDB lists as SPECIALS (season 0) the TMDB way.

    A rip often numbers a special into a regular season (Archer S03E01-03
    'Heart of Archness', which TMDB files as S00E03-05; West Wing S03E01
    'Isaac and Ishmael'). The file matches nothing in its season, keeps
    its number, and blocks the renumber the rest of the season needs.

    A titled file whose title matches NO episode of its own season is
    moved to S00Exx (same folder, so it stays with its season on disk)
    when its title matches exactly one TMDB special — or, for a title
    that says 'special', when exactly one TMDB special aired between its
    title-verified neighbours. Sequences play specials where they aired
    (krevon/episode_order.py), so nothing moves in playback."""
    from krevon.content_verify import _conn, _season_episodes
    conn = _conn()
    out: List[Dict[str, Any]] = []
    try:
        # Filename-locked shows keep the operator's order (Firefly's DVD
        # order puts its unaired episodes in season 1).
        locked = {r[0] for r in conn.execute(
            "SELECT derived_tag FROM episode_match_modes WHERE mode='filename'")} \
            if conn.execute("SELECT 1 FROM sqlite_master WHERE "
                            "name='episode_match_modes'").fetchone() else set()
        locked |= _multi_series_tags(conn)
        seasons = conn.execute(
            "SELECT DISTINCT derived_tag, season_number, MAX(tmdb_show_id) "
            "FROM library_entries WHERE category='shows' AND season_number > 0 "
            "AND tmdb_show_id IS NOT NULL" + (" AND derived_tag=?" if show_tag else "")
            + " GROUP BY derived_tag, season_number",
            (show_tag,) if show_tag else ()).fetchall()
        s00_cache: Dict[int, List[Dict[str, Any]]] = {}
        season_locks = _locked_seasons(conn)
        for tag, sn, sid in seasons:
            if tag in locked or (tag, int(sn)) in season_locks:
                continue
            sid = int(sid)
            if sid not in s00_cache:
                s00_cache[sid] = _season_episodes(conn, sid, 0) or []
            s00 = s00_cache[sid]
            if not s00:
                continue
            eps = _season_episodes(conn, sid, int(sn)) or []
            files = conn.execute(
                "SELECT realpath FROM library_entries WHERE derived_tag=? AND "
                "season_number=? AND category='shows'", (tag, sn)).fetchall()
            ident = None
            for (rp,) in files:
                tail = _filename_tail(rp)
                if not tail or any(embedded_title_confirms(rp, e["name"]) for e in eps):
                    continue
                # 'Portlandia: The Brunch Special' — a show-name prefix.
                bare = re.split(r"[:_]\s+", tail, maxsplit=1)[-1]
                # Exact titles only: 'The Debate (West Coast)' is not the
                # special 'The Debate (East Coast)'.
                cands = [e for e in s00 if embedded_title_confirms(rp, e["name"], exact=True)
                         or (bare != tail and _title_side(bare, e["name"], exact=True))]
                cands, why = _pick_part(rp, cands), "title matches a TMDB special"
                if len(cands) != 1 and "special" in tail.lower():
                    if ident is None:
                        ident = season_identity(conn, tag, int(sn), sid)["identity"]
                    n = _file_number(rp)
                    air = {int(e["episode"]): (e.get("air_date") or "")[:10] for e in eps}
                    by_num = {_file_number(p): ep for p, ep in ident.items()}
                    lo, hi = air.get(by_num.get(n - 1) or -1), air.get(by_num.get(n + 1) or -1)
                    if lo and hi:
                        cands = [e for e in s00 if lo < (e.get("air_date") or "")[:10] < hi]
                        why = f"a special that aired between its neighbours ({lo}..{hi})"
                if len(cands) != 1:
                    continue
                e = cands[0]
                ep = int(e["episode"])
                if conn.execute(
                        "SELECT 1 FROM library_entries WHERE derived_tag=? AND "
                        "season_number=0 AND episode_number=?", (tag, ep)).fetchone():
                    continue   # that special is already in the library
                new = _new_name(os.path.basename(rp), 0, ep, e["name"])
                if not new:
                    continue
                new = os.path.join(os.path.dirname(rp), new)
                if os.path.exists(new):
                    continue
                out.append({"show": tag, "season": int(sn), "old": rp, "new": new,
                            "special": ep, "title": e["name"], "why": why,
                            "air_date": (e.get("air_date") or "")[:10] or None})
    finally:
        conn.close()
    if apply_changes:
        for m in out:
            # The air date goes in now: the sequence re-sort slots the
            # special by it (an undated special would sort last).
            _move_file(m["show"], m["old"], m["new"],
                       fields={"season_number": 0, "episode_number": m["special"],
                               "episode_title": m["title"],
                               "episode_air_date": m["air_date"]})
    return out


def cross_season_fix(apply_changes: bool = False,
                     show_tag: Optional[str] = None) -> List[Dict[str, Any]]:
    """Move a file TMDB places in ANOTHER season (Punky Brewster S03E20
    'The Nun's Story' is TMDB S04E01; Clarissa S01E13-19 are TMDB S02).

    A titled file that matches no episode of its own season, and whose
    title matches exactly one TMDB episode across all the show's regular
    seasons (exact titles only), moves to that season and number — into
    the sibling season folder when one exists — provided nothing in the
    library already holds that slot. Filename-locked shows are skipped."""
    from krevon.content_verify import _conn, _season_episodes
    conn = _conn()
    out: List[Dict[str, Any]] = []
    try:
        locked = {r[0] for r in conn.execute(
            "SELECT derived_tag FROM episode_match_modes WHERE mode='filename'")} \
            if conn.execute("SELECT 1 FROM sqlite_master WHERE "
                            "name='episode_match_modes'").fetchone() else set()
        locked |= _multi_series_tags(conn)
        shows = conn.execute(
            "SELECT derived_tag, MAX(tmdb_show_id) FROM library_entries "
            "WHERE category='shows' AND tmdb_show_id IS NOT NULL "
            + ("AND derived_tag=? " if show_tag else "") + "GROUP BY derived_tag",
            (show_tag,) if show_tag else ()).fetchall()
        for tag, sid in shows:
            if tag in locked:
                continue
            sid = int(sid)
            seasons = sorted({r[0] for r in conn.execute(
                "SELECT DISTINCT season_number FROM library_entries WHERE "
                "derived_tag=? AND season_number > 0", (tag,))})
            tm = {}
            for sn in range(1, max(seasons or [0]) + 3):
                eps = _season_episodes(conn, sid, sn)
                if eps:
                    tm[sn] = eps
            if len(tm) < 2:
                continue
            taken = {(r[0], r[1]) for r in conn.execute(
                "SELECT season_number, episode_number FROM library_entries "
                "WHERE derived_tag=?", (tag,))}
            season_locks = _locked_seasons(conn)
            for rp, sn in conn.execute(
                    "SELECT realpath, season_number FROM library_entries WHERE "
                    "derived_tag=? AND season_number > 0 AND category='shows'",
                    (tag,)).fetchall():
                if (tag, int(sn)) in season_locks:
                    continue
                if not _filename_tail(rp) or any(
                        embedded_title_confirms(rp, e["name"]) for e in tm.get(sn, [])):
                    continue
                hits = [(s2, e) for s2, eps in tm.items() if s2 != sn for e in eps
                        if embedded_title_confirms(rp, e["name"], exact=True)]
                if len(hits) != 1:
                    continue
                s2, e = hits[0]
                ep = int(e["episode"])
                if (s2, ep) in taken or (tag, s2) in season_locks:
                    continue
                folder = os.path.dirname(rp)
                sib = re.sub(r"(?i)(s|season\s*|series\s*)0*(\d+)$",
                             lambda m: m.group(1) + str(s2).zfill(len(m.group(0)) - len(m.group(1))),
                             folder)
                dest_dir = sib if sib != folder and os.path.isdir(sib) else folder
                name = _new_name(os.path.basename(rp), s2, ep, e["name"])
                if not name or os.path.exists(os.path.join(dest_dir, name)):
                    continue
                taken.add((s2, ep))
                out.append({"show": tag, "season": sn, "old": rp,
                            "new": os.path.join(dest_dir, name), "to_season": s2,
                            "episode": ep, "title": e["name"],
                            "air_date": (e.get("air_date") or "")[:10] or None})
    finally:
        conn.close()
    if apply_changes:
        for m in out:
            _move_file(m["show"], m["old"], m["new"],
                       fields={"season_number": m["to_season"], "episode_number": m["episode"],
                               "episode_title": m["title"], "episode_air_date": m["air_date"]})
    return out


def ensure_split_pins(season: int, numbers: Dict[str, tuple]) -> int:
    """numbers: {path: (file_number, tmdb_episode)}. A file whose number
    differs from its TMDB episode (split numbering: Back from Vacation is
    E12, TMDB E11) is pinned to that episode so its description is right
    through any refresh and in its .nfo. Returns pins added/changed."""
    from krevon.content_verify import _conn
    from krevon.episode_pins import pin
    conn = _conn()
    n = 0
    try:
        have = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT path, tmdb_season, tmdb_episode FROM episode_pins")} \
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='episode_pins'").fetchone() else {}
        for path, (num, ep) in numbers.items():
            # The stored number follows the file (a part left at TMDB's
            # combined number — Scrubs 8x19 stored as 18 — shares it).
            conn.execute("UPDATE library_entries SET episode_number=? WHERE "
                         "realpath=? AND episode_number != ?", (num, path, num))
            if num != ep and have.get(path) != (int(season), int(ep)):
                pin(path, int(season), int(ep), "split", conn=conn)
                n += 1
            elif num == ep and path in have and have[path] != (int(season), int(ep)) \
                    and have[path][0] == int(season):
                conn.execute("DELETE FROM episode_pins WHERE path=?", (path,))
                n += 1
        conn.commit()
    finally:
        conn.close()
    return n


def auto_fix(apply_changes: bool = True) -> Dict[str, Any]:
    """Renumber every season whose files disagree with their verified
    episodes, where the whole plan is verified and clash-free (split
    halves allowed). Filename-locked shows are the operator's chosen
    numbering (Firefly's DVD order) and are never touched."""
    from krevon.content_verify import _conn
    from krevon.metadata.episode_parser import parse_episode_info
    # Specials a rip numbered into a regular season block its renumber:
    # file them as TMDB's season 0 first.
    if apply_changes:
        pin_locked_titles()
    moved_specials = specials_fix(apply_changes=apply_changes)
    # …and files TMDB places in another season, into that season's slot.
    moved_across = cross_season_fix(apply_changes=apply_changes)
    conn = _conn()
    try:
        locked = {r[0] for r in conn.execute(
            "SELECT derived_tag FROM episode_match_modes "
            "WHERE mode = 'filename'")} if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='episode_match_modes'"
        ).fetchone() else set()
        locked |= _multi_series_tags(conn)
        todo = set()
        for tag, sn, sid in conn.execute(
                "SELECT le.derived_tag, le.season_number, le.tmdb_show_id "
                "FROM episode_pins p JOIN library_entries le "
                "ON le.realpath = p.path WHERE p.tmdb_season = "
                "le.season_number AND p.tmdb_episode != le.episode_number"):
            todo.add((tag, sn, sid))
        for rp, tag, sn, en, sid in conn.execute(
                "SELECT realpath, derived_tag, season_number, episode_number, "
                "tmdb_show_id FROM library_entries WHERE category='shows' "
                "AND tmdb_show_id IS NOT NULL AND season_number IS NOT NULL"):
            p = parse_episode_info(rp)
            if p and p.season == sn and p.episode != en:
                todo.add((tag, sn, sid))
        # Seasons where two files share an episode number: parts combined
        # under TMDB's single number, which split numbering undoes.
        for tag, sn, sid in conn.execute(
                "SELECT derived_tag, season_number, MAX(tmdb_show_id) FROM "
                "library_entries WHERE category='shows' AND season_number > 0 "
                "AND tmdb_show_id IS NOT NULL GROUP BY derived_tag, season_number, "
                "episode_number HAVING COUNT(*) > 1").fetchall():
            todo.add((tag, sn, sid))
        # Seasons with a file numbered beyond TMDB's last episode (The
        # A-Team S04E23 when TMDB lists 22) — something there is off.
        from krevon.content_verify import _season_episodes as _se
        for tag, sn, sid, top in conn.execute(
                "SELECT derived_tag, season_number, MAX(tmdb_show_id), "
                "MAX(episode_number) FROM library_entries WHERE category='shows' "
                "AND season_number > 0 AND tmdb_show_id IS NOT NULL "
                "GROUP BY derived_tag, season_number").fetchall():
            eps = _se(conn, int(sid), int(sn)) or []
            if eps and top and top > max(int(e["episode"]) for e in eps):
                todo.add((tag, sn, sid))
        # Seasons where the dialogue says files are shifted (a TMDB merge
        # or split) — sequence inference may be able to fix them.
        for tag, sn, sid in conn.execute(
                "SELECT DISTINCT le.derived_tag, le.season_number, le.tmdb_show_id "
                "FROM content_verify cv JOIN library_entries le "
                "ON le.realpath = cv.path WHERE cv.verdict = 'mismatch' "
                "AND le.category = 'shows' AND le.tmdb_show_id IS NOT NULL"):
            todo.add((tag, sn, sid))
        plans = []
        season_locks = _locked_seasons(conn)
        for tag, sn, sid in sorted(todo):
            if tag in locked or sid is None or (tag, int(sn)) in season_locks:
                continue
            si = season_identity(conn, tag, int(sn), int(sid))
            inf = infer_sequence(conn, tag, int(sn), int(sid), si)
            pp = pair_parts(conn, tag, int(sn), si)
            if pp["identity"]:
                inf = {"identity": {**inf["identity"], **pp["identity"]},
                       "why": {**inf["why"], **pp["why"]}}
            if inf["identity"]:
                si = {"identity": {**si["identity"], **inf["identity"]},
                      "unverified": [u for u in si["unverified"]
                                     if u not in inf["identity"]],
                      "inferred": inf["why"]}
            p = plan(tag, int(sn), si["identity"], allow_parts=True)
            plans.append((tag, int(sn), si, p))
    finally:
        conn.close()
    out = {"renumbered": {}, "blocked": {},
           "specials": [os.path.basename(m["new"]) for m in moved_specials],
           "cross_season": [os.path.basename(m["new"]) for m in moved_across]}
    for tag, sn, si, p in plans:
        if apply_changes and not p["clashes"] and not p["moves"]:
            ensure_split_pins(sn, p.get("numbers") or {})
        if p["clashes"] or not p["moves"]:
            if p["clashes"]:
                out["blocked"][f"{tag} S{sn:02d}"] = len(si["unverified"])
            continue
        if apply_changes:
            r = apply(tag, sn, si["identity"], allow_parts=True)
            if r.get("renumbered"):
                out["renumbered"][f"{tag} S{sn:02d}"] = r["renumbered"]
    return out


def _move_file(show_tag: str, old: str, new: str,
               fields: Optional[Dict[str, Any]] = None) -> None:
    """Rename one file (+ stem sidecars) and carry every record."""
    from krevon.db_util import connect_db
    from krevon.episode_rename import _log_rename, _sidecars
    from krevon.library_io import (LibraryIO, migrate_path_keyed_rows,
                                   moved_relpath)
    old_stem = os.path.splitext(os.path.basename(old))[0]
    new_stem = os.path.splitext(os.path.basename(new))[0]
    d = os.path.dirname(old)
    sidecars = [os.path.basename(s) for s in _sidecars(old)]
    os.rename(old, new)
    for sc in sidecars:
        os.rename(os.path.join(d, sc),
                  os.path.join(os.path.dirname(new),
                               new_stem + sc[len(old_stem):]))
    db = connect_db(LibraryIO().db_path)
    try:
        cur = db.cursor()
        row = cur.execute("SELECT path FROM library_entries WHERE realpath=?",
                          (old,)).fetchone()
        old_rel = row[0] if row else None
        new_rel = moved_relpath(old, new, old_rel)
        sets, vals = "realpath=?, path=COALESCE(?, path)", [new, new_rel]
        for k, v in (fields or {}).items():
            sets += f", {k}=?"
            vals.append(v)
        cur.execute(f"UPDATE library_entries SET {sets}, "
                    "updated_at=CURRENT_TIMESTAMP, "
                    "last_seen_at=CURRENT_TIMESTAMP WHERE realpath=?",
                    vals + [old])
        migrate_path_keyed_rows(cur, old, new, old_rel, new_rel)
        db.commit()
    finally:
        db.close()
    _log_rename(old, new, sidecars, new_stem, old_stem)
    _finish(show_tag, {old: new}, [{"old_realpath": old, "new_realpath": new,
                                    "old_path": old_rel, "new_path": new_rel}])


def add_missing_tokens(show_tag: str, skip: tuple = (),
                       apply_changes: bool = True) -> Dict[str, Any]:
    """Files with no parseable SxxEyy get '<Show> SxxEyy - <Title>' from
    their stored identity (which came from matching the title in the
    name). Without the token a fresh import can't place them at all."""
    from krevon.content_verify import _conn
    from krevon.episode_rename import _safe_title
    from krevon.metadata.episode_parser import parse_episode_info
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT realpath, season_number, episode_number, episode_title, "
            "show_title FROM library_entries WHERE derived_tag=? "
            "AND category='shows' AND season_number IS NOT NULL "
            "AND episode_number IS NOT NULL", (show_tag,)).fetchall()
        from collections import Counter
        usual = Counter(r[4] for r in rows if r[4]).most_common(1)
        show_name = usual[0][0] if usual else show_tag
    finally:
        conn.close()
    planned, skipped = [], []
    targets: Dict[str, str] = {}
    shared = Counter((r[1], r[2]) for r in rows
                     if parse_episode_info(r[0]) is None)
    for rp, sn, en, title, show in rows:
        if parse_episode_info(rp) is not None or any(s in rp for s in skip):
            continue
        ext = os.path.splitext(rp)[1]
        if title and shared[(sn, en)] > 1:
            # Halves filed under one episode: keep their order visible.
            mp = _PART_TAIL.search(os.path.splitext(
                os.path.basename(rp))[0].rstrip(")").rstrip() + ")")
            mp = mp or re.search(r"part\s*(\d+|one|two|three)", rp, re.I)
            if mp:
                n = {"one": "1", "two": "2", "three": "3"}.get(
                    mp.group(1).lower(), mp.group(1))
                title = f"{_part_base(title)} (Part {n})"
        name = (f"{_safe_title(show_name)} S{int(sn):02d}"
                f"E{int(en):02d}" + (f" - {_safe_title(title)}" if title else "")
                + ext)
        new = os.path.join(os.path.dirname(rp), name)
        if os.path.exists(new) or new in targets.values() \
                or parse_episode_info(new) is None:
            skipped.append(os.path.basename(rp))
            continue
        targets[rp] = new
        planned.append((rp, new))
    if apply_changes:
        for old, new in planned:
            _move_file(show_tag, old, new)
    return {"renamed": [(os.path.basename(o), os.path.basename(n))
                        for o, n in planned], "skipped": skipped}
