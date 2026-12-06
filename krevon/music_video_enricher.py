"""Music-video info enricher — IMVDb (+ MusicBrainz) → MTV-style strap data.

Parallels music_enricher.py (audio/MusicBrainz) and metadata/enricher.py
(TV/TMDB), scoped to "fill the MTV lower-third": Song, Artist, Director,
Label, Year. Two sources because neither covers the full set:

  * IMVDb  (imvdb.com)   — director (via ?include=credits), video year,
                           canonical artist + song title, imvdb video id.
                           Needs a free app key (server_conf.imvdb_api_key);
                           sent as the IMVDB-APP-KEY header.
  * Discogs (discogs.com)— album + record label (PRIMARY source; one fast
                           authenticated call, broad commercial coverage).
                           Free personal access token (server_conf.discogs_token).
  * MusicBrainz          — album/label/year FALLBACK when Discogs has no
                           token or comes up blank. Slower + flakier from the
                           NAS, and biased toward compilation appearances, so
                           it's strictly right-or-blank (artist-credit gated).

Classification falls out of enrichment: a confident match (parsed
artist+title vs. what the source returns) flags the row as a music video
(mv_is_music_video=1) → eligible for the strap. No match → 0 (an MTV
special / interstitial) → no strap. A manual mv_override (1/0) always wins
and is never clobbered by re-enrichment.

Filenames in the wild (Other/MTV): "NNN - Artist - Song (cruft).mp4" —
e.g. "003 - The Police - Every Breath You Take (Official Music Video).mp4".
parse_music_video_filename() handles the index prefix, the ` - ` split,
trailing rip-cruft in (parens)/[brackets], and odd unicode.

Results cached under runtime/imvdb_cache/ (IMVDb) + the existing
runtime/musicbrainz_cache/ (label/year), so re-runs don't re-hit the APIs.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

try:
    import requests
except Exception:  # noqa: BLE001
    requests = None  # type: ignore

_log = logging.getLogger("Krevon.music_video_enricher")

_IMVDB_BASE = "https://imvdb.com/api/v1"
from krevon import USER_AGENT as _UA  # noqa: E402
_CACHE_DIR = os.path.join("runtime", "imvdb_cache")
# IMVDb allows 1000 req/min; we self-throttle gently anyway + cache hard.
_MIN_INTERVAL_SECONDS = 0.2
_lock = threading.Lock()
_last_call = [0.0]

# Confidence gate: parsed artist+title vs. source's returned artist+title.
# Below this, we DON'T classify as a music video (avoids strapping an MTV
# special that happened to fuzzy-hit something).
_MATCH_THRESHOLD = 0.62

# Trailing (parenthetical)/[bracketed] groups whose inner text matches any
# of these get stripped as YouTube-rip cruft; non-matching groups (real
# title parts like "(Are Made Of This)") are kept.
_CRUFT_RE = re.compile(
    r"\b(official|music\s*video|video|hd|4k|uhd|remaster(ed)?|"
    r"version|audio|lyric|lyrics|explicit|clean|closed[\s-]*caption(ed)?|"
    r"uncensored|alternate|live|remix|edit|widescreen|restored|"
    r"hq|full|extended|director'?s\s*cut)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Pure helpers (no I/O) — unit-testable.
# ---------------------------------------------------------------------------

def _clean_unicode(s: str) -> str:
    """Normalize the odd characters YouTube-rip filenames carry: the
    fullwidth/▢ slash stand-ins for '/', curly quotes, etc."""
    if not s:
        return s
    # IMVDb/MB can return a purely-numeric song/artist name (e.g. "311",
    # "1979", "99") as a JSON NUMBER — coerce so .replace() never sees an int.
    if not isinstance(s, str):
        s = str(s)
    s = (s.replace("⧸", "/").replace("／", "/").replace("⁄", "/")
         .replace("’", "'").replace("‘", "'")
         .replace("“", '"').replace("”", '"')
         .replace("–", "-").replace("—", "-"))
    return s


def _strip_trailing_cruft(title: str) -> str:
    """Drop trailing (parens)/[brackets] that are rip-cruft, keeping
    real title parentheticals. Iterates from the right."""
    prev = None
    out = title.strip()
    while out and out != prev:
        prev = out
        m = re.search(r"[\(\[]([^\(\)\[\]]*)[\)\]]\s*$", out)
        if not m:
            break
        if _CRUFT_RE.search(m.group(1)):
            out = out[:m.start()].strip()
        else:
            break
    return out


def parse_music_video_filename(name: str) -> Optional[Tuple[str, str]]:
    """Parse "<NNN - >Artist - Song (cruft)" → (artist, title), or None
    when it doesn't look like an "Artist - Song" music video (e.g. an
    MTV special). Extension is stripped by the caller or here."""
    if not name:
        return None
    base = os.path.basename(name)
    base = os.path.splitext(base)[0]
    base = _clean_unicode(base).strip()
    # Drop a leading playlist index: "001 - ", "12. ", "07) " etc. The
    # separator ([-.)]) is REQUIRED so an artist that legitimately starts
    # with a number ("4 Non Blondes", "10cc", "311") isn't truncated.
    base = re.sub(r"^\s*\d{1,4}\s*[-.\)]\s+", "", base)
    # Need a clear Artist - Song split.
    if " - " not in base:
        return None
    artist, _, rest = base.partition(" - ")
    artist = artist.strip()
    title = _strip_trailing_cruft(rest.strip())
    if not artist or not title:
        return None
    return artist, title


def _norm(s: str) -> str:
    """Fold to a comparison key: strip diacritics, lowercase, drop
    punctuation, collapse whitespace, drop a leading 'the '."""
    if not s:
        return ""
    s = _clean_unicode(s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower()
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    s = re.sub(r"^the\s+", "", s)
    return re.sub(r"\s+", " ", s)


def _similar(a: str, b: str) -> float:
    """Token-overlap similarity (Jaccard-ish, 0..1) on normalized text."""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    sa, sb = set(na.split()), set(nb.split())
    inter = len(sa & sb)
    union = len(sa | sb)
    return inter / union if union else 0.0


def match_confidence(parsed_artist: str, parsed_title: str,
                     got_artist: str, got_title: str) -> float:
    """Combined confidence that a source result matches the parsed
    artist+title. Title weighted a bit higher (more discriminating)."""
    a = _similar(parsed_artist, got_artist)
    t = _similar(parsed_title, got_title)
    return 0.45 * a + 0.55 * t


# ---------------------------------------------------------------------------
# Config + cached HTTP.
# ---------------------------------------------------------------------------

def _imvdb_api_key() -> Optional[str]:
    """Operator's IMVDb app key, resolved with the same precedence the
    portal API-Keys page manages: env > runtime/secrets.json >
    main_config (server_conf). None/empty disables IMVDb (the enricher
    then falls back to MusicBrainz-only)."""
    key = os.environ.get("KREVON_IMVDB_API_KEY")
    if key and key.strip():
        return key.strip()
    try:
        from krevon import secrets_store
        sk = secrets_store.get_imvdb_key()
        if sk:
            return sk
    except Exception:  # noqa: BLE001
        pass
    try:
        from krevon.station_manager import StationManager
        sc = StationManager().server_conf or {}
        return (sc.get("imvdb_api_key") or "").strip() or None
    except Exception:  # noqa: BLE001
        return None


def _throttle() -> None:
    with _lock:
        dt = time.monotonic() - _last_call[0]
        if dt < _MIN_INTERVAL_SECONDS:
            time.sleep(_MIN_INTERVAL_SECONDS - dt)
        _last_call[0] = time.monotonic()


def _cache_path(key: str) -> str:
    os.makedirs(_CACHE_DIR, exist_ok=True)
    h = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return os.path.join(_CACHE_DIR, f"{h}.json")


def _imvdb_get(key: str, path: str,
               params: Optional[Dict[str, Any]] = None) -> Optional[Any]:
    """Cached GET against the IMVDb API. Returns parsed JSON or None.
    A negative result (no match / error) is cached as {"_miss": true}
    so we don't re-hit a known dead end every sweep."""
    cp = _cache_path(key)
    if os.path.isfile(cp):
        try:
            with open(cp, "r", encoding="utf-8") as f:
                data = json.load(f)
            return None if isinstance(data, dict) and data.get("_miss") else data
        except Exception:  # noqa: BLE001
            pass
    if requests is None:
        return None
    api_key = _imvdb_api_key()
    if not api_key:
        return None
    _throttle()
    try:
        resp = requests.get(
            f"{_IMVDB_BASE}{path}",
            params=params or {},
            headers={"IMVDB-APP-KEY": api_key, "User-Agent": _UA,
                     "Accept": "application/json"},
            timeout=15,
        )
        if resp.status_code == 200:
            data = resp.json()
        elif resp.status_code in (403, 401):
            _log.warning("IMVDb auth rejected (%s) — check imvdb_api_key",
                         resp.status_code)
            return None  # don't cache an auth failure as a miss
        else:
            data = {"_miss": True}
    except Exception as e:  # noqa: BLE001
        _log.debug("IMVDb GET failed (%s): %s", path, e)
        return None
    try:
        with open(cp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f)
    except OSError:
        pass
    return None if isinstance(data, dict) and data.get("_miss") else data


# ---------------------------------------------------------------------------
# IMVDb lookups.
# ---------------------------------------------------------------------------

def imvdb_lookup(artist: str, title: str) -> Optional[Dict[str, Any]]:
    """Search IMVDb for artist+title, pick the best candidate above the
    confidence gate, fetch its credits, and return the strap fields:
    {imvdb_id, artist, title, year, director, confidence}. None on no
    confident match (or no API key)."""
    q = f"{artist} {title}".strip()
    search = _imvdb_get(f"imvdb:search:{_norm(q)}", "/search/videos",
                        {"q": q})
    if not search:
        return None
    results = (search.get("results") if isinstance(search, dict) else None) or []
    best = None
    best_conf = 0.0
    for r in results[:10]:
        # song_title / artist name can come back as a JSON NUMBER for
        # numeric-named songs/bands ("311", "1979") — coerce to str.
        got_title = str(r.get("song_title") or "")
        got_artist = ""
        arts = r.get("artists") or []
        if arts and isinstance(arts, list):
            got_artist = str((arts[0] or {}).get("name") or "")
        conf = match_confidence(artist, title, got_artist, got_title)
        if conf > best_conf:
            best_conf, best = conf, r
    if not best or best_conf < _MATCH_THRESHOLD:
        return None
    vid = best.get("id")
    out: Dict[str, Any] = {
        "imvdb_id": str(vid) if vid is not None else None,
        "artist": str(((best.get("artists") or [{}])[0] or {}).get("name") or artist),
        "title": str(best.get("song_title") or title),
        "year": str(best.get("year")) if best.get("year") else None,
        "director": None,
        "confidence": round(best_conf, 3),
    }
    # Director needs the detail endpoint with credits.
    if vid is not None:
        detail = _imvdb_get(f"imvdb:video:{vid}", f"/video/{vid}",
                            {"include": "credits"})
        if isinstance(detail, dict):
            if detail.get("year") and not out["year"]:
                out["year"] = str(detail["year"])
            out["director"] = _extract_directors(detail)
    return out


def _extract_directors(detail: Dict[str, Any]) -> Optional[str]:
    """Pull director name(s) from an IMVDb video-detail dict. Prefers the
    purpose-built top-level `directors` list; falls back to credits.crew
    entries whose position is director (code 'dir' or name contains
    'director', excluding art/photography directors)."""
    names: List[str] = []

    def _add(entry: Dict[str, Any]):
        nm = entry.get("entity_name") or entry.get("name")
        if nm and nm not in names:
            names.append(nm)

    for d in (detail.get("directors") or []):
        if isinstance(d, dict):
            _add(d)
    if not names:
        creds = detail.get("credits") or {}
        crew = creds.get("crew") if isinstance(creds, dict) else creds
        for c in (crew or []):
            if not isinstance(c, dict):
                continue
            code = (c.get("position_code") or "").lower()
            pos = (c.get("position_name") or c.get("position") or "").lower()
            is_dir = code == "dir" or (
                "director" in pos and "art" not in pos and "photog" not in pos)
            if is_dir:
                _add(c)
    return ", ".join(names) if names else None


# ---------------------------------------------------------------------------
# Discogs album + label (PRIMARY source — MusicBrainz is the fallback).
#
# Discogs is purpose-built for "what release is this track on + who put it
# out": one authenticated search call returns releases with label + year,
# and its coverage of commercial 80s/90s music + original-pressing data is
# far better (and faster) than MusicBrainz from the NAS. Auth is a personal
# access token in the Authorization header; rate limit 60/min authenticated.
# ---------------------------------------------------------------------------

_DISCOGS_BASE = "https://api.discogs.com"
_DISCOGS_CACHE_DIR = os.path.join("runtime", "discogs_cache")
# 60 req/min authenticated → ~1/sec; self-throttle a hair under.
_DISCOGS_MIN_INTERVAL = 1.1
_discogs_lock = threading.Lock()
_discogs_last = [0.0]


def _discogs_token() -> Optional[str]:
    """Operator's Discogs personal access token, resolved with the same
    precedence the portal API-Keys page manages: env > runtime/secrets.json
    > main_config. None disables Discogs (the enricher then leans on
    MusicBrainz for album/label)."""
    key = os.environ.get("KREVON_DISCOGS_TOKEN")
    if key and key.strip():
        return key.strip()
    try:
        from krevon import secrets_store
        sk = secrets_store.get_discogs_token()
        if sk:
            return sk
    except Exception:  # noqa: BLE001
        pass
    try:
        from krevon.station_manager import StationManager
        sc = StationManager().server_conf or {}
        return (sc.get("discogs_token") or "").strip() or None
    except Exception:  # noqa: BLE001
        return None


def _discogs_throttle() -> None:
    with _discogs_lock:
        dt = time.monotonic() - _discogs_last[0]
        if dt < _DISCOGS_MIN_INTERVAL:
            time.sleep(_DISCOGS_MIN_INTERVAL - dt)
        _discogs_last[0] = time.monotonic()


def _discogs_cache_path(key: str) -> str:
    os.makedirs(_DISCOGS_CACHE_DIR, exist_ok=True)
    h = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return os.path.join(_DISCOGS_CACHE_DIR, f"{h}.json")


# Discogs' API terms let an application keep what the API returns only as
# long as it needs it, and never show it more than six hours older than
# discogs.com (read 2026-12-02). The album and label Krevon takes from a
# reply are Discogs' CC0 data and stay in the library; the raw reply is
# kept for six hours, enough for one enrichment pass not to ask twice.
_DISCOGS_CACHE_MAX_AGE = 6 * 3600


def _discogs_cache_expired(path: str, now: Optional[float] = None) -> bool:
    try:
        age = (time.time() if now is None else now) - os.path.getmtime(path)
    except OSError:
        return False
    return age > _DISCOGS_CACHE_MAX_AGE


def prune_discogs_cache(now: Optional[float] = None) -> int:
    """Remove raw Discogs replies older than six hours. Returns how many."""
    removed = 0
    try:
        names = os.listdir(_DISCOGS_CACHE_DIR)
    except OSError:
        return 0
    for name in names:
        p = os.path.join(_DISCOGS_CACHE_DIR, name)
        if name.endswith(".json") and _discogs_cache_expired(p, now):
            try:
                os.remove(p)
                removed += 1
            except OSError:
                pass
    return removed


def _discogs_get(key: str, path: str,
                 params: Optional[Dict[str, Any]] = None) -> Optional[Any]:
    """Cached GET against the Discogs API. Returns parsed JSON or None.
    Misses cache as {"_miss": true}; auth failures are NOT cached."""
    cp = _discogs_cache_path(key)
    if os.path.isfile(cp) and _discogs_cache_expired(cp):
        try:
            os.remove(cp)
        except OSError:
            pass
    if os.path.isfile(cp):
        try:
            with open(cp, "r", encoding="utf-8") as f:
                data = json.load(f)
            return None if isinstance(data, dict) and data.get("_miss") else data
        except Exception:  # noqa: BLE001
            pass
    if requests is None:
        return None
    token = _discogs_token()
    if not token:
        return None
    _discogs_throttle()
    try:
        resp = requests.get(
            f"{_DISCOGS_BASE}{path}",
            params=params or {},
            headers={"Authorization": f"Discogs token={token}",
                     "User-Agent": _UA, "Accept": "application/json"},
            timeout=15,
        )
        if resp.status_code == 200:
            data = resp.json()
        elif resp.status_code in (401, 403):
            _log.warning("Discogs auth rejected (%s) — check discogs_token",
                         resp.status_code)
            return None
        elif resp.status_code == 429:
            _log.warning("Discogs rate-limited (429) — backing off")
            return None  # don't cache a transient rate-limit as a miss
        else:
            data = {"_miss": True}
    except Exception as e:  # noqa: BLE001
        _log.debug("Discogs GET failed (%s): %s", path, e)
        return None
    try:
        with open(cp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f)
    except OSError:
        pass
    return None if isinstance(data, dict) and data.get("_miss") else data


def _clean_discogs_title(s: str) -> str:
    """Strip Discogs title cruft from an album name: the ' = <translation>'
    co-title ('Nevermind = 毫不介意' → 'Nevermind'), a trailing artist-
    disambiguation '*' or '(2)', and surrounding whitespace."""
    if not s:
        return ""
    s = s.split(" = ", 1)[0]
    s = re.sub(r"\s*\(\d+\)\s*$", "", s)   # "Foo (2)" disambiguator
    s = s.rstrip("*").strip()
    return s


def _discogs_format_rank(fmt: List[str]) -> int:
    """Rank a Discogs result's format list. Lower = better for picking the
    canonical studio album: a plain Album beats a single/EP, and anything
    flagged Compilation is pushed to the bottom (we never want a comp as
    the album)."""
    f = [str(x).lower() for x in (fmt or [])]
    if any("compilation" in x for x in f):
        return 8
    if any(x == "album" or "lp" in x for x in f):
        return 0
    if any(x in ("single", "ep", "maxi-single") for x in f):
        return 1
    return 2


def discogs_album_label(artist: str, title: str) -> Dict[str, Optional[str]]:
    """Best-effort {album, label, year} from Discogs for a track by an
    artist. Searches releases that contain the track, drops Various-Artist /
    wrong-act / unofficial (bootleg) results, then:

      * LABEL  — Discogs' strength: taken from the best OFFICIAL release that
                 carries one (any format — a single pressing names the label
                 just as well as the album).
      * ALBUM  — taken ONLY from a true ALBUM-format release. A track search
                 is dominated by single pressings (titled after the song), so
                 without this gate the single's title masquerades as the
                 album. If no real album is in the results, album stays blank
                 and MusicBrainz (which resolves song→album via the recording
                 link) fills it. Never returns a single's title as the album.

    Empty values on no match / no token."""
    out: Dict[str, Optional[str]] = {"album": None, "label": None, "year": None}
    # per_page=100: a track search is dominated by single pressings, so the
    # studio ALBUM that contains the track sits well down the list — pulling
    # 100 (one call) reliably includes it (validated: Can't Slow Down,
    # Siamese Dream). The unofficial filter drops the bootleg LPs that also
    # surface for live-heavy acts (Pumpkins, Nirvana).
    data = _discogs_get(
        f"discogs:search100:{_norm(artist)}:{_norm(title)}",
        "/database/search",
        {"artist": artist, "track": title, "type": "release", "per_page": 100},
    )
    results = (data.get("results") if isinstance(data, dict) else None) or []
    if not results:
        return out

    na = _norm(artist)
    album_cands: List[Tuple[str, str, Optional[str]]] = []   # (year, album, label)
    label_cands: List[Tuple[int, str, str]] = []             # (rank, year, label)
    for r in results:
        if not isinstance(r, dict):
            continue
        fmt = [str(x).lower() for x in (r.get("format") or [])]
        if any("unofficial" in x or "bootleg" in x for x in fmt):
            continue  # drop bootlegs/unofficial pressings entirely
        full = r.get("title") or ""        # "Artist - Album"
        ra, _, ralbum = full.partition(" - ")
        ra_n = _norm(ra)
        if "various" in ra_n:
            continue
        if ra_n and not (_similar(ra_n, na) >= 0.6 or na in ra_n or ra_n in na):
            continue
        album = _clean_discogs_title(ralbum or full)
        rank = _discogs_format_rank(r.get("format") or [])
        if rank >= 8:
            continue  # compilation
        year = str(r.get("year") or "") or "9999"
        label = None
        for li in (r.get("label") or []):
            lab = str(li).strip()
            if lab and lab.lower() not in ("not on label", "none"):
                label = lab
                break
        if label:
            label_cands.append((rank, year, label))
        if rank == 0 and album:        # a true studio-album release
            album_cands.append((year, album, label))

    # Album: earliest true-album pressing only.
    if album_cands:
        album_cands.sort(key=lambda c: c[0])
        out["album"] = album_cands[0][1]
        yr = album_cands[0][0]
        if yr and yr != "9999":
            out["year"] = yr[:4]

    # Label: best official release that names one (album first, then single).
    if label_cands:
        label_cands.sort(key=lambda c: (c[0], c[1]))
        out["label"] = label_cands[0][2]
        if not out["year"]:
            yr = label_cands[0][1]
            if yr and yr != "9999":
                out["year"] = yr[:4]
    return out


# ---------------------------------------------------------------------------
# MusicBrainz label + year (reuses music_enricher's throttle/cache).
# ---------------------------------------------------------------------------

def _release_rank(rel: dict) -> Tuple[int, str]:
    """Sort key for picking the canonical release whose label to use.
    Lower = better. Prefers a pure studio album (primary-type Album with NO
    secondary-types — so soundtracks/comps/live/remix/DJ-mix are NOT treated
    as the album), then singles/EPs, then everything else last.

    Why so strict on secondary-types: a famous hit appears on dozens of
    soundtracks + comps that MB still types as primary 'Album'. Without the
    no-secondary-types gate, "All Night Long" resolves to the Miami Vice
    soundtrack instead of 'Can't Slow Down'. Right-or-blank beats wrong."""
    status = (rel.get("status") or "").lower()
    rg = rel.get("release-group") or {}
    ptype = (rg.get("primary-type") or "").lower()
    secondary = [s.lower() for s in (rg.get("secondary-types") or [])]
    if status != "official":
        tier = 9
    elif secondary:
        tier = 8           # any secondary-type (comp/live/soundtrack/…) → not the album
    elif ptype == "album":
        tier = 0
    elif ptype in ("single", "ep"):
        tier = 1
    else:
        tier = 2
    return tier, (rel.get("date") or "9999")


def _release_artist_matches(rel: dict, artist: str) -> bool:
    """True if a release/release-group is credited to the track's artist
    (not 'Various Artists', not a different act). Kills VA soundtracks +
    comps that would otherwise masquerade as the artist's album. If MB
    didn't return an artist-credit we don't block on it (lenient)."""
    ac = rel.get("artist-credit") or (rel.get("release-group") or {}).get("artist-credit")
    if not ac:
        return True
    names = " ".join((c.get("name") or
                      (c.get("artist") or {}).get("name") or "")
                     for c in ac if isinstance(c, dict))
    n = _norm(names)
    if not n:
        return True
    if "various" in n:
        return False
    return _similar(n, _norm(artist)) >= 0.6 or _norm(artist) in n


# How many recordings to pull from the relevance search, and how many to
# actually walk (fetch detail for). MB ranks COMPILATION appearances of a
# famous hit ahead of its studio-album recording — e.g. "All Night Long"
# returns ~25 recordings whose top results are all comps (Floorfillers,
# Dance 'Til You Drop, …); the recording that sits on the original studio
# album ("Can't Slow Down") is further down the list. So we search wide and
# walk deep, pool EVERY release across recordings, and rank globally — then
# stop as soon as we've seen a real studio album. Results cache 30 days, so
# a walk truncated by an MB timeout fills in on the next retry round.
_MB_SEARCH_LIMIT = 25
_MB_MAX_WALK = 15


def musicbrainz_label_year(artist: str, title: str) -> Dict[str, Optional[str]]:
    """Best-effort {album, label, year} from MusicBrainz. Searches wide,
    pools every release across the top recordings, ranks them globally
    (official studio album > single/EP; comps/live/non-official excluded),
    and pulls album + label from the best studio release that carries a
    label. Year falls back to the earliest official studio date. Empty
    values on no match / no requests."""
    out: Dict[str, Optional[str]] = {"label": None, "year": None, "album": None}
    try:
        from krevon import music_enricher as me
    except Exception:  # noqa: BLE001
        return out
    if getattr(me, "requests", None) is None:
        return out

    q = f'artist:"{artist}" AND recording:"{title}"'
    search = me._cached_get_json(  # noqa: SLF001
        f"mvrec5:{_norm(artist)}:{_norm(title)}", f"{me._MB_BASE}/recording",
        params={"query": q, "fmt": "json", "limit": _MB_SEARCH_LIMIT},
    )
    recs = (search or {}).get("recordings") or [] if isinstance(search, dict) else []
    if not recs:
        return out

    # Pool studio-album / single / EP releases (tier <= 1) ATTRIBUTED TO THE
    # TRACK'S ARTIST across recordings. Each candidate: (tier, date, id, alb).
    candidates: List[Tuple[int, str, str, str]] = []
    earliest_official: Optional[str] = None
    found_album_tier0 = False
    for rec in recs[:_MB_MAX_WALK]:
        rec_mbid = rec.get("id")
        if not rec_mbid:
            continue
        rdata = me._cached_get_json(  # noqa: SLF001
            f"mvrecd6:{rec_mbid}", f"{me._MB_BASE}/recording/{rec_mbid}",
            params={"fmt": "json",
                    "inc": "releases release-groups artist-credits"},
        )
        releases = (rdata or {}).get("releases") or [] if isinstance(rdata, dict) else []
        for rel in releases:
            if not _release_artist_matches(rel, artist):
                continue  # VA soundtrack / comp / wrong act → skip entirely
            if (rel.get("status") or "").lower() == "official" and rel.get("date"):
                d = rel["date"]
                if earliest_official is None or d < earliest_official:
                    earliest_official = d
            tier, date_sort = _release_rank(rel)
            if tier > 1:
                continue  # not a pure album / single / EP — skip
            rid = rel.get("id")
            alb = ((rel.get("release-group") or {}).get("title")
                   or rel.get("title") or "").strip()
            if rid and alb:
                candidates.append((tier, date_sort, rid, alb))
                if tier == 0:
                    found_album_tier0 = True
        # Stop walking once we've reached the canonical studio album.
        if found_album_tier0:
            break

    candidates.sort(key=lambda c: (c[0], c[1]))

    # Album = the best PURE-ALBUM (tier 0) title — never a single's title,
    # never a soundtrack. If we only ever saw singles/EPs, leave album blank.
    album_cands = [c for c in candidates if c[0] == 0]
    if album_cands:
        out["album"] = album_cands[0][3]

    # Label = first real label from any candidate, ranked best-first. The
    # album's own release may lack a label in MB while the single carries it
    # (common) — that's fine; the label is the same regardless.
    for _tier, _date, rid, _alb in candidates[:6]:
        ldata = me._cached_get_json(  # noqa: SLF001
            f"mvrel6:{rid}", f"{me._MB_BASE}/release/{rid}",
            params={"fmt": "json", "inc": "labels"},
        )
        if isinstance(ldata, dict):
            for li in (ldata.get("label-info") or []):
                lab = (li.get("label") or {}).get("name")
                if lab and lab.lower() not in ("[no label]", "no label"):
                    out["label"] = lab
                    break
        if out["label"]:
            break

    if earliest_official:
        out["year"] = earliest_official[:4]
    return out


# ---------------------------------------------------------------------------
# Orchestration.
# ---------------------------------------------------------------------------

def resolve_music_video_info(filename: str) -> Optional[Dict[str, Any]]:
    """Full resolve for one file: parse → IMVDb → MusicBrainz → classify.
    Returns a dict of mv_* fields + is_music_video + confidence, or None
    if the filename doesn't parse as Artist - Song at all (→ not a MV)."""
    parsed = parse_music_video_filename(filename)
    if not parsed:
        # No "Artist - Song" shape → not a music video (an MTV special,
        # interstitial, etc.). Definitive + cheap (no API call), so the
        # agent's retry query never re-touches it.
        return {"is_music_video": 0, "reason": "no_artist_song_parse"}

    # A parseable "Artist - Song" file on a music-video station IS a music
    # video — classification is by NAME SHAPE, not by whether the APIs
    # happened to respond. That way a legit video whose enrich attempt
    # failed (IMVDb/MusicBrainz timeout, or just obscure) stays classified
    # as a music video and gets RETRIED for its missing fields, instead of
    # being mistaken for a special and abandoned. The APIs only fill in
    # director/album/label/year (best-effort).
    artist, title = parsed
    imv = imvdb_lookup(artist, title)

    source_bits: List[str] = []
    confidence = 0.0
    final_artist = (imv or {}).get("artist") or artist
    final_title = (imv or {}).get("title") or title
    director = year = label = album = None

    if imv:
        confidence = imv.get("confidence", 0.0)
        source_bits.append("imvdb")
        director = imv.get("director")
        year = imv.get("year")

    # Album + label: Discogs first (purpose-built, fast, broad coverage),
    # then MusicBrainz fills any field Discogs missed (or if no token). Use
    # the IMVDb-resolved artist/title — they're the canonical spellings.
    dc = discogs_album_label(final_artist, final_title)
    if dc.get("album") or dc.get("label"):
        source_bits.append("discogs")
        album = dc.get("album")
        label = dc.get("label")
        year = year or dc.get("year")

    if album is None or label is None:
        mb = musicbrainz_label_year(final_artist, final_title)
        if mb.get("album") or mb.get("label") or mb.get("year"):
            if "musicbrainz" not in source_bits:
                source_bits.append("musicbrainz")
            album = album or mb.get("album")
            label = label or mb.get("label")
            year = year or mb.get("year")

    if not source_bits:
        source_bits.append("filename")   # classified by name; no API data yet

    return {
        "is_music_video": 1,
        "confidence": round(confidence, 3),
        "mv_artist": final_artist,
        "mv_title": final_title,
        "mv_album": album,
        "mv_director": director,
        "mv_label": label,
        "mv_year": year,
        "mv_imvdb_id": (imv or {}).get("imvdb_id"),
        "mv_source": "+".join(source_bits) or None,
    }


def enrich_realpath(realpath: str, *, io=None) -> Optional[Dict[str, Any]]:
    """Resolve + persist mv_* for one library file (by realpath). Returns
    the resolved info dict. Classification is auto; an operator mv_override
    is preserved (set_music_video_info never writes it)."""
    from krevon.library_io import LibraryIO
    io = io or LibraryIO()
    info = resolve_music_video_info(os.path.basename(realpath))
    if info is None:
        info = {"is_music_video": 0, "mv_source": None}
    try:
        io.set_music_video_info(realpath, info)
    except Exception as e:  # noqa: BLE001
        _log.warning("mv set_music_video_info failed for %s: %s", realpath, e)
    return info


def enrich_many(realpaths, *, io=None, stop=None) -> Dict[str, int]:
    """Enrich a batch of realpaths. `stop` is an optional no-arg callable
    that returns True to abort early (for an agent's stop event). Returns
    {music_videos, not_mv, errors, examined}."""
    from krevon.library_io import LibraryIO
    io = io or LibraryIO()
    prune_discogs_cache()
    n_mv = n_not = n_err = n = 0
    for rp in realpaths:
        if stop and stop():
            break
        n += 1
        try:
            info = enrich_realpath(rp, io=io)
            if info and info.get("is_music_video"):
                n_mv += 1
            else:
                n_not += 1
        except Exception as e:  # noqa: BLE001
            n_err += 1
            _log.warning("mv enrich failed for %s: %s", rp, e)
    return {"music_videos": n_mv, "not_mv": n_not,
            "errors": n_err, "examined": n}
