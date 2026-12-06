"""Movie facts from TMDB (The Movie Database), for PPV, the library and
the genre and description backfills.

TMDB is optional: without a key every lookup answers "nothing" and the
log says so once. A movie found by file name is saved as one small JSON
file per name under runtime/.tmdb_cache; the PPV page, the library
scanner and the title resolver read those files directly, so their names
(`_get_cache_path`) and contents must stay as they are.
"""
import re
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import logging
import json
import os
from typing import Optional, Dict, Any, List
from pathlib import Path
from krevon.station_manager import StationManager

logger = logging.getLogger("TMDB_Helper")


class _QuietTMDBRetries(logging.Filter):
    """urllib3 announces every retry at WARNING; for TMDB a retried blip
    is routine (the session below asks again), and only a lookup that
    still fails is worth a line — get_* logs that one."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not (msg.startswith("Retrying (") and "themoviedb.org" in msg)


logging.getLogger("urllib3.connectionpool").addFilter(_QuietTMDBRetries())

TMDB_BASE_URL = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE_URL = "https://image.tmdb.org/t/p/w500"

# Saved lookups live under runtime/, which survives a rebuild of the
# master's container (catalog/ is rebuilt from the image each time, and
# keeping them there used to throw weeks of lookups away). Anything still
# in the old catalog/.tmdb_cache is copied over once at start, never over
# a newer file; if that fails the movies are simply looked up again.
CACHE_DIR = Path("runtime/.tmdb_cache")
CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _bring_over_old_cache(old=Path("catalog/.tmdb_cache")):
    if not old.is_dir():
        return
    try:
        for item in old.iterdir():
            target = CACHE_DIR / item.name
            if item.suffix == ".json" and item.is_file() and not target.exists():
                target.write_bytes(item.read_bytes())
    except Exception:
        pass


_bring_over_old_cache()


# With no key saved, say it once at INFO (not a WARNING per movie), and
# once more after the key settings change (reset_tmdb_helper).
_said_no_key = False


def _note_no_key() -> None:
    global _said_no_key
    if not _said_no_key:
        _said_no_key = True
        logger.info("TMDB API key not configured: movie lookups are skipped "
                    "(optional; add one on the API Keys page)")


def _image_url(path: Optional[str]) -> Optional[str]:
    return TMDB_IMAGE_BASE_URL + path if path else None


# Saved field <- TMDB field, in the order the saved file lists them; the
# two text fields default to "" rather than null.
_KEPT_FIELDS = (
    ("tmdb_id", "id"), ("title", "title"), ("original_title", "original_title"),
    ("overview", "overview"), ("release_date", "release_date"),
    ("poster_path", "poster_path"), ("backdrop_path", "backdrop_path"),
    ("genre_ids", "genre_ids"), ("vote_average", "vote_average"),
    ("popularity", "popularity"),
)
_TEXT_FIELDS = ("overview", "release_date")


def _movie_summary(movie: Dict[str, Any], backdrop_link=False) -> Dict[str, Any]:
    """The fields Krevon keeps from a search result. Each picture path is
    followed by its full link; the editor's list also shows the backdrop,
    so it asks for that link too."""
    summary = {}
    for ours, theirs in _KEPT_FIELDS:
        summary[ours] = movie.get(theirs, "" if ours in _TEXT_FIELDS else None)
        if ours == "poster_path":
            summary["poster_url"] = _image_url(summary[ours])
        elif ours == "backdrop_path" and backdrop_link:
            summary["backdrop_url"] = _image_url(summary[ours])
    return summary


def _year_note(year) -> str:
    return f" ({year})" if year else ""


# Release decoration in file names (resolution, codec, source, audio,
# well-known groups, edition words, an episode code), removed before the
# name is used as a search.
_RELEASE_TAGS = re.compile(
    r'\b('
    r'1080p|720p|480p|360p|2160p|4K|UHD|'
    r'WEB[- ]?DL|WEB[- ]?Rip|WEBRip|BluRay|BDRip|BRRip|DVDRip|HDTV|HDRip|'
    r'HEVC|[xh]\.?264|[xh]\.?265|AVC|10Bit|8Bit|'
    r'AAC|DD[P]?5[\. ]1|DTS|FLAC|AC3|LPCM|Atmos|TrueHD|'
    r'DDP5[\. ]1|DD5[\. ]1|'
    r'5[\. ]1|7[\. ]1|2[\. ]0|'
    r'BONE|RARBG|YTS|YIFY|RMTeam|NTb|ION10|SPARKS|GECKOS|FGT|EVO|'
    r'Remastered|Extended|Directors[\. ]?Cut|Unrated|'
    r're[\- ]?dvdrip|'
    r'S\d{2}[EM]\d{2}'
    r')\b',
    re.IGNORECASE
)
_YEAR_IN_BRACKETS = re.compile(r'\((\d{4})\)')
_ANY_BRACKETED_YEAR = re.compile(r'\s*\(\d{4}\)\s*')
_BARE_YEAR = re.compile(r'\b((?:19|20)\d{2})\b')
# Whatever is still in brackets after the year and the tags are gone is a
# group name TMDB has never heard of ("Elio (2025) (1080p BluRay x265
# 10bit Silence)" would otherwise be searched as "Elio ( Silence)").
_LEFTOVER_BRACKETS = re.compile(r'\s*[\(\[][^()\[\]]*[\)\]]\s*')
_NOT_FILE_SAFE = re.compile(r'[^\w \-]')


def _title_and_year(file_name: str):
    """(search title, year or None) from a file name without extension,
    e.g. "Movie Title (1983)" or "Movie.Title.2024.1080p.WEB-DL.x265".

    A year in brackets wins (and every bracketed year is dropped); else
    the first plausible bare year counts and everything after it is
    release detail. A name that starts with a year ("1917") is left with
    an empty title — a known quirk, kept so cached lookups stay put.
    """
    text = re.sub(r'[_\.]+', ' ', file_name)
    year = None
    bracketed = _YEAR_IN_BRACKETS.search(text)
    if bracketed:
        year = int(bracketed.group(1))
        text = _ANY_BRACKETED_YEAR.sub(' ', text)
    else:
        bare = _BARE_YEAR.search(text)
        if bare:
            year = int(bare.group(1))
            text = text[:bare.start()]
    text = _RELEASE_TAGS.sub('', text)
    text = _LEFTOVER_BRACKETS.sub(' ', text)
    text = re.sub(r'-+', ' ', text)
    return ' '.join(text.split()), year


class TMDBHelper:
    """One TMDB account (its key and a retrying HTTP session)."""

    def __init__(self, api_key: Optional[str] = None):
        # No key given: the one saved in the server settings, if any.
        self.api_key = api_key or StationManager().server_conf.get("tmdb_api_key", "")
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        # A blip (one 5 s read timeout, a 502, a 429) is asked again
        # quietly instead of logging an error — 2026-10-08 07:33 one
        # timeout surfaced as ERROR and an incoming file read "TMDB has
        # no show" until its next pass. A real outage still logs.
        retry = Retry(total=2, connect=2, read=2, status=2, backoff_factor=1,
                      status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=frozenset({"GET"}),
                      respect_retry_after_header=True,
                      raise_on_status=False)
        self.session.mount("https://", HTTPAdapter(max_retries=retry))

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _ask(self, path: str, **params):
        """GET one TMDB endpoint with the key; the decoded answer, or the
        requests error raised."""
        reply = self.session.get(f"{TMDB_BASE_URL}{path}",
                                 params={"api_key": self.api_key, **params},
                                 timeout=5)
        reply.raise_for_status()
        return reply.json()

    # -- saved lookups --------------------------------------------------

    def _get_cache_path(self, title: str) -> Path:
        """The saved-lookup file for a file name: every character that is
        not a letter, digit, space, underscore or dash becomes "_". Other
        modules call this without an instance, so it must not use self."""
        return CACHE_DIR / (_NOT_FILE_SAFE.sub('_', title) + ".json")

    def _load_from_cache(self, title: str) -> Optional[Dict[str, Any]]:
        saved = self._get_cache_path(title)
        if not saved.exists():
            return None
        try:
            with open(saved, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            logger.warning("Failed to load cache for '%s': %s", title, e)
            return None
        logger.info("Loaded TMDB data from cache for '%s'", title)
        return data

    def _remember(self, title: str, data: Dict[str, Any]):
        try:
            with open(self._get_cache_path(title), 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.warning("Failed to save cache for '%s': %s", title, e)
            return
        logger.info("Saved TMDB data to cache for '%s'", title)

    # -- lookups ----------------------------------------------------------

    @staticmethod
    def _best_movie_result(results: List[Dict[str, Any]], title: str,
                           year: Optional[int] = None) -> Dict[str, Any]:
        """The search result that IS the file's movie. TMDB ranks by
        popularity, so 'Bright' (2017) came back behind 2026's 'Remarkably
        Bright Creatures' and the file took the newer film's identity. An
        exact title (or original title) match wins — nearest the
        filename's year when it has one, else the most popular — and the
        top result only stands when nothing matches exactly."""
        def norm(t: Optional[str]) -> str:
            t = (t or "").lower().replace("&", "and")
            return re.sub(r"[^a-z0-9]+", " ", t).strip()
        want = norm(title)
        exact = [r for r in results
                 if want and want in (norm(r.get("title")),
                                      norm(r.get("original_title")))]
        if not exact:
            return results[0]

        def year_of(r):
            try:
                return int((r.get("release_date") or "")[:4])
            except ValueError:
                return None
        if year:
            return min(exact, key=lambda r: (
                abs((year_of(r) or 0) - int(year)),
                -(r.get("popularity") or 0)))
        return max(exact, key=lambda r: (r.get("vote_count") or 0,
                                         r.get("popularity") or 0))

    def search_movie(self, title: str) -> Optional[Dict[str, Any]]:
        """The movie a file name (no extension) stands for, or None. A
        saved answer for the exact name is used as is; a new match is
        saved under that name."""
        if not self.is_configured():
            _note_no_key()
            return None
        query, year = _title_and_year(title)
        saved = self._load_from_cache(title)
        if saved:
            return saved
        try:
            params = {"query": query, "language": "en-US", "page": 1}
            if year:
                params["year"] = year
                logger.info("Searching TMDB for '%s' (%s)", query, year)
            else:
                logger.info("Searching TMDB for '%s'", query)
            results = self._ask("/search/movie", **params).get("results", [])
            if not results:
                logger.info("No TMDB results found for '%s'%s", query, _year_note(year))
                return None
            found = _movie_summary(self._best_movie_result(results, query, year))
            self._remember(title, found)
            logger.info("Found TMDB match for '%s': %s (%s)", title, found['title'],
                        found['release_date'][:4] if found.get('release_date') else 'N/A')
            return found
        except requests.exceptions.RequestException as e:
            logger.error("TMDB API request failed for '%s': %s", title, e)
        except Exception as e:
            logger.error("Unexpected error searching TMDB for '%s': %s", title, e)
        return None

    def get_movie_details(self, tmdb_id: int) -> Optional[Dict[str, Any]]:
        """TMDB's full /movie/{id} record, or None."""
        if not self.is_configured():
            return None
        try:
            return self._ask(f"/movie/{tmdb_id}", language="en-US")
        except Exception as e:
            logger.error("Failed to get TMDB details for ID %s: %s", tmdb_id, e)
            return None

    def get_tv_details(self, tmdb_id: int) -> Optional[Dict[str, Any]]:
        """TMDB's full /tv/{id} record (its `genres` feed the TV-genre
        backfill), or None."""
        if not self.is_configured():
            return None
        try:
            return self._ask(f"/tv/{tmdb_id}", language="en-US")
        except Exception as e:
            logger.error("Failed to get TMDB tv details for ID %s: %s", tmdb_id, e)
            return None

    def search_movies_multi(self, query: str, year: Optional[int] = None, limit: int = 10) -> List[Dict[str, Any]]:
        """Up to `limit` matches for a title typed in the PPV editor, so
        the owner can pick. The query is used as typed, and nothing is
        read from or saved to the per-file cache."""
        if not self.is_configured():
            _note_no_key()
            return []
        try:
            params = {"query": query, "language": "en-US", "page": 1}
            if year:
                params["year"] = year
            results = self._ask("/search/movie", **params).get("results", [])
            found = [_movie_summary(m, backdrop_link=True) for m in results[:limit]]
            logger.info("TMDB multi-search '%s'%s returned %d result(s)",
                        query, _year_note(year), len(found))
            return found
        except requests.exceptions.RequestException as e:
            logger.error("TMDB multi-search failed for '%s': %s", query, e)
        except Exception as e:
            logger.error("Unexpected error in TMDB multi-search for '%s': %s", query, e)
        return []

    def download_poster(self, poster_url: str, output_path: str) -> bool:
        """Save a poster image at `output_path` (written next to it first,
        then moved into place, mode 0644). False, and no stray file, when
        anything goes wrong."""
        if not poster_url:
            return False
        partial = output_path + ".tmp"
        try:
            reply = self.session.get(poster_url, timeout=15, stream=True)
            reply.raise_for_status()
            with open(partial, "wb") as f:
                for chunk in reply.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            os.chmod(partial, 0o644)
            os.replace(partial, output_path)
            logger.info("Downloaded poster to %s", output_path)
            return True
        except requests.exceptions.RequestException as e:
            logger.warning("Poster download failed for %s: %s", poster_url, e)
        except Exception as e:
            logger.warning("Poster download error for %s: %s", poster_url, e)
        try:
            os.remove(partial)
        except OSError:
            pass
        return False


# The helper everything shares, made on first use.
_tmdb_helper = None


def get_tmdb_helper() -> TMDBHelper:
    global _tmdb_helper
    _tmdb_helper = _tmdb_helper or TMDBHelper()
    return _tmdb_helper


def reset_tmdb_helper() -> None:
    """Forget the shared helper, so the next lookup reads the key again.

    The helper keeps the key it was made with; the secrets page calls this
    right after saving or removing the TMDB key (after
    ``_update_live_server_conf()``), or lookups would go on using the old
    one until a restart. The "no key" note may be said again too.
    """
    global _tmdb_helper, _said_no_key
    _tmdb_helper = None
    _said_no_key = False
