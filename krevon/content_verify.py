"""Episode content verification — does the transcript belong to the
episode the metadata says it is?

2026-09-28: a big older slice of the library had episode titles
stripped from its filenames, so the title-match audit is blind there —
and Firefly, House S6 and Miami Vice S1/S2 all hid real scrambles in
that slice. This pass proves the numbering from CONTENT instead.

The signal needs no model: TMDB's season listing carries each
episode's guest-star CHARACTER names and an overview, and those proper
nouns get spoken on screen. For each title-less file we count which
episode's distinctive names appear in its Whisper transcript, then ask
whether the best-scoring episode is the one the stored metadata claims.

Markers shared by 3+ episodes of the season (regulars, recurring
places) are dropped — only names that point at ONE episode count.

Verdicts, stored in content_verify:
  aligned    — the claimed episode is the best match
  mismatch   — another episode beats the claim by a clear margin
  ambiguous  — some signal, no clear winner
  no_signal  — no distinctive name heard (sparse TMDB data, or Whisper
               spelling an unusual name differently)

Report-only by doctrine: nothing here changes metadata or files. The
operator (or a later LLM tiebreak on ambiguous rows) decides.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from krevon.text_repair import repair

_log = logging.getLogger("Krevon.content_verify")

MISMATCH_MARGIN = 2          # best must beat the claim by this many names
MISMATCH_MIN_NAMES = 3       # ...and be heard naming at least this many
SHARED_MARKER_EPISODES = 3   # a name in this many episodes is not distinctive
SPOKEN_MAX_EPISODES = 2      # ...nor one heard in more transcripts than this
SEASON_CACHE_DAYS = 30

_STOP = {
    "the", "and", "with", "from", "that", "this", "when", "after",
    "while", "their", "they", "them", "then", "into", "about", "what",
    "where", "which", "who", "whose", "will", "have", "must", "meanwhile",
    "later", "also", "only", "even", "once", "during", "before", "until",
    "himself", "herself", "young", "woman", "girl", "doctor", "officer",
    "nurse", "guard", "waiter", "waitress", "captain", "sergeant",
    "detective", "agent", "judge", "reporter", "bartender", "driver",
    "clerk", "receptionist", "secretary", "priest", "customer", "lady",
    "host", "singer", "another", "voice", "uncredited", "man's",
    "mother", "father", "brother", "sister", "wife", "husband", "friend",
    "boss", "police", "army", "christmas", "thanksgiving", "halloween",
    "part", "episode", "season", "series", "show", "american", "english",
}

_EP_RANGE_RE = re.compile(
    r"[Ss](\d{1,2})[ ._\-]?[Ee](\d{2,3})(?:[ ._\-]?[Ee-](\d{2,3}))?")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _conn():
    import sqlite3
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS content_verify ("
        "  path TEXT PRIMARY KEY,"
        "  show_tag TEXT,"
        "  season INTEGER,"
        "  episode INTEGER,"
        "  stored_title TEXT,"
        "  claimed_episode INTEGER,"
        "  claimed_score INTEGER,"
        "  best_episode INTEGER,"
        "  best_title TEXT,"
        "  best_score INTEGER,"
        "  verdict TEXT,"
        "  evidence TEXT,"
        "  created_at TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS content_verify_seasons ("
        "  tmdb_show_id INTEGER,"
        "  season INTEGER,"
        "  episodes_json TEXT,"
        "  fetched_at REAL,"
        "  PRIMARY KEY (tmdb_show_id, season))")
    _exempt_table(conn)
    return conn


# ---------------------------------------------------------------------
# TMDB season data (one call per season, cached)
# ---------------------------------------------------------------------

def _season_episodes(conn, tmdb_show_id: int,
                     season: int) -> Optional[List[Dict[str, Any]]]:
    row = conn.execute(
        "SELECT episodes_json, fetched_at FROM content_verify_seasons "
        "WHERE tmdb_show_id=? AND season=?",
        (tmdb_show_id, season)).fetchone()
    if row and time.time() - float(row[1] or 0) < SEASON_CACHE_DAYS * 86400:
        cached = json.loads(row[0])
        # Rows cached before TVmaze summaries joined lack the key.
        if all("alt_overview" in e for e in cached):
            return cached
    from krevon.server.api.tmdb_helper import get_tmdb_helper
    helper = get_tmdb_helper()
    if not helper.is_configured():
        return None
    resp = helper.session.get(
        f"https://api.themoviedb.org/3/tv/{int(tmdb_show_id)}"
        f"/season/{int(season)}",
        params={"api_key": helper.api_key, "language": "en-US"},
        timeout=15)
    if resp.status_code == 404:
        eps: List[Dict[str, Any]] = []
    elif resp.status_code != 200:
        raise RuntimeError(f"TMDB season fetch HTTP {resp.status_code}")
    else:
        eps = [{
            "episode": e.get("episode_number"),
            "name": e.get("name") or "",
            "overview": e.get("overview") or "",
            "air_date": e.get("air_date") or "",
            "still_path": e.get("still_path") or "",
            "characters": [g.get("character") or ""
                           for g in (e.get("guest_stars") or [])],
        } for e in (repair(resp.json()) or {}).get("episodes") or []]
        from krevon.episode_title_match import normalize
        alt = _tvmaze_summaries(helper, int(tmdb_show_id))
        for e in eps:
            e["alt_overview"] = alt.get((int(season), normalize(e["name"])),
                                        "")
    conn.execute(
        "INSERT OR REPLACE INTO content_verify_seasons "
        "VALUES (?, ?, ?, ?)",
        (tmdb_show_id, season, json.dumps(eps), time.time()))
    conn.commit()
    return eps


_TVMAZE_CACHE: Dict[int, Dict[Tuple[int, str], str]] = {}


def _tvmaze_summaries(helper, tmdb_show_id: int) -> Dict[Tuple[int, str], str]:
    """TVmaze episode summaries keyed by (season, normalized title) — a
    second, differently-written synopsis that often names characters
    TMDB's doesn't. Keyed by TITLE, never number: numbering is exactly
    what's in doubt. Found through the show's TVDB id, not a name
    search. Empty on any trouble; the verifier works without it."""
    if tmdb_show_id in _TVMAZE_CACHE:
        return _TVMAZE_CACHE[tmdb_show_id]
    from krevon.episode_title_match import normalize
    out: Dict[Tuple[int, str], str] = {}
    try:
        ext = helper.session.get(
            f"https://api.themoviedb.org/3/tv/{tmdb_show_id}/external_ids",
            params={"api_key": helper.api_key}, timeout=10).json() or {}
        tvdb = ext.get("tvdb_id")
        if tvdb:
            r = helper.session.get("https://api.tvmaze.com/lookup/shows",
                                   params={"thetvdb": tvdb}, timeout=10)
            if r.status_code == 200:
                sid = (repair(r.json()) or {}).get("id")
                r2 = helper.session.get(
                    f"https://api.tvmaze.com/shows/{sid}/episodes",
                    timeout=15)
                if r2.status_code == 200:
                    for ep in repair(r2.json()) or []:
                        summ = re.sub(r"<[^>]+>", " ", ep.get("summary") or "")
                        if ep.get("season") is not None and ep.get("name") \
                                and summ.strip():
                            out[(int(ep["season"]),
                                 normalize(ep["name"]))] = summ
    except Exception as e:  # noqa: BLE001
        _log.info("content_verify: tvmaze summaries unavailable for %s: %s",
                  tmdb_show_id, e)
    _TVMAZE_CACHE[tmdb_show_id] = out
    return out


def _overview_names(text: str) -> Set[str]:
    """Capitalized words that aren't just sentence openers."""
    out: Set[str] = set()
    for m in re.finditer(r"\b[A-Z][a-z']{3,}\b", text or ""):
        before = text[:m.start()].rstrip()
        if not before or before[-1] in ".!?:\"":
            continue
        out.add(re.sub(r"'s?$", "", m.group(0).lower()))
    return out


def _episode_markers(eps: List[Dict[str, Any]]) -> Dict[int, Set[str]]:
    raw: Dict[int, Set[str]] = {}
    for e in eps:
        if e.get("episode") is None:
            continue
        words: Set[str] = set()
        for ch in e.get("characters") or []:
            words.update(w.lower() for w in
                         re.findall(r"[A-Za-z']{4,}", ch))
        words |= _overview_names(e.get("overview") or "")
        words |= _overview_names(e.get("alt_overview") or "")
        raw[int(e["episode"])] = {w for w in words if w not in _STOP}
    df = Counter(w for ws in raw.values() for w in ws)
    return {en: {w for w in ws if df[w] < SHARED_MARKER_EPISODES}
            for en, ws in raw.items()}


# ---------------------------------------------------------------------
# One episode
# ---------------------------------------------------------------------

def _claimed_episodes(realpath: str, episode: int) -> Set[int]:
    import os
    m = _EP_RANGE_RE.search(os.path.basename(realpath))
    claimed = {int(episode)}
    if m and m.group(3):
        lo, hi = int(m.group(2)), int(m.group(3))
        if 0 < hi - lo <= 3:
            claimed |= set(range(lo, hi + 1))
    return claimed


def _transcript_text(uuid: str) -> Optional[str]:
    from krevon.transcripts import load_transcript
    data = load_transcript(uuid)
    if not data:
        return None
    return " ".join((s.get("text") or "")
                    for s in data.get("segments") or []).lower()


def _tokens(text: str) -> Set[str]:
    return set(re.findall(r"[a-z][a-z']*", text))


def tmdb_season_for(conn, show_tag: str, season: int) -> int:
    """The TMDB season a library season's dialogue should be checked
    against. Normally the same number; when the season's files record
    their TMDB episodes (episode_segments) and those all sit in one
    other TMDB season, that one — Care Bears' Nelvana collection is
    numbered S1-S3 where TMDB files it as S2-S4."""
    try:
        seasons = {r[0] for r in conn.execute(
            "SELECT DISTINCT es.tmdb_season FROM episode_segments es "
            "JOIN library_entries le ON le.realpath = es.path "
            "WHERE le.derived_tag = ? AND le.season_number = ?",
            (show_tag, season))}
    except sqlite3.OperationalError:
        return season
    return seasons.pop() if len(seasons) == 1 else season


def season_context(conn, tmdb_show_id: int, show_tag: str,
                   season: int) -> Optional[Dict[str, Any]]:
    """Markers for one season, filtered against the season's own
    dialogue: a name spoken in more than SPOKEN_MAX_EPISODES of the
    season's transcripts is a regular or an everyday word ("Delenn",
    "Alfred", "team" from a "Team Leader" credit), not evidence for
    one episode. Needs every file of the season transcribed — a
    partial season undercounts — so returns None until then."""
    files = conn.execute(
        "SELECT le.realpath, le.uuid, ti.status FROM library_entries le "
        "LEFT JOIN transcripts_index ti ON ti.path = le.realpath "
        "WHERE le.derived_tag = ? AND le.season_number = ? "
        "AND le.category = 'shows'", (show_tag, season)).fetchall()
    # A single-file season (a compilation, a lone special) has nothing
    # to be swapped with.
    if len(files) < 2 or any(f["status"] is None for f in files):
        return None
    tmdb_season = tmdb_season_for(conn, show_tag, season)
    eps = _season_episodes(conn, tmdb_show_id, tmdb_season)
    if not eps:
        return None
    tokens: Dict[str, Set[str]] = {}
    for f in files:
        if f["status"] != "ok":
            continue
        text = _transcript_text(f["uuid"])
        if text is not None:
            tokens[f["realpath"]] = _tokens(text)
    markers = _episode_markers(eps)
    spoken = Counter(w for ts in tokens.values()
                     for w in set().union(*markers.values()) & ts) \
        if markers else Counter()
    markers = {en: {w for w in ws if spoken[w] <= SPOKEN_MAX_EPISODES}
               for en, ws in markers.items()}
    return {
        "markers": markers,
        "names": {int(e["episode"]): e["name"] for e in eps
                  if e.get("episode") is not None},
        "tokens": tokens,
        "tmdb_season": tmdb_season,
    }


def verify_episode(row: Dict[str, Any],
                   ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Verdict for one library row against its season context, or
    None when its transcript didn't load."""
    from krevon.episode_title_match import normalize
    text = ctx["tokens"].get(row["realpath"])
    if text is None:
        return None
    markers = ctx["markers"]
    names = ctx["names"]

    # The claim is whatever TMDB episode the STORED title names —
    # seasons remapped to another numbering (House S6, Miami Vice)
    # carry their metadata under a different number than TMDB's.
    claimed = _claimed_episodes(row["realpath"], row["episode_number"])
    stored = normalize(row.get("episode_title") or "")
    by_title = {en for en, nm in names.items()
                if stored and normalize(nm) == stored}
    if by_title:
        claimed = by_title
    # A pin names the file's TMDB episode outright (split numbering puts
    # Back from Vacation at E12 though TMDB calls it E11; a locked show's
    # 'Part 2' title matches no TMDB title exactly).
    try:
        from krevon.episode_pins import _conn as _pconn
        pc = _pconn()
        pr = pc.execute("SELECT tmdb_season, tmdb_episode FROM episode_pins "
                        "WHERE path=?", (row["realpath"],)).fetchone()
        pc.close()
        if pr and int(pr[0]) == int(ctx.get("tmdb_season",
                                            row.get("season_number") or -1)):
            claimed = {int(pr[1])}
    except Exception:  # noqa: BLE001 — pins are optional
        pass
    # A file holding several episodes (episode_segments) is any of them.
    try:
        from krevon.episode_segments import claimed_in_season
        segs = claimed_in_season(row["realpath"], int(ctx.get(
            "tmdb_season", row.get("season_number") or -1)))
        if segs:
            claimed = segs
    except Exception:  # noqa: BLE001 — segments are optional
        pass

    scores: Dict[int, List[str]] = {}
    for en, ws in markers.items():
        hits = sorted(ws & text)
        if hits:
            scores[en] = hits
    claimed_score = max((len(scores.get(en, [])) for en in claimed),
                        default=0)
    claimed_best = max(claimed, key=lambda en: len(scores.get(en, [])))
    if scores:
        best = max(scores, key=lambda en: (len(scores[en]),
                                           en in claimed))
        best_score = len(scores[best])
    else:
        best, best_score = claimed_best, 0

    if best_score == 0:
        verdict = "no_signal"
    elif best in claimed:
        verdict = "aligned"
    elif (best_score >= claimed_score + MISMATCH_MARGIN
          and best_score >= MISMATCH_MIN_NAMES
          and not (abs(best - claimed_best) == 1 and claimed_score
                   and 2 * len(set(scores.get(claimed_best, []))
                               & set(scores[best])) >= claimed_score)):
        # Adjacent episodes sharing most of the claim's names are a
        # two-parter: part 1's overview names everyone part 2 speaks,
        # so it can outscore part 2 on part 2's own dialogue.
        verdict = "mismatch"
    else:
        verdict = "ambiguous"
    evidence = {"claimed_hits": scores.get(claimed_best, []),
                "best_hits": scores.get(best, []),
                "runner_up": sorted(
                    ((en, len(h)) for en, h in scores.items()
                     if en != best), key=lambda t: -t[1])[:3]}
    return {
        "path": row["realpath"], "show_tag": row["derived_tag"],
        "season": int(row["season_number"]),
        "episode": int(row["episode_number"]),
        "stored_title": row.get("episode_title"),
        "claimed_episode": claimed_best, "claimed_score": claimed_score,
        "best_episode": best, "best_title": names.get(best, ""),
        "best_score": best_score, "verdict": verdict,
        "evidence": json.dumps(evidence),
    }


def resolve_duplicate_claims(conn, show_tag: str, season: int) -> int:
    """A mismatch pointing at an episode another file in the season is
    DEFINITELY (aligned, 3+ names) is can't be right — two files aren't
    the same episode; the dialogue is naming a recurring guest or a
    referenced case (CSI S7E20 'Lab Rats' echoing E10). Downgrade those
    to ambiguous. Returns rows changed."""
    taken = {r[0] for r in conn.execute(
        "SELECT claimed_episode FROM content_verify WHERE show_tag = ? "
        "AND season = ? AND verdict = 'aligned' AND claimed_score >= 3",
        (show_tag, season))}
    n = 0
    for path, best in conn.execute(
            "SELECT path, best_episode FROM content_verify WHERE "
            "show_tag = ? AND season = ? AND verdict = 'mismatch'",
            (show_tag, season)).fetchall():
        if best in taken:
            conn.execute("UPDATE content_verify SET verdict = 'ambiguous' "
                         "WHERE path = ?", (path,))
            n += 1
    return n


def _store(conn, v: Dict[str, Any]) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO content_verify (path, show_tag, season, "
        "episode, stored_title, claimed_episode, claimed_score, "
        "best_episode, best_title, best_score, verdict, evidence, "
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (v["path"], v["show_tag"], v["season"], v["episode"],
         v["stored_title"], v["claimed_episode"], v["claimed_score"],
         v["best_episode"], v["best_title"], v["best_score"],
         v["verdict"], v["evidence"], _now()))


# ---------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------

def _exempt_table(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS content_verify_exempt ("
        "  derived_tag TEXT NOT NULL, season_number INTEGER NOT NULL,"
        "  reason TEXT, exempted_at TEXT,"
        "  PRIMARY KEY (derived_tag, season_number))")


def exempt_season(show_tag: str, season: int, reason: str) -> int:
    """Stop verifying a season whose episodes TMDB doesn't list at all
    (Arrested Development S4 is the 22-episode 2018 remix; TMDB has the
    original 15): every verdict would compare the dialogue against
    episodes that aren't these, and flag them for ever. Its verdicts are
    dropped. Returns verdicts removed."""
    conn = _conn()
    try:
        _exempt_table(conn)
        conn.execute(
            "INSERT OR REPLACE INTO content_verify_exempt VALUES (?, ?, ?, ?)",
            (show_tag, int(season), reason,
             datetime.now(timezone.utc).isoformat(timespec="seconds")))
        n = conn.execute(
            "DELETE FROM content_verify WHERE show_tag = ? AND season = ?",
            (show_tag, int(season))).rowcount
        conn.commit()
        return n
    finally:
        conn.close()


def pending_rows(conn, limit: int,
                 show_tag: Optional[str] = None) -> List[Dict[str, Any]]:
    """Show files with a finished transcript and no verdict for their
    current stored title (a metadata remap re-opens them). Every file,
    titled or not (2026-09-29: check the entire library): a
    ripper's title in the filename is a claim like any other, and the
    dialogue can contradict it. Mismatches on titled files are flagged
    for review; only title-less files are ever auto-renamed."""
    sql = (
        "SELECT le.realpath, le.uuid, le.derived_tag, le.tmdb_show_id, "
        "le.season_number, le.episode_number, le.episode_title "
        "FROM library_entries le "
        "JOIN transcripts_index ti ON ti.path = le.realpath "
        "  AND ti.status = 'ok' "
        "LEFT JOIN content_verify cv ON cv.path = le.realpath "
        "WHERE le.category = 'shows' AND le.tmdb_show_id IS NOT NULL "
        "AND le.season_number IS NOT NULL "
        "AND le.episode_number IS NOT NULL "
        "AND (cv.path IS NULL "
        "     OR COALESCE(cv.stored_title, '') "
        "        != COALESCE(le.episode_title, '')) "
        "AND NOT EXISTS (SELECT 1 FROM content_verify_exempt x "
        "  WHERE x.derived_tag = le.derived_tag "
        "  AND x.season_number = le.season_number)")
    _exempt_table(conn)
    args: List[Any] = []
    if show_tag:
        sql += " AND le.derived_tag = ?"
        args.append(show_tag)
    sql += " ORDER BY le.realpath"
    return [dict(r) for r in conn.execute(sql + " LIMIT ?",
                                          args + [limit]).fetchall()]


_CURRENT_MISMATCH_SQL = (
    "SELECT cv.path, cv.show_tag, cv.best_episode, cv.best_title, "
    "cv.evidence FROM content_verify cv "
    "JOIN library_entries le ON le.realpath = cv.path "
    "WHERE cv.verdict = 'mismatch' "
    "AND COALESCE(cv.stored_title, '') = COALESCE(le.episode_title, '') "
    # A batch already running when a season was exempted can store
    # verdicts after exempt_season() dropped them (Arrested Development
    # S4, 2026-09-30: five 'mismatches' five minutes after); an exempt
    # season never counts.
    "AND NOT EXISTS (SELECT 1 FROM content_verify_exempt x "
    "  WHERE x.derived_tag = cv.show_tag AND x.season_number = cv.season)")


def current_mismatch_paths(show_tag: str) -> List[str]:
    """Mismatch verdicts still valid for the row's current metadata
    (a verdict against a since-changed title is stale)."""
    conn = _conn()
    try:
        return [r["path"] for r in conn.execute(
            _CURRENT_MISMATCH_SQL + " AND cv.show_tag = ?", (show_tag,))]
    finally:
        conn.close()


def mismatch_counts(conn) -> Dict[str, int]:
    try:
        return {r[0]: r[1] for r in conn.execute(
            "SELECT show_tag, COUNT(*) FROM (" + _CURRENT_MISMATCH_SQL
            + ") GROUP BY show_tag")}
    except Exception:  # noqa: BLE001 — table not created yet
        return {}


def mismatch_details(conn, paths: List[str]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not paths:
        return out
    try:
        qm = ",".join("?" * len(paths))
        for r in conn.execute(
                _CURRENT_MISMATCH_SQL + f" AND cv.path IN ({qm})", paths):
            ev = json.loads(r[4] or "{}")
            out[r[0]] = {
                "best_episode": r[2],
                "best_title": r[3],
                "best_hits": ev.get("best_hits") or [],
                "claimed_hits": ev.get("claimed_hits") or [],
            }
    except Exception:  # noqa: BLE001 — table not created yet
        pass
    return out


def confirm(paths: List[str], user: str = "",
            show_tag: Optional[str] = None) -> int:
    """The operator checked the file and its label is right: the
    verifier's contradiction was wrong (a two-parter whose second half
    starts in the first — Punky Brewster's 'The Perils of Punky (1)'
    shares (2)'s ghost-story names). The verdict becomes 'confirmed' and
    stays so until the file's title changes, when it's verified anew
    (pending_rows compares stored_title). Returns rows confirmed."""
    if not paths:
        return 0
    conn = _conn()
    try:
        qm = ",".join("?" * len(paths))
        # Scoped to the show the operator is looking at: a path from
        # another show in the request confirms nothing (review).
        scope, extra = ("", []) if show_tag is None else \
            (" AND show_tag = ?", [show_tag])
        n = conn.execute(
            f"UPDATE content_verify SET verdict = 'confirmed', "
            f"evidence = json_set(COALESCE(evidence, '{{}}'), "
            f"'$.confirmed_by', ?, '$.confirmed_at', ?) "
            f"WHERE path IN ({qm}){scope}",
            [user or "operator", _now()] + list(paths) + extra
        ).rowcount
        conn.commit()
        return n
    finally:
        conn.close()


def apply_best(paths: List[str]) -> int:
    """Write each row's content-matched TMDB episode metadata (title,
    overview, air date, still) onto the file. Numbering never changes
    — metadata bends to the files. The row re-verifies next pass
    against its new stored title."""
    conn = _conn()
    written = 0
    # The operator's own titles win (filename-locked shows: Arrested
    # Development's remix, The Office's Peacock titles; locked seasons):
    # the verifier's guess is against TMDB's episodes, which those files
    # deliberately don't follow — adopting it would overwrite them.
    from krevon.episode_renumber import _is_locked
    try:
        for p in paths:
            r = conn.execute(
                "SELECT le.tmdb_show_id, cv.season, cv.best_episode, "
                "le.derived_tag, le.metadata_source FROM content_verify cv "
                "JOIN library_entries le ON le.realpath = cv.path "
                "WHERE cv.path = ?", (p,)).fetchone()
            if not r or _is_locked(r["derived_tag"], int(r["season"])):
                continue
            # A title set by hand (Josie's Outer Space season, split
            # parts, renamed two-parters) is the operator's — never
            # replaced by the verifier's guess (wide review 2026-10-01).
            if r["metadata_source"] == "manual":
                continue
            eps = _season_episodes(conn, int(r["tmdb_show_id"]),
                                   int(r["season"])) or []
            e = next((e for e in eps
                      if e.get("episode") == r["best_episode"]), None)
            if not e:
                continue
            still = e.get("still_path")
            conn.execute(
                "UPDATE library_entries SET episode_title=?, "
                "episode_overview=?, episode_air_date=?, "
                "episode_still_path=COALESCE(?, episode_still_path) "
                "WHERE realpath=?",
                (e["name"], e.get("overview") or None,
                 e.get("air_date") or None,
                 f"https://image.tmdb.org/t/p/w300{still}"
                 if still else None, p))
            from krevon.episode_pins import pin
            pin(p, int(r["season"]), int(r["best_episode"]), "content",
                conn=conn)
            written += 1
        conn.commit()
    finally:
        conn.close()
    return written


def run_batch(limit: int = 100000,
              show_tag: Optional[str] = None) -> Counter:
    conn = _conn()
    tally: Counter = Counter()
    try:
        ctxs: Dict[Tuple[str, int], Optional[Dict[str, Any]]] = {}
        for row in pending_rows(conn, limit, show_tag):
            key = (row["derived_tag"], int(row["season_number"]))
            try:
                if key not in ctxs:
                    ctxs[key] = season_context(
                        conn, int(row["tmdb_show_id"]), *key)
                if ctxs[key] is None:
                    tally["skipped"] += 1
                    continue
                v = verify_episode(row, ctxs[key])
            except Exception as e:  # noqa: BLE001
                _log.warning("content_verify: %s: %s",
                             row["realpath"], e)
                tally["error"] += 1
                continue
            if v is None:
                tally["skipped"] += 1
                continue
            _store(conn, v)
            tally[v["verdict"]] += 1
        for tag, sn in ctxs:
            if ctxs[(tag, sn)] is not None:
                resolve_duplicate_claims(conn, tag, sn)
        conn.commit()
    finally:
        conn.close()
    return tally


def summary_by_show(conn=None) -> List[Dict[str, Any]]:
    own = conn is None
    conn = conn or _conn()
    rows = conn.execute(
        "SELECT show_tag, season, verdict, COUNT(*) FROM content_verify "
        "GROUP BY show_tag, season, verdict "
        "ORDER BY show_tag, season").fetchall()
    if own:
        conn.close()
    seasons: Dict[Tuple[str, int], Counter] = {}
    for tag, sn, verdict, n in rows:
        seasons.setdefault((tag, sn), Counter())[verdict] += n
    return [{"show_tag": tag, "season": sn, **dict(c)}
            for (tag, sn), c in seasons.items()]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--show", help="derived_tag to verify")
    ap.add_argument("--limit", type=int, default=100000)
    ap.add_argument("--report", action="store_true",
                    help="print per-season verdict counts and exit")
    ap.add_argument("--mismatches", action="store_true",
                    help="list mismatch rows and exit")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    if a.report:
        for s in summary_by_show():
            print(s)
        return
    if a.mismatches:
        conn = _conn()
        for r in conn.execute(
                "SELECT show_tag, season, episode, stored_title, "
                "best_episode, best_title, claimed_score, best_score, "
                "evidence FROM content_verify WHERE verdict='mismatch' "
                "ORDER BY show_tag, season, episode").fetchall():
            print(tuple(r))
        conn.close()
        return
    print(dict(run_batch(a.limit, a.show)))


if __name__ == "__main__":
    main()
