"""Automatic programming genres for TV shows.

Genre TAGS (global_tags is_genre=1: sitcoms, comedy, drama, cartoons,
anime, scifi, horror, action, crime, documentary) are the buckets slots
draw from. They used to be
hand-curated lists that went stale as shows were added; this classifies
every show from provider data and keeps the tags in sync, with the
operator's override winning (2026-09-29: minimize overrides;
test cases Gilmore Girls = Drama, Nurse Jackie = Drama, Wings = Comedy).

Signals, per show:
  * Wikidata genres (P136) — the only source that separates "sitcom"
    from "comedy drama". One SPARQL request for the whole library,
    matched on P4983 (TMDB TV id).
  * TMDB details: origin country, US content rating, genres.
  * TVmaze show type (Animation, Documentary...) and genres.
  * The library's own median episode length (half-hour vs hour).

Decisions:
  * Comedy vs drama is exclusive — a show is one or the other. Comedy
    splits into Sitcom and Comedy (sketch/variety/stand-up: Portlandia).
    Exception: half-hour dramedies (You're the Worst, Better Things) are
    Comedy AND Drama, never Sitcom.
  * Sci-Fi is "Sci-Fi & Fantasy", one category.
  * Western is its own genre ("space western" stays sci-fi).
  * Anime is its own bucket (Japanese and Chinese animation — donghua
    counts); adult animation is not a cartoon — it's
    its own bucket, stacked with the show's other genres.
  * Drama is the leftover bucket: dramas already in sci-fi, horror,
    action, anime or cartoons don't also go to drama (DRAMA_LEFTOVER) —
    unless the providers explicitly call the show a drama (Beauty and
    the Beast, Buffy, Breaking Bad): then it carries Drama too.

Every show gets a confidence: 'sure', 'review' (a narrow call worth a
look) or 'judgment' (the data can't decide). The portal surfaces the
last two; the operator's pick is stored and written to the show
folder's tvshow.nfo so it survives a fresh import.
"""
from __future__ import annotations

import json
import logging
import os
import re
import statistics
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

_log = logging.getLogger("Krevon.genre_classify")

# bucket → genre tag name (existing tags keep their names)
# Sitcom vs comedy (sketch/variety/stand-up — Portlandia, not Cheers; and
# half-hour dramedies, which are Comedy + Drama) vs drama.
BUCKET_TAGS = {
    "sitcom": "sitcoms", "comedy": "comedy", "drama": "drama",
    "cartoons": "cartoons", "adult_animation": "adult_animation",
    "anime": "anime", "scifi": "scifi",
    "horror": "horror", "action": "action", "crime": "crime",
    "western": "western", "documentary": "documentary",
}
BUCKET_LABELS = {
    "sitcom": "Sitcom", "comedy": "Comedy", "drama": "Drama",
    "cartoons": "Cartoons", "adult_animation": "Adult Animation",
    "anime": "Anime", "scifi": "Sci-Fi & Fantasy",
    "horror": "Horror", "action": "Action", "crime": "Crime",
    "western": "Western",
    "documentary": "Documentary",
}
# A sitcom is neither Comedy nor Drama; a half-hour dramedy is both.
TONE_BUCKETS = ("sitcom", "comedy", "drama")
DRAMA_LEFTOVER = True
# Flag calls that rest on loose evidence as "review suggested". Measured
# on blind rounds 4-6: flags ~11-19% of shows, catches ~half the silent
# errors (27% of flagged shows were really wrong); silent error rate
# 6.3% → 3.7%. ON (2026-09-30: on whenever there is a chance tags
# could be wrong).
REVIEW_LOOSE_EVIDENCE = True
SIGNAL_TTL_DAYS = 30
from krevon import USER_AGENT as UA  # noqa: E402

_GENERIC = {"television series", "television program", "tv series",
            "television series season", "animated television series",
            "anime television series", "web series"}
_C2 = ("sitcom", "sketch", "mockumentary")
_C1 = ("comedy", "satire", "slapstick", "parody")
_D2 = ("medical drama", "police procedural", "police television drama",
       "political drama", "legal drama", "teen drama", "historical drama",
       "soap opera", "melodrama", "psychological drama")
_D1 = ("comedy drama", "comedy-drama", "drama", "crime television series",
       "western",   # a western's tone is drama (it also gets Western)
       "crime film", "detective", "thriller", "neo-noir", "tragicomedy")
_SCIFI = ("science fiction", "space opera", "star trek", "cyberpunk",
          "biopunk", "space western", "fantasy", "sword and sorcery",
          "post-apocalyptic", "dystopia")
# TMDB keywords that back up a horror call (TMDB has no TV horror genre).
_HORROR_KW = ("horror", "ghost", "haunted", "possession", "demon",
              "paranormal", "supernatural", "exorcis", "vampire", "werewolf",
              "zombie", "occult")
# TMDB keywords that make TMDB + TVmaze "Action" agreement count (both
# call Star Trek action; neither keyword list does).
# TMDB keywords that back up a crime call.
_CRIME_KW = ("detective", "police", "murder", "homicide", "investigation",
             "sheriff", "prison",
             "fbi", "serial killer", "heist", "mafia", "gangster",
             "drug dealer", "drug cartel", "drug trafficking", "organized crime",
             "mob boss", "manhunt", "bank robbery", "con artist", "cop")
# Networks whose animation is for kids (the ORIGINAL network — Samurai
# Jack's later Adult Swim season earns TMDB's TV-14).
_KIDS_NETWORKS = {"Cartoon Network", "Nickelodeon", "Disney Channel",
                  "Disney XD", "Disney Junior", "Nick Jr.", "Kids' WB",
                  "Fox Kids", "PBS Kids", "CBBC", "CBeebies", "Treehouse TV",
                  "Toon Disney", "Boomerang", "Playhouse Disney",
                  "Discovery Kids", "Qubo", "Nicktoons", "YTV", "Teletoon"}
_ACTION_KW = ("martial arts", "superhero", "bounty hunter", "secret agent",
              "spy", "espionage", "assassin", "mercenary", "gunfight",
              "shootout", "car chase", "sword fight", "vigilante",
              "special forces", "bionic", "super power", "superhuman",
              "treasure hunt", "archaeolog", "terroris")
# Strong horror keywords: enough, with TVmaze's "Supernatural", to call a
# show horror ("demon" alone isn't — Good Omens).
_HORROR_KW_STRONG = ("horror", "possession", "exorcis", "haunted",
                     "zombie", "slasher", "vampire", "werewolf")
# Comedy that isn't a sitcom: sketch, variety, stand-up, improv.
_SKETCH = ("sketch", "variety", "stand-up", "improvisational", "comedy talk",
           "panel game", "panel show", "talk show")
_HORROR = ("horror", "supernatural", "paranormal", "occult", "vampire",
           "werewolf", "ghost")
_ACTION = ("action television", "action film", "action-adventure", "superhero",
           "martial arts",
           "espionage")
_CRIME = ("police procedural", "police television drama", "detective",
          "crime television series", "crime film", "crime drama",
          "police drama")
_DOC = ("documentary", "cooking show", "reality television", "food")
_KIDS_RATINGS = {"TV-Y", "TV-Y7", "TV-Y7-FV", "TV-G", "TV-PG"}


def _conn():
    import sqlite3
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS genre_signals ("
        "  tmdb_show_id INTEGER PRIMARY KEY, wikidata TEXT, tmdb TEXT,"
        "  tvmaze TEXT, fetched_at REAL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS show_genre_class ("
        "  derived_tag TEXT PRIMARY KEY, buckets TEXT, tone TEXT,"
        "  confidence TEXT, reasons TEXT, classified_at TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS show_genre_overrides ("
        "  derived_tag TEXT PRIMARY KEY, buckets TEXT, set_at TEXT)")
    return conn


# ---------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------

def _wikidata_batch(session, tmdb_ids: List[int]):
    """Wikidata genre/instance labels per TMDB id, plus the ids whose
    query FAILED (outage, throttling) — unknown, not "no labels"."""
    out: Dict[int, List[str]] = {}
    failed: Set[int] = set()
    for i in range(0, len(tmdb_ids), 200):
        chunk = tmdb_ids[i:i + 200]
        q = ("SELECT ?tmdb ?genreLabel ?instLabel WHERE { VALUES ?tmdb { "
             + " ".join(f'"{t}"' for t in chunk)
             + " } ?show wdt:P4983 ?tmdb . "
             "OPTIONAL { ?show wdt:P136 ?genre . } "
             "OPTIONAL { ?show wdt:P31 ?inst . } "
             'SERVICE wikibase:label { bd:serviceParam wikibase:language "en". } }')
        r, why = None, ""
        for wait in (0, 5, 20, 60):
            time.sleep(wait)
            try:
                r = session.post("https://query.wikidata.org/sparql",
                                 data={"query": q}, timeout=90,
                                 headers={"User-Agent": UA,
                                          "Accept": "application/sparql-results+json"})
                if r.status_code == 200:
                    break
                why = f"HTTP {r.status_code}"
            except Exception as e:  # noqa: BLE001 — network trouble
                why, r = str(e), None
        if r is None or r.status_code != 200:
            # Transient: the cached labels stay and these shows retry
            # tomorrow (see refresh_signals).
            _log.info("genre_classify: wikidata query failed (%s); %d shows "
                      "keep their cached labels", why, len(chunk))
            failed.update(chunk)
            continue
        for b in r.json()["results"]["bindings"]:
            t = int(b["tmdb"]["value"])
            labels = out.setdefault(t, [])
            for k in ("genreLabel", "instLabel"):
                if k in b and b[k]["value"].lower() not in labels:
                    labels.append(b[k]["value"].lower())
    return out, failed


def fetch_signals(session, api_key: str,
                  tmdb_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Provider signals for TMDB TV ids: {id: {wikidata, tmdb, tvmaze}}.
    Shared by the library refresh and the offline benchmark
    (tools/genre_benchmark.py) so both see exactly the same data. A
    source that FAILED (outage, timeout) comes back None — unknown —
    so the caller can keep what it had instead of caching "nothing"."""
    wd, wd_failed = _wikidata_batch(session, tmdb_ids)
    out: Dict[int, Dict[str, Any]] = {}
    for t in tmdb_ids:
        tm, mz = {}, {}
        try:
            d = session.get(f"https://api.themoviedb.org/3/tv/{t}",
                            params={"api_key": api_key,
                                    "append_to_response":
                                    "external_ids,content_ratings,keywords"},
                            timeout=15).json()
            rating = next((x.get("rating") for x in
                           (d.get("content_ratings") or {}).get("results", [])
                           if x.get("iso_3166_1") == "US"), None)
            # Typical episode length: season 1's median. The show-level
            # fields are unreliable (Cheers' "last episode" is the
            # 98-min finale; Friends' run-time list says 48).
            runs = []
            s1 = next((x for x in d.get("seasons") or []
                       if x.get("season_number") == 1), None)
            if s1:
                sd = session.get(f"https://api.themoviedb.org/3/tv/{t}/season/1",
                                 params={"api_key": api_key}, timeout=15).json()
                runs = [e.get("runtime") for e in sd.get("episodes") or []
                        if e.get("runtime")]
            runs = runs or [r for r in (d.get("episode_run_time") or []) if r]
            last = (d.get("last_episode_to_air") or {}).get("runtime")
            tm = {"genres": [g["name"] for g in d.get("genres", [])],
                  "origin": d.get("origin_country") or [],
                  "us_rating": rating,
                  "keywords": [k["name"].lower() for k in
                               (d.get("keywords") or {}).get("results", [])],
                  # Original network first: Cartoon Network vs Adult Swim
                  # tells kids' from adult animation better than a rating.
                  "networks": [n.get("name") for n in d.get("networks") or []],
                  # Typical episode length, for callers without files.
                  "runtime": (round(statistics.median(runs)) if runs
                              else last or None)}
            tvdb = (d.get("external_ids") or {}).get("tvdb_id")
            if tvdb:
                try:
                    r = session.get("https://api.tvmaze.com/lookup/shows",
                                    params={"thetvdb": tvdb}, timeout=15)
                    if r.status_code == 200:
                        j = r.json() or {}
                        mz = {"type": j.get("type"),
                              "genres": j.get("genres") or []}
                    elif r.status_code != 404:   # 404 = TVmaze doesn't have it
                        mz = None
                except Exception as e:  # noqa: BLE001
                    _log.info("genre_classify: tvmaze for %s: %s", t, e)
                    mz = None
                time.sleep(0.5)   # TVmaze asks for <20 calls / 10 s
        except Exception as e:  # noqa: BLE001
            _log.info("genre_classify: signals for %s: %s", t, e)
            tm, mz = None, None
        out[t] = {"wikidata": None if t in wd_failed else wd.get(t, []),
                  "tmdb": tm, "tvmaze": mz}
    return out


def refresh_signals(tmdb_ids: List[int], force: bool = False) -> None:
    """Fetch provider signals for shows whose cache is missing or stale."""
    from krevon.server.api.tmdb_helper import get_tmdb_helper
    helper = get_tmdb_helper()
    if not helper.is_configured():
        return
    conn = _conn()
    try:
        cutoff = time.time() - SIGNAL_TTL_DAYS * 86400
        fresh = {r[0] for r in conn.execute(
            "SELECT tmdb_show_id FROM genre_signals WHERE fetched_at > ?",
            (cutoff,))}
        todo = [t for t in tmdb_ids if force or t not in fresh]
        if not todo:
            return
        # In chunks, so a big first-run library keeps its progress if
        # the fetch is interrupted.
        for i in range(0, len(todo), 50):
            got = fetch_signals(helper.session, helper.api_key, todo[i:i + 50])
            for t, sig in got.items():
                # A source that failed keeps its cached value, and the row
                # is dated so it's retried in a day rather than a month —
                # an outage never gets cached as "this show has no genre".
                old = conn.execute(
                    "SELECT wikidata, tmdb, tvmaze FROM genre_signals "
                    "WHERE tmdb_show_id=?", (t,)).fetchone()
                vals, partial = [], False
                for k, idx in (("wikidata", 0), ("tmdb", 1), ("tvmaze", 2)):
                    if sig[k] is None:
                        partial = True
                        vals.append(old[idx] if old else None)
                    else:
                        vals.append(json.dumps(sig[k]))
                stamp = (time.time() - (SIGNAL_TTL_DAYS - 1) * 86400
                         if partial else time.time())
                conn.execute(
                    "INSERT OR REPLACE INTO genre_signals VALUES (?,?,?,?,?)",
                    (t, *vals, stamp))
            conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------

def classify(wd: List[str], tm: Dict[str, Any], mz: Dict[str, Any],
             minutes: int) -> Dict[str, Any]:
    labels = set(wd)
    real = labels - _GENERIC
    tm_genres = tm.get("genres") or []
    mz_genres = [g.lower() for g in (mz.get("genres") or [])]
    reasons: List[str] = []

    def has(keys, pool):
        return [l for l in pool if any(k in l for k in keys)]

    # TMDB's "Animation" alone is wrong on some live-action shows
    # (Caroline in the City's animated titles); TVmaze typing the show
    # "Scripted" overrules it.
    animated = bool(has(("anim", "cartoon"), labels)) \
        or mz.get("type") == "Animation" \
        or ("Animation" in tm_genres and mz.get("type") != "Scripted")
    # Anime needs Japanese origin — or Chinese: donghua files under Anime
    # too (2026-09-30). An "anime" label on a French show
    # (Miraculous) or TVmaze's "Anime" on RWBY isn't enough.
    origin = tm.get("origin") or []
    anime = animated and (bool({"JP", "CN", "HK", "TW"} & set(origin))
                          or (not origin and any("anime" in l and "influenced" not in l
                                                 for l in labels)))
    # An "animated sitcom" label makes it adult animation (The Simpsons),
    # unless it's rated for kids (SpongeBob, Hey Arnold!, The Flintstones).
    kids_network = (tm.get("networks") or [None])[0] in _KIDS_NETWORKS
    kw_all = tm.get("keywords") or []
    sitcom_label = has(("sitcom",), real) or has(("sitcom",), kw_all)
    # Daily soaps are drama — never a dramedy, and their police/crime
    # storylines don't make them Crime (Plus belle la vie).
    # (not the 1977 sitcom called Soap, which TMDB files under "Soap")
    soap = [] if sitcom_label else has(("soap opera", "telenovela"), real) or (
        ["TMDB Soap"] if "Soap" in tm_genres else [])
    # Sport and wrestling fit no programming genre (TMDB files WWF
    # Wrestling Challenge under Drama).
    sports = mz.get("type") == "Sports" or has(
        ("sports entertainment", "professional wrestling", "sports program",
         "sports television"), list(real) + kw_all)
    # Adult Swim comedies aired on Cartoon Network (Sealab 2021, Space
    # Ghost Coast to Coast): comedy plus Adult Swim among the networks
    # is adult; so is a show Wikidata calls a sitcom (Clone High).
    swim_comedy = "Adult Swim" in (tm.get("networks") or []) and (
        "Comedy" in tm_genres or "comedy" in mz_genres)
    # Kids evidence (TMDB "Kids", a "children's" label) beats a sitcom
    # label: The Looney Tunes Show is a cartoon.
    for_kids = "Kids" in tm_genres or bool(has(("children's",), real))
    adult = animated and not anime and not (
        (kids_network or for_kids) and tm.get("us_rating") != "TV-MA"
        and not (sitcom_label and not for_kids) and not swim_comedy) and (
        swim_comedy
        or tm.get("us_rating") in ("TV-14", "TV-MA")
        or "adult animation" in (tm.get("keywords") or [])
        or (bool(sitcom_label)
            and tm.get("us_rating") not in ("TV-Y", "TV-Y7", "TV-Y7-FV", "TV-G")))
    buckets: List[str] = []
    if anime:
        buckets.append("anime")
        reasons.append("Chinese animation (donghua)" if "JP" not in origin
                       and {"CN", "HK", "TW"} & set(origin) else "Japanese animation")
    elif animated and not adult:
        buckets.append("cartoons")
        reasons.append(f"animated, rated {tm.get('us_rating') or 'unrated'}")
    elif adult:
        reasons.append(f"adult animation ({tm.get('us_rating') or 'animated sitcom'})"
                       " — not a cartoon")
    # TVmaze's show type outranks TMDB's loose "Reality" (Whose Line is
    # Variety, not a documentary).
    mz_type = mz.get("type")
    doc_labels = [l for l in has(_DOC, real)
                  if "pseudo" not in l and "mock" not in l]
    documentary = not has(("talk show",), real) and bool(doc_labels) \
        or mz_type in ("Documentary", "Reality") \
        or (mz_type not in ("Variety", "Talk Show", "Game Show", "Scripted",
                            "Animation", "Panel Show")
            and not has(("talk show",), real)   # Die Harald Schmidt Show
            and any(g in tm_genres for g in ("Documentary", "Reality"))) \
        or ("Documentary" in tm_genres and ("Kids" in tm_genres
                                            or "educational" in (tm.get("keywords") or []))) \
        or ("Kids" in tm_genres and "educational" in (tm.get("keywords") or []))
    if documentary and not animated:
        buckets.append("documentary")
        reasons.append("Documentary: " + (
            doc_labels or ([f"TVmaze {mz_type}"] if mz_type in ("Documentary", "Reality")
                           else ["TMDB Documentary/educational"]))[0])
    # Kids' cartoons and anime are their own programming lane — a
    # Sailor Moon or Wacky Races in an "action" slot is wrong.
    kid_lane = anime or (animated and not adult)
    horror_kw = has(_HORROR_KW, kw_all)
    crime_kw = has(_CRIME_KW, kw_all)
    strong_drama = has(_D2, real)
    # Which source put each bucket there — sketch shows drop TVmaze-only
    # genres below (Robot Chicken isn't sci-fi).
    source: Dict[str, str] = {}
    for bucket, keys, mz_keys in (("scifi", _SCIFI, ("science-fiction",)),
                                  ("horror", _HORROR, ("horror",)),
                                  ("action", _ACTION, ()),
                                  ("crime", _CRIME, ("crime",))):
        if kid_lane:
            break
        # TVmaze tags "Action" liberally (CSI, Rome); only Wikidata's
        # specific action labels count on their own.
        hit = has(keys, real)
        mz_hit = [k for k in mz_keys if k in mz_genres]
        # Wikidata's generic "X television series" labels are where the
        # wrong ones turn up (Bones "horror television series", Borgen
        # "crime television series", Futurama "action television
        # series"): alone, one needs another source to back it. Specific
        # labels ("police procedural", "occult detective fiction") stand.
        # ("detective television series" is specific enough: Nancy Drew)
        generic = [l for l in hit if re.search(r"television (series|program)|film$", l)
                   and "detective" not in l]
        if hit and len(hit) == len(generic) == 1 and not mz_hit:
            backed = {"horror": bool(horror_kw),
                      "crime": "Crime" in tm_genres or bool(crime_kw),
                      "action": "Action & Adventure" in tm_genres
                                or "action" in mz_genres,
                      "scifi": True}[bucket]
            if not backed:
                reasons.append(f"Wikidata alone says {hit[0]} — not counted")
                hit = []
        # TVmaze alone calls Jane the Virgin crime and Get Smart sci-fi:
        # its crime/science-fiction genres need TMDB to agree.
        if mz_hit and not hit and bucket in ("crime", "scifi"):
            backed = ("Crime" in tm_genres or bool(crime_kw)) if bucket == "crime" \
                else "Sci-Fi & Fantasy" in tm_genres
            if not backed:
                reasons.append(f"only TVmaze says {mz_hit[0]} — not counted")
                mz_hit = []
        if soap and bucket == "crime" and not hit:
            mz_hit = []
        if hit or mz_hit:
            buckets.append(bucket)
            source[bucket] = ("wikidata-generic" if hit and hit == generic
                              else "wikidata" if hit else "tvmaze")
            reasons.append(f"{BUCKET_LABELS[bucket]}: "
                           + (hit[0] if hit else f"TVmaze {mz_hit[0]}"))
    # Two loose sources agreeing is a real signal where one alone isn't:
    # TVmaze's "Action"/"Fantasy" and TMDB's genres are each too loose
    # (TVmaze calls CSI action; TMDB files Saving Hope under Sci-Fi &
    # Fantasy).
    if not kid_lane:
        action_kw = has(_ACTION_KW, kw_all)
        strong_hk = has(_HORROR_KW_STRONG, kw_all)
        for bucket, why in (
                # The keyword is what separates Burn Notice from Star Trek;
                # animated shows and shows TMDB has no keywords for at all
                # (Primal, Street Hawk) go on the agreement alone.
                ("action", ["TMDB + TVmaze action"
                            + (f", TMDB keyword {action_kw[0]}" if action_kw else "")]
                 if (action_kw or animated or not kw_all)
                 and "Action & Adventure" in tm_genres
                 and "action" in mz_genres else []),
                ("scifi", ["TMDB + TVmaze fantasy"]
                 if "Sci-Fi & Fantasy" in tm_genres and "fantasy" in mz_genres
                 and not strong_drama and "horror" not in buckets else []),
                ("horror", [f"TVmaze supernatural + TMDB keyword {strong_hk[0]}"]
                 if "supernatural" in mz_genres and strong_hk
                 and tm.get("us_rating") not in ("TV-Y", "TV-Y7", "TV-Y7-FV", "TV-G")
                 and "Family" not in tm_genres else []),
                ("crime", [f"TMDB Crime + keyword {crime_kw[0]}"]
                 if "Crime" in tm_genres and crime_kw else [])):
            if bucket == "crime" and soap:
                continue
            if why and bucket not in buckets:
                buckets.append(bucket)
                source[bucket] = "agree"
                reasons.append(f"{BUCKET_LABELS[bucket]}: {why[0]}")

    comedic = bool(has(_C1 + _C2, real)) or "comedy" in mz_genres or "Comedy" in tm_genres
    # Western (its own genre, for a western block). Any source
    # will do — none of them misuse it — but a "space western" is sci-fi
    # (Firefly, The Mandalorian), not a western.
    # A "contemporary"/"neo" western label alone (Breaking Bad) needs
    # TMDB or TVmaze to agree (Justified, Longmire do).
    other_western = (["TMDB Western"] if "Western" in tm_genres else []) \
        or (["TVmaze Western"] if "western" in mz_genres else [])
    western = [l for l in real if "western" in l and "space western" not in l
               and not (("contemporary" in l or "neo" in l) and not other_western)] \
        or other_western
    # TMDB's Western alone on a comedy (Hey Dude, a kids' sitcom on a
    # dude ranch) isn't a western.
    if western == ["TMDB Western"] and comedic and not has(("drama",), real):
        western = []
    if western and not kid_lane:
        buckets.append("western")
        reasons.append(f"Western: {western[0]}")

    # Fallback when Wikidata carries no genre-bearing label ("anthology
    # series" and "fantasy" say nothing about a slot) and nothing else
    # filed the show: TMDB's genre list and keywords. TMDB's "Sci-Fi &
    # Fantasy" goes to sci-fi. A show Wikidata does describe (Saving
    # Hope = "medical drama") never falls through here.
    described = bool(has(_C1 + _C2 + _D1 + _D2 + _SCIFI + _HORROR + _ACTION
                         + _CRIME + _DOC, real))
    # (Whether or not TVmaze already filed something: Witchblade has no
    # Wikidata genres, TVmaze says Crime, TMDB says Sci-Fi & Fantasy.)
    fallback = not kid_lane and not described
    if fallback:
        kw = tm.get("keywords") or []
        for bucket, why in (
                ("horror", has(("horror", "ghost", "haunted"), kw)
                 if tm.get("us_rating") not in ("TV-Y", "TV-Y7", "TV-Y7-FV", "TV-G")
                 and "Family" not in tm_genres else []),   # Julie and the Phantoms
                # TMDB has no TV horror genre, so horror anthologies land
                # in its Sci-Fi & Fantasy (Masters of Horror); and a
                # documentary isn't sci-fi (Teletubbies).
                ("scifi", ["TMDB Sci-Fi & Fantasy"] if "Sci-Fi & Fantasy" in tm_genres
                 and not {"horror", "documentary"} & set(buckets) else []),
                # TMDB's "Crime" alone is loose (Gran Hotel, a period drama)
                ("crime", ["TMDB Crime"] if "Crime" in tm_genres and not soap
                 and (crime_kw or "crime" in mz_genres) else [])):
            if why and bucket not in buckets:
                buckets.append(bucket)
                reasons.append(f"{BUCKET_LABELS[bucket]}: {why[0]}"
                               + ("" if why[0].startswith(("TMDB", "TVmaze"))
                                  else " (TMDB keyword)"))

    # Sketch, variety, stand-up, comedy talk: Comedy, never a sitcom.
    # Wikidata labels, TMDB keywords, or TVmaze's show type.
    # Whole keywords only ("improv" is inside "home improvement").
    sketch = has(_SKETCH, real) or [k for k in kw_all if k in (
        "sketch", "sketch comedy", "variety show", "variety", "stand-up comedy",
        "late night", "late night talk show",
        "talk show", "improv", "improvisation", "improv comedy")] \
        or ([f"TVmaze {mz_type}"] if (mz_type in ("Variety", "Talk Show", "Panel Show")
            # an anthology drama TVmaze types "Variety" isn't sketch comedy
            and not ("drama" in mz_genres and "Drama" in tm_genres))
            or (mz_type == "Game Show" and "comedy" in mz_genres) else []) \
        or (["TMDB Talk + Comedy"] if {"Talk", "Comedy"} <= set(tm_genres)
            and "Drama" not in tm_genres else []) \
        or [k for k in kw_all if k in ("prank", "hidden camera", "panel show")] \
        or ([f"TVmaze {mz_type} + Comedy"] if mz_type in ("News", "Reality")
            and "comedy" in mz_genres and not has(_DOC, real) else []) \
        or (["mockumentary spoof"] if has(("mockumentary",), list(real) + kw_all)
            and [k for k in kw_all if k in ("parody", "spoof")] else [])

    # Half-hour dramedies ("sadcoms": You're the Worst, Better Things,
    # Nurse Jackie) are both — Comedy (not a sitcom) and Drama. No
    # separate category; a sitcom label anywhere keeps it a sitcom.
    # (The TMDB+TVmaze agreement path skips kids' shows: Pete & Pete.)
    dramedy_why = has(("comedy drama", "comedy-drama", "tragicomedy", "dramedy"), real) or (
        ["TMDB and TVmaze: comedy and drama"]
        if {"Comedy", "Drama"} <= set(tm_genres)
        and {"comedy", "drama"} <= set(mz_genres)
        and tm.get("us_rating") not in ("TV-Y", "TV-Y7", "TV-Y7-FV", "TV-G")
        and not {"Kids", "Family"} & set(tm_genres) else [])
    # A Wikidata sitcom label always blocks it; a TMDB "sitcom" keyword
    # only when the dramedy evidence is just TMDB+TVmaze agreeing
    # (Family Ties), not a Wikidata comedy-drama label (Fleabag).
    wd_dramedy = has(("comedy drama", "comedy-drama", "tragicomedy", "dramedy"), real)
    dramedy = (dramedy_why and not soap and not animated and not (set(buckets) - {"crime"})
               and minutes and minutes <= 38 and not has(("sitcom",), real)
               and not (sitcom_label and not wd_dramedy)
               and not sketch)

    # A genre show the providers explicitly call a drama carries Drama
    # too (Beauty and the Beast is sci-fi/fantasy AND a drama).
    # Only a label that says "drama" counts — "police procedural" or
    # "science fiction" alone keeps a show single-genre. Never for
    # kids' cartoons or anime.
    kids_rated = tm.get("us_rating") in ("TV-Y", "TV-Y7", "TV-Y7-FV")
    # A show filed under a genre only on loose evidence (two loose
    # sources agreeing, TVmaze backed by TMDB) that TMDB and TVmaze both
    # call a drama keeps Drama: K-dramas with a fantasy twist (Marry My
    # Husband) are dramas first.
    weak_genre = buckets and not animated and all(
        source.get(b) in ("agree", "tvmaze") for b in buckets if b in source)
    both_drama = ["TMDB + TVmaze drama"] if weak_genre and "Drama" in tm_genres \
        and "drama" in mz_genres else []
    # K-dramas (and Chinese/Taiwanese/Thai series) are dramas first, fantasy
    # twist or not (Extraordinary You, See You in My 19th Life).
    asian_drama = [o for o in (tm.get("origin") or []) if o in ("KR", "CN", "TW", "TH")]
    if asian_drama and not animated and ("Drama" in tm_genres or "drama" in mz_genres):
        both_drama = both_drama or [f"{asian_drama[0]} drama series"]
    # "Japanese television drama"/"K-drama" just mean a scripted series
    # (Ultraman), not a drama.
    hour_long = bool(minutes and minutes > 38)
    called_drama = [] if kid_lane or kids_rated or animated else [
        l for l in real if (("drama" in l and ("comedy" not in l or hour_long))
                            or any(k in l for k in ("soap opera", "telenovela")))
        and not re.search(r"(japanese|korean|taiwanese|chinese|thai) television drama"
                          r"|\b[jkc]-drama|\bdorama\b", l)] or both_drama

    tone, confidence = None, "sure"
    tie_settled = False
    if soap and not sketch and not kid_lane:
        tone = "drama"
        reasons.append(f"Drama: soap ({soap[0]})")
    elif sketch and comedic and not kid_lane and not sitcom_label \
            and not (documentary and "comedy" not in mz_genres):
        tone = "sketch"
        if "documentary" in buckets:   # Rick Mercer, Nathan for You
            buckets.remove("documentary")
        for b in [b for b, src in source.items() if src == "tvmaze"]:
            buckets.remove(b)
            reasons.append(f"{BUCKET_LABELS[b]} dropped — only TVmaze says so "
                           "for a sketch show")
        buckets.append("comedy")
        reasons.append(f"Comedy, not a sitcom: {sketch[0]}")
    elif dramedy:
        tone = "dramedy"
        buckets += ["comedy", "drama"]
        reasons.append(f"Comedy + Drama: half-hour dramedy ({dramedy_why[0]}, "
                       f"{minutes}-min episodes)")
    elif not (anime or (animated and not adult) or "documentary" in buckets):
        cs = ds = 0
        why = []
        for l in real:
            if "horror" in l:
                continue   # "comedy horror" files under Horror, not sitcoms
            if any(k in l for k in _D2): ds += 2; why.append(l)
            elif "sitcom" in l and animated:   # "animated sitcom" beats "teen drama" (Clone High)
                cs += 3; why.append(l)
            elif any(k in l for k in _C2): cs += 2; why.append(l)
            elif any(k in l for k in _D1): ds += 1; why.append(l)
            elif any(k in l for k in _C1): cs += 1; why.append(l)
        if not why:   # Wikidata silent on tone — TVmaze as a backup
            c, d = "comedy" in mz_genres, "drama" in mz_genres
            cs, ds = int(c), int(d)
            why = [f"TVmaze {g}" for g in ("comedy", "drama")
                   if g in mz_genres]
        if not why and fallback and not buckets:   # …and TMDB's, when the episode length agrees
            c, d = "Comedy" in tm_genres, "Drama" in tm_genres
            if c != d and minutes and ((c and minutes <= 38) or (d and minutes > 38)):
                cs, ds = int(c), int(d)
                why = ["TMDB " + ("Comedy" if c else "Drama")
                       + f", {minutes}-min episodes"]
        if cs != ds:
            tone = "comedy" if cs > ds else "drama"
            reasons.append(f"{tone.capitalize()}: {'; '.join(why[:3])}")
            if abs(cs - ds) == 1 and min(cs, ds) > 0:
                confidence = "review"
                reasons.append("narrow comedy/drama call")
        elif cs:   # tie — episode length decides
            if minutes and not 28 <= minutes <= 38:
                tone = "drama" if minutes > 38 else "comedy"
                tie_settled = True
                reasons.append(f"{tone.capitalize()}: comedy/drama tie "
                               f"settled by {minutes}-min episodes")
            elif minutes and not (set(buckets) - {"crime"}) and not animated and not soap:
                # Equally comedy and drama at half-hour length is what a
                # dramedy is (High Maintenance).
                tone = "dramedy"
                buckets += ["comedy", "drama"]
                confidence = "review"
                reasons.append(f"Comedy + Drama: comedy/drama tie "
                               f"({'; '.join(why[:3])}), {minutes}-min episodes")
            else:
                confidence = "judgment"
                reasons.append(f"comedy/drama tie ({'; '.join(why[:3])}) "
                               f"that {minutes}-min episodes can't settle")
        # A genre show only gets Sitcom on solid comedy evidence.
        # Comedy-horror files under Horror (Ash vs Evil Dead) unless
        # Wikidata calls it a sitcom outright (What We Do in the Shadows);
        # a lone loose comedy label that TMDB doesn't back up (RWBY,
        # Aeon Flux) isn't enough; Red Dwarf and The Good Place, which
        # TMDB also files under Comedy, stay sitcoms.
        # A K-drama (or Chinese/Taiwanese/Thai series) the data can't place
    # on the comedy/drama line is a drama (Angel's Last Mission: Love).
    asian_live = [o for o in origin if o in ("KR", "CN", "TW", "TH")] and not animated
    if tone is None and asian_live and not sketch and (
            "Drama" in tm_genres or "drama" in mz_genres):
        tone = "drama"
        if confidence == "judgment":
            confidence = "sure"
        reasons.append("Drama: a Korean/Chinese/Taiwanese/Thai drama series")
    if tone == "comedy" and buckets and not sitcom_label:
            if "horror" in buckets and not ({"Kids", "Family"} & set(tm_genres)):
                tone = None
                reasons.append("comedy-horror files under Horror, not Sitcom")
            elif cs < 2 and "Comedy" not in tm_genres:
                tone = None
                reasons.append("one loose comedy label — not enough to add "
                               "Sitcom to a genre show")
            elif cs < 2 and "action" in buckets and not animated:
                # Camp action (Batman '66) isn't a sitcom; animated action
                # comedies (Harley Quinn) are.
                tone = None
                reasons.append("live-action action show with only loose "
                               "comedy labels — not a sitcom")
    east_asian = [o for o in origin if o in ("KR", "CN", "TW", "TH")]
    # ("romantic comedy" alone isn't enough: Love, American Style is an
    # American comedy anthology)
    romance = has(("drama",), real) \
        or (["TVmaze Drama"] if "drama" in mz_genres else []) \
        or ([f"{east_asian[0]} series"] if east_asian else [])
    romcom_drama = False
    if tone == "comedy" and minutes > 45 and not sitcom_label and romance and not animated:
        # An hour-long romantic comedy / comedy-drama is a drama — the
        # Gilmore Girls rule (K-drama rom-coms: Boys Over Flowers).
        tone, romcom_drama = "drama", True
        reasons.append(f"{minutes}-min romantic comedy/comedy-drama "
                       f"({romance[0]}) — Drama")
    if tone == "comedy" and minutes > 38 and not sitcom_label:
        # A plain hour-long comedy is not a sitcom; file it as Comedy and ask.
        buckets.append("comedy")
        confidence = "review"
        reasons.append(f"{minutes}-min episodes — comedy, but not a sitcom")
    elif tone == "comedy":
        buckets.append("sitcom")
        if "horror" in buckets and confidence == "sure":
            confidence = "review"
            reasons.append("files under both Sitcom and Horror — "
                           "a sitcom slot may not want it")
    elif tone == "drama" and not animated and (
            not (DRAMA_LEFTOVER and buckets) or called_drama or romcom_drama):
        buckets.append("drama")
        if buckets != ["drama"] and called_drama:
            reasons.append(f"Drama as well: {called_drama[0]}")
    # Calibrated on blind rounds 4-6: calls resting on loose evidence were
    # wrong 25-42% of the time vs ~3% otherwise. When such evidence put
    # a genre on the show — two loose sources agreeing, TVmaze alone, or
    # a comedy/drama tie settled only by episode length — ask the owner
    # to glance at it ("review suggested") instead of filing it silently.
    shaky = [BUCKET_LABELS[b] for b, src in source.items()
             if b in buckets and src in ("agree", "tvmaze")]
    if tie_settled and set(buckets) & {"sitcom", "comedy", "drama"}:
        shaky.append("comedy/drama tie")
    if REVIEW_LOOSE_EVIDENCE and shaky and confidence == "sure":
        confidence = "review"
        reasons.append("rests on loose evidence (" + ", ".join(shaky)
                       + ") — worth a glance")
    if sports:
        buckets = []
        confidence = "judgment"
        reasons.append("sport/wrestling — no programming genre fits")
    # Adult animation is its own lane (an Adult Swim-style block).
    # Added last so it stacks with the show's other genres (Archer is
    # also Sitcom and Action) without counting as a "genre show" above.
    if adult:
        buckets.append("adult_animation")
    if not buckets and confidence == "sure":
        confidence = "judgment"
        reasons.append("no usable genre data from Wikidata, TMDB or TVmaze")
    return {"buckets": buckets, "tone": tone, "confidence": confidence,
            "reasons": reasons}


def _show_rows(conn) -> List[Dict[str, Any]]:
    out = []
    for tag, title, sid in conn.execute(
            "SELECT derived_tag, MAX(show_title), MAX(tmdb_show_id) "
            "FROM library_entries WHERE category='shows' "
            "AND tmdb_show_id IS NOT NULL GROUP BY derived_tag").fetchall():
        d = [r[0] for r in conn.execute(
            "SELECT duration FROM library_entries WHERE derived_tag=? "
            "AND season_number > 0 AND duration > 300", (tag,))]
        out.append({"tag": tag, "title": title or tag, "tmdb": int(sid),
                    "minutes": round(statistics.median(d) / 60) if d else 0})
    return out


def run(refresh: bool = True, sync_tags: bool = True) -> Dict[str, Any]:
    """Classify every show; store results; sync genre tag membership."""
    conn = _conn()
    shows = _show_rows(conn)
    conn.close()
    if refresh:
        refresh_signals([s["tmdb"] for s in shows])
    conn = _conn()
    tally = {"sure": 0, "review": 0, "judgment": 0, "overridden": 0}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        overrides = {r[0]: json.loads(r[1]) for r in conn.execute(
            "SELECT derived_tag, buckets FROM show_genre_overrides")}
        for s in shows:
            sig = conn.execute(
                "SELECT wikidata, tmdb, tvmaze FROM genre_signals "
                "WHERE tmdb_show_id=?", (s["tmdb"],)).fetchone()
            wd, tm, mz = ([], {}, {}) if not sig else (
                json.loads(sig[0] or "[]"), json.loads(sig[1] or "{}"),
                json.loads(sig[2] or "{}"))
            c = classify(wd, tm, mz, s["minutes"])
            conn.execute(
                "INSERT OR REPLACE INTO show_genre_class VALUES (?,?,?,?,?,?)",
                (s["tag"], json.dumps(c["buckets"]), c["tone"],
                 c["confidence"], json.dumps(c["reasons"]), now))
            if s["tag"] in overrides:
                tally["overridden"] += 1
            else:
                tally[c["confidence"]] += 1
        conn.commit()
    finally:
        conn.close()
    if sync_tags:
        tally["tag_changes"] = sync_genre_tags()
    return tally


def unsorted_shows() -> int:
    """How many shows are matched to TMDB and not classified yet. The
    genre agent asks this on every pass, so a newly added library is
    sorted within minutes instead of at the next daily run (decision
    2026-11-28: channels that draw on genres are no use on a new server
    until its shows are in them)."""
    conn = _conn()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM (SELECT derived_tag FROM library_entries "
            " WHERE category='shows' AND tmdb_show_id IS NOT NULL "
            "   AND derived_tag IS NOT NULL GROUP BY derived_tag) s "
            "WHERE s.derived_tag NOT IN "
            "      (SELECT derived_tag FROM show_genre_class)").fetchone()[0]
    finally:
        conn.close()


def effective(conn, derived_tag: str) -> Dict[str, Any]:
    """What the show is filed under now: the override if set, else the
    automatic classification."""
    ov = conn.execute("SELECT buckets FROM show_genre_overrides "
                      "WHERE derived_tag=?", (derived_tag,)).fetchone()
    cl = conn.execute("SELECT buckets, tone, confidence, reasons "
                      "FROM show_genre_class WHERE derived_tag=?",
                      (derived_tag,)).fetchone()
    auto = {"buckets": json.loads(cl[0]) if cl else [],
            "tone": cl[1] if cl else None,
            "confidence": cl[2] if cl else None,
            "reasons": json.loads(cl[3]) if cl else []}
    if ov:
        return {**auto, "buckets": json.loads(ov[0]), "source": "override",
                "auto_buckets": auto["buckets"]}
    return {**auto, "source": "auto", "auto_buckets": auto["buckets"]}


# ---------------------------------------------------------------------
# Genre tags
# ---------------------------------------------------------------------

def sync_genre_tags() -> int:
    """Make each genre tag's show membership match the effective
    classification. Returns rules added + removed."""
    from krevon.tags_io import TagsIO
    tio = TagsIO()
    conn = _conn()
    changes = 0
    try:
        tags = {r["name"]: r["id"] for r in conn.execute(
            "SELECT id, name FROM global_tags WHERE is_genre=1")}
        for bucket, name in BUCKET_TAGS.items():
            if name not in tags:
                tags[name] = tio.create_tag(name=name, is_genre=True)
        system = {r["name"]: r["id"] for r in conn.execute(
            "SELECT id, name FROM global_tags WHERE is_system=1")}
        want: Dict[str, Set[str]] = {n: set() for n in BUCKET_TAGS.values()}
        # Every show that was classified, and every show the owner filed
        # by hand. The second half matters on a server without a TMDB
        # key: no show is ever classified there, so a genre picked by
        # hand was saved and then taken out again by this very sync
        # (found 2026-11-28 while making the starter pack).
        filed = [r[0] for r in conn.execute(
            "SELECT derived_tag FROM show_genre_class "
            "UNION SELECT derived_tag FROM show_genre_overrides")]
        for tag in filed:
            for b in effective(conn, tag)["buckets"]:
                if b in BUCKET_TAGS and tag in system:
                    want[BUCKET_TAGS[b]].add(system[tag])
        for name, gid in tags.items():
            if name not in want:
                continue
            have = {r["ref_value"]: r["id"] for r in conn.execute(
                "SELECT id, ref_value FROM global_tag_membership_rules "
                "WHERE tag_id=? AND rule_type='tag_ref'", (gid,))}
            for ref in want[name] - set(have):
                tio.add_rule(gid, rule_type="tag_ref", ref_value=ref)
                changes += 1
            for ref in set(have) - want[name]:
                tio.remove_rule(gid, have[ref])
                changes += 1
    finally:
        conn.close()
    try:
        from krevon.genres import GenreCatalog
        GenreCatalog.reload()
    except Exception as e:  # noqa: BLE001
        _log.warning("genre_classify: catalog reload failed: %s", e)
    return changes


# ---------------------------------------------------------------------
# Overrides (+ tvshow.nfo so they survive a fresh import)
# ---------------------------------------------------------------------

def show_folder(conn, derived_tag: str) -> Optional[str]:
    paths = [r[0] for r in conn.execute(
        "SELECT realpath FROM library_entries WHERE derived_tag=? "
        "AND category='shows'", (derived_tag,))]
    if not paths:
        return None
    common = os.path.commonpath(paths)
    if os.path.isfile(common):
        common = os.path.dirname(common)
    # A season folder isn't the show folder.
    if re.match(r"(?i)^(s\d+|season.*|series.*|specials?)$",
                os.path.basename(common)):
        common = os.path.dirname(common)
    return common


def set_override(derived_tag: str, buckets: Optional[List[str]]) -> Dict[str, Any]:
    """Set (or with None, clear) the operator's programming genres."""
    buckets = [b for b in (buckets or []) if b in BUCKET_TAGS] \
        if buckets is not None else None
    conn = _conn()
    try:
        if buckets is None:
            conn.execute("DELETE FROM show_genre_overrides WHERE derived_tag=?",
                         (derived_tag,))
        else:
            conn.execute(
                "INSERT OR REPLACE INTO show_genre_overrides VALUES (?,?,?)",
                (derived_tag, json.dumps(buckets),
                 datetime.now(timezone.utc).isoformat(timespec="seconds")))
        conn.commit()
        folder = show_folder(conn, derived_tag)
    finally:
        conn.close()
    if folder:
        _write_tvshow_nfo(folder, buckets)
    sync_genre_tags()
    conn = _conn()
    try:
        return effective(conn, derived_tag)
    finally:
        conn.close()


def catalog_edits_to_overrides(payload: Dict[str, Any]) -> Dict[str, List[str]]:
    """The Genres page saves whole membership lists. For the genres the
    classifier owns, turn each show added or removed there into that
    show's override, so the next classification run keeps the edit
    instead of reverting it. Returns {derived_tag: new buckets}; call
    BEFORE the catalog is replaced (it diffs against the current one)."""
    from krevon.genres import GenreCatalog
    owned = {tag: b for b, tag in BUCKET_TAGS.items()}
    current = GenreCatalog.all()
    changed: Dict[str, Set[str]] = {}
    conn = _conn()
    try:
        for name, bucket in owned.items():
            if name not in payload or name not in current:
                continue
            before = set(current[name].shows)
            after = set((payload.get(name) or {}).get("shows") or [])
            for show in before ^ after:
                bs = changed.setdefault(show, set(effective(conn, show)["buckets"]))
                if show in after:
                    bs.add(bucket)
                else:
                    bs.discard(bucket)
    finally:
        conn.close()
    return {show: [b for b in BUCKET_TAGS if b in bs] for show, bs in changed.items()}


_NFO_TAG = "krevon_genre"


def _write_tvshow_nfo(folder: str, buckets: Optional[List[str]]) -> None:
    """tvshow.nfo is Kodi/Jellyfin's show-level file. Our override rides
    in <krevon_genre> elements (plus standard <genre> for other tools);
    an existing file keeps everything else it holds."""
    path = os.path.join(folder, "tvshow.nfo")
    root = None
    if os.path.exists(path):
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            _log.warning("genre_classify: %s isn't XML — leaving it alone", path)
            return
    if root is None:
        if buckets is None:
            return
        root = ET.Element("tvshow", generator="krevon")
    for el in list(root):
        if el.tag == _NFO_TAG or (el.tag == "genre" and el.get("source") == "krevon"):
            root.remove(el)
    for b in buckets or []:
        ET.SubElement(root, _NFO_TAG).text = b
        g = ET.SubElement(root, "genre", source="krevon")
        g.text = BUCKET_LABELS[b]
    ET.indent(root)
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                 + ET.tostring(root, encoding="utf-8") + b"\n")
    os.replace(tmp, path)


def import_nfo_overrides() -> int:
    """On a fresh library, adopt overrides recorded in tvshow.nfo files."""
    conn = _conn()
    n = 0
    try:
        have = {r[0] for r in conn.execute(
            "SELECT derived_tag FROM show_genre_overrides")}
        for (tag,) in conn.execute("SELECT DISTINCT derived_tag FROM "
                                   "library_entries WHERE category='shows'").fetchall():
            if tag in have:
                continue
            folder = show_folder(conn, tag)
            p = os.path.join(folder, "tvshow.nfo") if folder else None
            if not p or not os.path.exists(p):
                continue
            try:
                vals = [e.text for e in ET.parse(p).getroot().iter(_NFO_TAG)
                        if e.text in BUCKET_TAGS]
            except ET.ParseError:
                continue
            if vals:
                conn.execute("INSERT INTO show_genre_overrides VALUES (?,?,?)",
                             (tag, json.dumps(vals),
                              datetime.now(timezone.utc).isoformat(timespec="seconds")))
                n += 1
        conn.commit()
    finally:
        conn.close()
    return n


def needs_attention(conn) -> Dict[str, Dict[str, Any]]:
    """Shows the portal should surface: judgment/review without an override."""
    out = {}
    try:
        ov = {r[0] for r in conn.execute("SELECT derived_tag FROM show_genre_overrides")}
        for r in conn.execute("SELECT derived_tag, confidence, reasons "
                              "FROM show_genre_class WHERE confidence != 'sure'"):
            if r[0] not in ov:
                out[r[0]] = {"confidence": r[1], "reasons": json.loads(r[2])}
        # A show TMDB never matched is never classified — without this it
        # would sit silently outside every genre on a stranger's install.
        classified = {r[0] for r in conn.execute(
            "SELECT derived_tag FROM show_genre_class")}
        for (tag,) in conn.execute(
                "SELECT derived_tag FROM library_entries WHERE category='shows' "
                "GROUP BY derived_tag HAVING MAX(tmdb_show_id) IS NULL"):
            if tag not in ov and tag not in classified:
                out[tag] = {"confidence": "judgment", "reasons": [
                    "not matched to TMDB yet — set the show's TMDB ID (or pick "
                    "its genres) so it can be filed"]}
    except Exception:  # noqa: BLE001 — tables not created yet
        pass
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-sync", action="store_true")
    ap.add_argument("--no-refresh", action="store_true")
    a = ap.parse_args()
    print(run(refresh=not a.no_refresh, sync_tags=not a.no_sync))
