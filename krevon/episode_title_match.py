"""Filename-title ↔ TMDB episode matching.

2026-09-27 (Tales from the Crypt): TMDB sometimes numbers a
show differently than the files do — combined multi-story premieres,
air-order vs production-order, specials — and the enricher matches by
parsed SxxEyy NUMBER, so every episode after the divergence gets the
wrong metadata and the tail falls off the season entirely. But most
rips embed the true episode TITLE in the filename
("Show_S01E02_And All Through the House.mp4"), which is enough to
detect the drift AND repair it.

Three consumers:
  * LibraryIO.list_shows(health=True) — count_mismatches() powers the
    Manage grid's "ep titles" needs-attention filter.
  * /library/tv-shows/{tag}/title-match/* — build_preview() and
    apply_matches() behind the detail page's preview-and-confirm flow.
  * library_enrich post-pass — shows flagged 'title' mode re-apply
    automatically after any re-enrichment, so a Refresh from TMDB
    doesn't drift the metadata back to number-matching.

Doctrine (2026-09-27): the FILES are the numbering truth.
season_number / episode_number never change here — only the
descriptive fields (title, overview, air date, still) come from the
matched TMDB episode. Two segment-files may map to one combined TMDB
episode; that's correct, not a collision.
"""
from __future__ import annotations

import difflib
import logging
import os
import re
import unicodedata
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple
from krevon.text_repair import repair

_log = logging.getLogger("Krevon.episode_title_match")

# One optional separator between the S and E halves covers the
# "S12_E03" / "S12 E12" naming family ("Season" can't false-match:
# [Ss] must be followed immediately by a digit).
_SE_RE = re.compile(r"[Ss](\d{1,2})[ ._\-]?[Ee](\d{2,3})")

# Release-group noise riding after the real title — "Witch (480p DVD
# x265 Celdra)", "Pilot (1080p BluRay x265 Panda)", "BBQ (TVRip)".
# Any parenthesized/bracketed group containing a rip/codec/resolution
# keyword is junk, not part of the episode's name.
_JUNK_WORDS = (r"\d{3,4}p|x\.?26[45]|h\.?26[45]|hevc|av1|blu-?ray"
               r"|dvd|b[dr]rip|web-?(?:dl|rip)|tvrip|hdtv|dsr|xvid|divx"
               r"|aac|ac3|dts|opus|\d+bit|remux|proper|repack|internal")
_JUNK_GROUP = re.compile(
    r"[(\[][^)\]]*(?:" + _JUNK_WORDS + r")[^)\]]*[)\]]",
    re.IGNORECASE)
# Bare scene-style junk (no brackets): "Show.S07E01.1080p.WEBRip.
# x265-KONTRAST" — in scene naming the title (if any) always precedes
# the quality tags, so everything from the first junk word onward is
# packaging.
_JUNK_FROM = re.compile(r"\b(?:" + _JUNK_WORDS + r")\b", re.IGNORECASE)

# Score bands. >= OK is a confident match (auto-checked in the preview,
# auto-applied by the re-enrich post-pass); >= LOW is shown unchecked
# for the operator to judge; below LOW we propose nothing.
SCORE_OK = 0.80
SCORE_LOW = 0.60


def filename_title(realpath: str) -> Optional[str]:
    """The episode title embedded in the filename — the text after the
    SxxEyy token — or None when the file doesn't carry one (e.g.
    "Sailor Moon S01E01.mkv")."""
    base = os.path.basename(realpath or "")
    stem = os.path.splitext(base)[0]
    m = _SE_RE.search(stem)
    if not m:
        return None
    return _clean_tail(stem[m.end():])


def _clean_tail(rest: str) -> Optional[str]:
    """Shared cleanup for a title candidate (post-token tail or whole
    stem): separators to spaces, release junk out, generic numbering
    rejected as no-signal."""
    rest = re.sub(r"^[ ._\-]+", "", rest or "")
    rest = rest.replace("_", " ").replace(".", " ")
    rest = _JUNK_GROUP.sub(" ", rest)
    m_junk = _JUNK_FROM.search(rest)
    if m_junk:
        rest = rest[:m_junk.start()]
    # A trailing [bracketed] group is a release-group signature even
    # without a quality keyword ("Art Of Darkness II
    # [digitaldistractions]") — real episode titles don't end in
    # square brackets.
    rest = re.sub(r"(?:\s*\[[^\]]*\])+\s*$", "", rest)
    # Trailing bare quality word that survived ("Celery Man HD").
    rest = re.sub(r"\s+(?:hd|uhd|sd|4k)$", "", rest,
                  flags=re.IGNORECASE)
    # Release-group suffix glued to a dash ("Fault -Tenesh") — a real
    # subtitle dash has spaces on both sides, a rip tag doesn't.
    rest = re.sub(r"\s-\w+$", "", rest)
    # "Ep 102 - Bait" / "16-Grin and Bear It": production-code and
    # disc-track prefixes ride ahead of the real title.
    rest = re.sub(r"^ep(?:isode)?\s*\d+\s*[-–.: ]+", "", rest,
                  flags=re.IGNORECASE)
    rest = re.sub(r"^\d{1,3}\s*[-–]\s*", "", rest)
    # The number written twice ("Goosebumps_S01E08_S01_E08 - My
    # Hairiest Adventure", a streaming rip): the second copy isn't title.
    rest = re.sub(r"^s\d{1,2}\s*e\d{2,3}\b\s*[-–.:]*\s*", "", rest,
                  flags=re.IGNORECASE)
    rest = re.sub(r"\s+", " ", rest).strip(" -.")
    if len(rest) < 2:
        return None
    # A leftover that's just numbering ("S04E01E02" → "E02", "Episode
    # 1") or a bare processing keyword ("Show S01E01.chapters.mkv" →
    # "chapters") is no title signal — matching on it only
    # manufactures false mismatches.
    if re.fullmatch(r"(?:e|ep|episode|part|pt)\s*\d+[a-d]?"
                    r"|chapters?|hd|uhd|sd|remux|proper|repack|final",
                    rest, re.IGNORECASE):
        return None
    return rest


def stem_title(realpath: str) -> Optional[str]:
    """Title candidate for a file WITHOUT an SxxEyy token — specials
    and extras like "AbFab.The.Last.Shout.Part.One.mp4". The whole
    cleaned stem, separators to spaces, release junk dropped. The
    caller handles the show-name prefix ("AbFab") by prefix-trimming
    during scoring."""
    base = os.path.basename(realpath or "")
    return _clean_tail(os.path.splitext(base)[0])


_PART_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4",
               "five": "5", "six": "6", "seven": "7", "eight": "8",
               "nine": "9", "ten": "10", "i": "1", "ii": "2",
               "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
               "viii": "8", "ix": "9", "x": "10"}


def normalize(t: str) -> str:
    """Compare-form: diacritics folded (TMDB "Noël" vs file "Noel"),
    lowercase, every punctuation run → one space. Handles the renamer's
    underscore-for-forbidden-chars ("Dig That Cat___He's Real Gone" vs
    TMDB "Dig That Cat... He's Real Gone"). Part notation collapses to
    a bare numeral so "Sea Tunt Part II" == TMDB's "Sea Tunt (2)" —
    every source writes multi-parters differently."""
    t = unicodedata.normalize("NFKD", t or "")
    # Accents fold away ("Noël" → "noel"); letters of other alphabets
    # stay — an ASCII-only pass turned "Кухня" into "" so a Russian show
    # could never match anything (2026-11-21).
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"[\W_]+", " ", t.lower()).strip()
    t = re.sub(r"\b(?:part|pt)\s+([a-z0-9]+)\b",
               lambda m: _PART_WORDS.get(m.group(1), m.group(1)), t)
    # Coordinate-style titles: files spell the ° out ("40 Degrees 47")
    # where TMDB uses the symbol (stripped to nothing above). Same for
    # "E (squared)" vs TMDB's "E²" (NFKD folds ² to a plain 2).
    t = re.sub(r"\bdegrees?\b", " ", t)
    t = re.sub(r"\bsquared\b", "2", t)
    return re.sub(r"\s+", " ", t).strip()


_ARTICLE = re.compile(r"^(?:the|a|an) ")


def score_titles(file_title: str, tmdb_name: str) -> float:
    """0..1 confidence that `file_title` names the TMDB episode.
    A combined TMDB title ("A / B / C") matches on any segment, so a
    per-story file scores ~equal to its slice of the premiere. An
    a.k.a./parenthetical alternate ("Emily (a.k.a. The Pink Palace)")
    matches on either name."""
    nf = normalize(file_title)
    if not nf or not tmdb_name:
        return 0.0
    best = 0.0
    candidates = [(tmdb_name, 1.0)]
    if "/" in tmdb_name:
        candidates += [(seg, 0.97) for seg in tmdb_name.split("/")]
    # Parenthetical alternates: the bare name and each paren group are
    # candidates of their own ("A Fling in Palm Springs (a.k.a. Palm
    # Springs Weekend)" must match a file titled either way).
    parens = re.findall(r"\(([^)]{3,})\)", tmdb_name)
    if parens:
        bare = re.sub(r"\([^)]*\)", " ", tmdb_name)
        candidates.append((bare, 0.97))
        for p in parens:
            p = re.sub(r"^\s*(?:a\.?\s*k\.?\s*a\.?|aka)\s*[:.]?\s*", "",
                       p, flags=re.IGNORECASE)
            if len(p) >= 3 and not p.strip().isdigit():
                candidates.append((p, 0.97))
    for cand, weight in candidates:
        nc = normalize(cand)
        if not nc:
            continue
        if nf == nc or nf.replace(" ", "") == nc.replace(" ", ""):
            s = 1.0
        elif _ARTICLE.sub("", nf) == _ARTICLE.sub("", nc):
            # Streaming sources drop the leading article: "Barking
            # Ghost" is TMDB's "The Barking Ghost".
            s = 0.98
        else:
            s = difflib.SequenceMatcher(None, nf, nc).ratio()
            # Containment rescue: "Celery" is "Celery Guy", "Italian"
            # is "That's Italian" — a title fully inside the other,
            # long enough that containment means something.
            if s < 0.85 and len(nf) >= 6 and len(nc) >= 6 \
                    and (nf in nc or nc in nf):
                s = 0.85
            # Word-set similarity rescues reorders the char ratio
            # punishes: "Egg Files II The Man With A Flan" vs "The Egg
            # Files II: Man With a Flan".
            if s < 0.85:
                wf, wc = set(nf.split()), set(nc.split())
                if wf and wc:
                    jac = len(wf & wc) / len(wf | wc)
                    if jac >= 0.8:
                        s = 0.85
            # "Quarantine 2" must never confidently match
            # "Quarantine 1": a trailing-number disagreement caps the
            # score below the auto-apply band — unless one title is a
            # clean prefix of the other ("Cold Station 12" vs "Cold
            # Station 12 (2)" is the same episode, not a wrong part).
            mf = re.search(r"(\d+)$", nf)
            mc = re.search(r"(\d+)$", nc)
            if s >= SCORE_OK and mf and mc \
                    and mf.group(1) != mc.group(1) \
                    and not (nc.startswith(nf) or nf.startswith(nc)):
                s = 0.75
        best = max(best, s * weight)
    return best


def best_segment(file_title: str, tmdb_name: str) -> str:
    """The display title an accepted match should carry. For a combined
    TMDB episode ("A / B / C") matched by one segment-file, that's the
    file's own story ("B") in TMDB's canonical casing — three files all
    titled with the triple-barreled premiere name helps nobody. For a
    normal episode it's just the TMDB name."""
    if "/" not in (tmdb_name or ""):
        return tmdb_name
    nf = normalize(file_title)
    best, best_s = tmdb_name, 0.0
    for seg in tmdb_name.split("/"):
        seg = seg.strip()
        nc = normalize(seg)
        if not nc:
            continue
        s = 1.0 if nf == nc else difflib.SequenceMatcher(None, nf, nc).ratio()
        if s > best_s:
            best, best_s = seg, s
    return best if best_s >= 0.6 else tmdb_name


def count_mismatches(rows: Iterable[Tuple[str, str, Optional[str]]]
                     ) -> Dict[str, int]:
    """Per-tag count of episodes whose filename-embedded title
    DISAGREES with the stored TMDB episode_title. Rows without an
    embedded title, or without a stored title, don't count — the
    former carry no signal, the latter are the enrichment filter's
    problem. rows = (derived_tag, realpath, episode_title)."""
    out: Dict[str, int] = {}
    for tag, realpath, ep_title in rows:
        if not tag or not ep_title:
            continue
        ft = filename_title(realpath or "")
        if not ft:
            continue
        if score_titles(ft, ep_title) < SCORE_OK:
            out[tag] = out.get(tag, 0) + 1
    return out


# ---------------------------------------------------------------------
# TMDB episode pool
# ---------------------------------------------------------------------

def fetch_episode_pool(tmdb_show_id: int) -> List[Dict[str, Any]]:
    """Every episode of the show, one /tv/{id}/season/{n} call per
    season (specials included — oddball segments sometimes live in
    season 0). Raises ValueError with an operator-readable message on
    TMDB trouble."""
    from krevon.server.api.tmdb_helper import get_tmdb_helper
    helper = get_tmdb_helper()
    if not helper.is_configured():
        raise ValueError("TMDB is not configured (no API key).")
    details = helper.get_tv_details(int(tmdb_show_id))
    if not details:
        raise ValueError(f"TMDB has no show with id {tmdb_show_id}.")
    pool: List[Dict[str, Any]] = []
    for season in (details.get("seasons") or []):
        snum = season.get("season_number")
        if snum is None:
            continue
        try:
            resp = helper.session.get(
                f"https://api.themoviedb.org/3/tv/{int(tmdb_show_id)}"
                f"/season/{int(snum)}",
                params={"api_key": helper.api_key, "language": "en-US"},
                timeout=10)
            if resp.status_code != 200:
                _log.warning("season %s fetch: HTTP %s", snum,
                             resp.status_code)
                continue
            for ep in (repair(resp.json()) or {}).get("episodes") or []:
                pool.append({
                    "season": ep.get("season_number"),
                    "episode": ep.get("episode_number"),
                    "name": ep.get("name") or "",
                    "overview": ep.get("overview") or "",
                    "air_date": ep.get("air_date") or "",
                    "still_path": ep.get("still_path") or "",
                    "runtime": ep.get("runtime"),
                })
        except Exception as e:  # noqa: BLE001
            _log.warning("season %s fetch failed: %s", snum, e)
    if not pool:
        raise ValueError("Could not fetch any episodes from TMDB.")
    return pool


# ---------------------------------------------------------------------
# Preview + apply
# ---------------------------------------------------------------------

def fetch_tvmaze_pool(show_title: str) -> Optional[List[Dict[str, Any]]]:
    """Second-opinion episode list from TVmaze (free, keyless — the
    same provider the stills-fill uses). Providers carry different
    title variants (DVD vs broadcast names, regional retitles), so a
    file title TMDB can't place often matches TVmaze exactly; the
    (season, episode) TVmaze gives back then selects the canonical
    TMDB episode. Returns None when the show can't be found or the
    name similarity is too weak to trust."""
    from krevon.server.api.tmdb_helper import get_tmdb_helper
    session = get_tmdb_helper().session
    try:
        r = session.get("https://api.tvmaze.com/singlesearch/shows",
                        params={"q": show_title}, timeout=10)
        if r.status_code != 200:
            return None
        show = repair(r.json()) or {}
        if score_titles(show_title, show.get("name") or "") < 0.7:
            _log.info("tvmaze: %r resolved to %r — too different, "
                      "ignoring", show_title, show.get("name"))
            return None
        r2 = session.get(
            f"https://api.tvmaze.com/shows/{show['id']}/episodes",
            params={"specials": "1"}, timeout=10)
        if r2.status_code != 200:
            return None
        pool = []
        for ep in (repair(r2.json()) or []):
            if ep.get("number") is None or not ep.get("name"):
                continue   # specials carry no number — unmappable
            pool.append({"season": ep.get("season"),
                         "episode": ep.get("number"),
                         "name": ep.get("name"),
                         "air_date": ep.get("airdate") or ""})
        return pool or None
    except Exception as e:  # noqa: BLE001
        _log.warning("tvmaze lookup failed for %r: %s", show_title, e)
        return None


_TVDB_STATE: Dict[str, Any] = {"token": None}


def _tvdb_key() -> Optional[str]:
    try:
        from krevon.station_manager import StationManager
        key = (StationManager().server_conf or {}).get("tvdb_api_key")
        if key:
            return key
    except Exception:  # noqa: BLE001
        pass
    try:
        from krevon import secrets_store
        return secrets_store.get_tvdb_key()
    except Exception:  # noqa: BLE001
        return None


def _tvdb_login(session, api_key: str) -> Optional[str]:
    try:
        r = session.post("https://api4.thetvdb.com/v4/login",
                         json={"apikey": api_key}, timeout=10)
        if r.status_code != 200:
            _log.warning("tvdb login failed: HTTP %s", r.status_code)
            return None
        return ((r.json() or {}).get("data") or {}).get("token")
    except Exception as e:  # noqa: BLE001
        _log.warning("tvdb login failed: %s", e)
        return None


def fetch_tvdb_pool(show_title: str) -> Optional[List[Dict[str, Any]]]:
    """Third-opinion episode list from TheTVDB (v4, needs
    tvdb_api_key in main_config.json). TVDB is where most rippers'
    episode names come from, so it resolves titles neither TMDB nor
    TVmaze recognizes — same contract as the TVmaze pool: (season,
    episode) in aired order, used to select the canonical TMDB
    episode. Returns None when unconfigured or the show isn't found."""
    api_key = _tvdb_key()
    if not api_key:
        return None
    from krevon.server.api.tmdb_helper import get_tmdb_helper
    session = get_tmdb_helper().session
    for attempt in (0, 1):
        tok = _TVDB_STATE.get("token")
        if not tok:
            tok = _tvdb_login(session, api_key)
            _TVDB_STATE["token"] = tok
        if not tok:
            return None
        hdrs = {"Authorization": "Bearer " + tok}
        try:
            r = session.get("https://api4.thetvdb.com/v4/search",
                            params={"query": show_title,
                                    "type": "series"},
                            headers=hdrs, timeout=10)
            if r.status_code == 401 and attempt == 0:
                _TVDB_STATE["token"] = None
                continue
            if r.status_code != 200:
                return None
            hits = (r.json() or {}).get("data") or []
            hit = None
            for cand in hits[:5]:
                # TVDB often lists a show under its origin-country
                # name ("Doctor Doctor") with the international title
                # ("The Heart Guy") only as an alias — check both.
                names = [cand.get("name") or ""]
                names += [a for a in (cand.get("aliases") or [])
                          if isinstance(a, str)]
                trans = cand.get("translations")
                if isinstance(trans, dict):
                    names += [v for v in trans.values()
                              if isinstance(v, str)]
                if any(score_titles(show_title, nm) >= 0.7
                       for nm in names if nm):
                    hit = cand
                    break
            if not hit:
                return None
            sid = hit.get("tvdb_id") or str(
                hit.get("objectID") or "").replace("series-", "")
            pool: List[Dict[str, Any]] = []
            page = 0
            while page < 20:
                r2 = session.get(
                    f"https://api4.thetvdb.com/v4/series/{sid}"
                    f"/episodes/default",
                    params={"page": page}, headers=hdrs, timeout=10)
                if r2.status_code != 200:
                    break
                data = (repair(r2.json()) or {}).get("data") or {}
                eps = data.get("episodes") or []
                if not eps:
                    break
                for ep in eps:
                    if ep.get("number") is None or not ep.get("name"):
                        continue
                    pool.append({"season": ep.get("seasonNumber"),
                                 "episode": ep.get("number"),
                                 "name": ep.get("name"),
                                 "air_date": ep.get("aired") or ""})
                links = (r2.json() or {}).get("links") or {}
                if not links.get("next"):
                    break
                page += 1
            return pool or None
        except Exception as e:  # noqa: BLE001
            _log.warning("tvdb lookup failed for %r: %s", show_title, e)
            return None
    return None


def _best_over_pool(candidates: List[str], pool: List[Dict[str, Any]]
                    ) -> Tuple[Optional[Dict[str, Any]], float, str]:
    """(episode, score, winning candidate) for the best title match.
    Prefix-trimmed candidates carry a small penalty so an untrimmed
    exact win stays on top."""
    best_ep, best_score, best_cand = None, 0.0, (candidates[0]
                                                 if candidates else "")
    for ci, cand in enumerate(candidates):
        penalty = 1.0 - 0.02 * ci
        for ep in pool:
            s = score_titles(cand, ep["name"]) * penalty
            if s > best_score:
                best_ep, best_score, best_cand = ep, s, cand
    return best_ep, best_score, best_cand


def build_preview(derived_tag: str) -> Dict[str, Any]:
    """The proposed file→episode mapping for one show, nothing
    written. Raises ValueError with a message fit for a 400."""
    from krevon.library_io import LibraryIO
    from krevon.db_util import connect_db
    io = LibraryIO()
    with connect_db(io.db_path) as conn:
        cur = conn.execute(
            "SELECT realpath, season_number, episode_number, "
            "       episode_title, tmdb_show_id, show_title "
            "  FROM library_entries "
            " WHERE category = 'shows' AND derived_tag = ? "
            " ORDER BY realpath", (derived_tag,))
        rows = [dict(zip([c[0] for c in cur.description], r))
                for r in cur.fetchall()]
    if not rows:
        raise ValueError(f"No episodes found for '{derived_tag}'.")
    ids = [r["tmdb_show_id"] for r in rows if r.get("tmdb_show_id")]
    if not ids:
        raise ValueError("This show has no TMDB id yet — set one first.")
    # dominant id (folder-is-king, same as the card aggregation)
    show_id = max(set(ids), key=ids.count)

    pool = fetch_episode_pool(show_id)
    by_slot = {(e["season"], e["episode"]): e for e in pool}
    show_title = next((r0.get("show_title") for r0 in rows
                       if r0.get("show_title")),
                      derived_tag.replace("_", " "))
    # Second/third opinions, each fetched once and only when needed:
    # TVmaze (free), then TheTVDB (when a key is configured).
    tv_state: Dict[str, Any] = {}

    def _extra_pool(name, fetcher):
        if name not in tv_state:
            tv_state[name] = fetcher(show_title)
        return tv_state[name]

    out_rows: List[Dict[str, Any]] = []
    counts = {"ok": 0, "low": 0, "none": 0, "already": 0, "no_title": 0}
    for r in rows:
        ft = filename_title(r["realpath"])
        entry: Dict[str, Any] = {
            "realpath": r["realpath"],
            "file": os.path.basename(r["realpath"]),
            "season": r["season_number"],
            "episode": r["episode_number"],
            "file_title": ft,
            "current_title": r["episode_title"] or "",
        }
        # A token-less file (special/extra: "AbFab.White.Box.mp4") has
        # no parsed numbering and its stem starts with some spelling of
        # the show's name. Score the full stem AND prefix-trimmed
        # variants (drop 1..3 leading words, tiny penalty per word so
        # an untrimmed exact win stays on top), take the best. Such a
        # row also ADOPTS the matched episode's TMDB numbering — there
        # is no file numbering to preserve, and adopting is what moves
        # it out of "Unsorted" into Specials. (2026-09-27,
        # AbFab specials.)
        candidates: List[str] = []
        if ft:
            candidates = [ft]
        elif not _SE_RE.search(os.path.basename(r["realpath"])):
            # Stem matching is ONLY for token-less files. A numbered
            # file with no embedded title ("Twin Peaks S02E10.mkv")
            # carries no title signal at all — its stem is just the
            # show name plus the token, which fuzzy-matches whatever
            # episode happens to contain the show's name ("Miss Twin
            # Peaks", 0.62). Nothing to match on → skip.
            st = stem_title(r["realpath"])
            if st:
                words = st.split(" ")
                for trim in range(0, min(4, len(words))):
                    cand = " ".join(words[trim:])
                    if len(cand) >= 2:
                        candidates.append(cand)
        if not candidates:
            entry["status"] = "no_title"
            counts["no_title"] += 1
            out_rows.append(entry)
            continue
        best_ep, best_score, best_cand = _best_over_pool(candidates, pool)
        # TMDB can't place the title confidently — escalate: TVmaze,
        # then TVDB (most rippers name files from TVDB, so it knows
        # titles the others don't). A hit resolves the title to
        # (season, episode); the canonical TMDB episode at that slot
        # supplies the metadata, so each provider contributes what
        # it's best at. (2026-09-27: use both providers.)
        for prov, fetcher in (("tvmaze", fetch_tvmaze_pool),
                              ("tvdb", fetch_tvdb_pool)):
            if best_score >= SCORE_OK:
                break
            tvp = _extra_pool(prov, fetcher)
            if not tvp:
                continue
            tv_ep, tv_score, tv_cand = _best_over_pool(candidates, tvp)
            if tv_ep is None or tv_score <= best_score \
                    or tv_score < SCORE_LOW:
                continue
            mapped = by_slot.get((tv_ep["season"], tv_ep["episode"]))
            if mapped is not None:
                best_ep = mapped
                best_score = min(tv_score, 0.97)
                best_cand = tv_cand
                entry["via"] = prov
            else:
                # TMDB has no episode at that slot — take the other
                # provider's own data (no overview/still).
                best_ep = {"season": tv_ep["season"],
                           "episode": tv_ep["episode"],
                           "name": tv_ep["name"],
                           "overview": "",
                           "air_date": tv_ep.get("air_date", ""),
                           "still_path": ""}
                best_score = min(tv_score, 0.9)
                best_cand = tv_cand
                entry["via"] = prov + "-only"
        ft = best_cand
        entry["file_title"] = ft
        entry["adopt_numbering"] = (
            r["season_number"] is None or r["episode_number"] is None)
        entry["score"] = round(best_score, 3)
        if best_ep is None or best_score < SCORE_LOW:
            entry["status"] = "none"
            counts["none"] += 1
        else:
            entry["proposed"] = dict(best_ep)
            entry["proposed"]["display_title"] = best_segment(
                ft, best_ep["name"])
            same = normalize(entry["proposed"]["display_title"]) \
                == normalize(r["episode_title"] or "")
            if same:
                entry["status"] = "already"
                counts["already"] += 1
            elif best_score >= SCORE_OK:
                entry["status"] = "ok"
                counts["ok"] += 1
            else:
                entry["status"] = "low"
                counts["low"] += 1
        out_rows.append(entry)
    return {"derived_tag": derived_tag, "tmdb_show_id": show_id,
            "rows": out_rows, "summary": counts,
            "title_mode": derived_tag in get_title_mode_tags()}


def apply_matches(derived_tag: str, *,
                  accept_realpaths: Optional[List[str]] = None,
                  min_score: float = SCORE_OK,
                  set_mode: bool = True) -> Dict[str, Any]:
    """Write the matched TMDB episode's descriptive fields onto each
    accepted row. File numbering (season/episode) is NEVER touched.
    accept_realpaths=None means every row at or above min_score."""
    from krevon.library_io import LibraryIO
    preview = build_preview(derived_tag)
    io = LibraryIO()
    accept = set(accept_realpaths) if accept_realpaths is not None else None
    now_iso = datetime.now().isoformat(timespec="seconds")
    applied = skipped = 0
    for row in preview["rows"]:
        if row.get("status") not in ("ok", "low"):
            continue
        if (row.get("score") or 0) < min_score:
            skipped += 1
            continue
        if accept is not None and row["realpath"] not in accept:
            skipped += 1
            continue
        ep = row["proposed"]
        shown = ep.get("display_title") or ep["name"]
        fields = {
            "episode_title": shown or None,
            "title": shown or None,
            "episode_overview": ep["overview"] or None,
            "episode_air_date": ep["air_date"] or None,
            "episode_still_path": ep["still_path"] or None,
            "metadata_source": "tmdb",
            "metadata_fetched_at": now_iso,
        }
        # Token-less files (specials) have no numbering of their own —
        # they adopt the matched episode's, moving out of "Unsorted".
        # Numbered files keep theirs, per doctrine.
        if row.get("adopt_numbering"):
            fields["season_number"] = ep["season"]
            fields["episode_number"] = ep["episode"]
        io.update_tmdb_fields(row["realpath"], fields)
        # A match to a different episode than the file's number is an
        # identity only the database knew — pin it, which also writes the
        # .nfo that carries it through a fresh import (golden rule).
        if (not row.get("adopt_numbering")
                and (ep["season"], ep["episode"])
                != (row.get("season"), row.get("episode"))):
            try:
                from krevon.episode_pins import pin
                pin(row["realpath"], ep["season"], ep["episode"], "title")
            except Exception as e:  # noqa: BLE001
                _log.warning("title-match pin failed for %s: %s",
                             row["realpath"], e)
        applied += 1
    if set_mode and applied:
        set_title_mode(derived_tag)
    return {"derived_tag": derived_tag, "applied": applied,
            "skipped": skipped, "summary": preview["summary"]}


# ---------------------------------------------------------------------
# Per-show persistence: shows confirmed as title-matched re-apply
# automatically after any future enrichment pass.
# ---------------------------------------------------------------------

def _mode_conn():
    from krevon.library_io import LibraryIO
    from krevon.db_util import connect_db
    conn = connect_db(LibraryIO().db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS episode_match_modes ("
        "  derived_tag TEXT PRIMARY KEY,"
        "  mode        TEXT NOT NULL,"
        "  updated_at  TEXT)")
    return conn


def get_title_mode_tags() -> set:
    try:
        with _mode_conn() as conn:
            return {r[0] for r in conn.execute(
                "SELECT derived_tag FROM episode_match_modes "
                "WHERE mode = 'title'").fetchall()}
    except Exception as e:  # noqa: BLE001
        _log.warning("title-mode read failed: %s", e)
        return set()


def get_numbers_mode_tags() -> set:
    """Shows the operator dismissed from the title audit: their files
    carry alternate/DVD titles on purpose, the number-matched TMDB
    data is right, stop flagging them."""
    try:
        with _mode_conn() as conn:
            return {r[0] for r in conn.execute(
                "SELECT derived_tag FROM episode_match_modes "
                "WHERE mode = 'numbers'").fetchall()}
    except Exception as e:  # noqa: BLE001
        _log.warning("numbers-mode read failed: %s", e)
        return set()


def get_filename_mode_tags() -> set:
    """Shows whose FILENAMES are the locked source of truth for
    episode titles (2026-09-27: rips carry the original
    streaming source's names — they've beaten TMDB and TVDB on the
    same day). After any enrichment pass touches such a show, the
    filename titles are re-asserted over whatever a provider wrote."""
    try:
        with _mode_conn() as conn:
            return {r[0] for r in conn.execute(
                "SELECT derived_tag FROM episode_match_modes "
                "WHERE mode = 'filename'").fetchall()}
    except Exception as e:  # noqa: BLE001
        _log.warning("filename-mode read failed: %s", e)
        return set()


def apply_filename_authority(derived_tag: str) -> Dict[str, Any]:
    """Re-assert filename titles across one show. Every row whose file
    carries a real title gets it as episode_title/title unless the
    stored title already agrees (>= 0.97 — exact or trivially close).
    When the stored title was a WHOLE different name (score < 0.6),
    the provider's overview/air-date/still presumptively describe a
    different episode and are nulled rather than left lying under the
    corrected title. Rows without an embedded title are untouched."""
    from krevon.library_io import LibraryIO
    from krevon.db_util import connect_db
    io = LibraryIO()
    now_iso = datetime.now().isoformat(timespec="seconds")
    written = 0
    with connect_db(io.db_path) as conn:
        # Only rows the enricher has already matched: stamping a brand-new
        # file 'fetched' here made the enricher skip it for good — 63
        # Office files added 2026-09-29 never got numbers or TMDB data.
        rows = conn.execute(
            "SELECT realpath, episode_title FROM library_entries "
            "WHERE category = 'shows' AND derived_tag = ? "
            "AND season_number IS NOT NULL AND episode_number IS NOT NULL",
            (derived_tag,)).fetchall()
    for realpath, stored in rows:
        ft = filename_title(realpath)
        if not ft:
            continue
        s = score_titles(ft, stored) if stored else 0.0
        if s >= 0.97:
            continue
        fields: Dict[str, Any] = {
            "episode_title": ft, "title": ft,
            "metadata_source": "filename",
            "metadata_fetched_at": now_iso,
        }
        if stored and s < 0.6:
            fields.update({"episode_overview": None,
                           "episode_air_date": None,
                           "episode_still_path": None})
        io.update_tmdb_fields(realpath, fields)
        written += 1
    return {"derived_tag": derived_tag, "written": written,
            "rows": len(rows)}


def set_title_mode(derived_tag: str, mode: str = "title") -> None:
    with _mode_conn() as conn:
        conn.execute(
            "INSERT INTO episode_match_modes (derived_tag, mode, updated_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(derived_tag) DO UPDATE SET mode = excluded.mode, "
            "updated_at = excluded.updated_at",
            (derived_tag, mode, datetime.now().isoformat(timespec="seconds")))
        conn.commit()
