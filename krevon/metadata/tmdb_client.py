"""TMDB client for fetching TV show and episode metadata.

Mirrors the pattern of krevon.server.api.tmdb_helper (the existing
PPV movie helper) but targets the TV endpoints. Two public methods:

    find_show(name, year=None) -> ShowMatch | None
    get_episode(show_id, season, episode) -> EpisodeData | None

Both methods return None cleanly on any failure (missing API key,
network error, HTTP error, TMDB not found). Both cache results to
disk under runtime/tmdb_cache/ so rebuilds are fast.

The module is safe to import and construct even when the TMDB API
key isn't configured - the client's methods just short-circuit to
None. Callers check is_configured() if they want to log a clear
"TMDB disabled" warning up front.
"""

import hashlib
import json
import logging
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from krevon.text_repair import repair


TMDB_BASE_URL = "https://api.themoviedb.org/3"
# Request timeout in seconds. Short enough that a stalled TMDB doesn't
# block a catalog build for minutes.
_REQUEST_TIMEOUT = 6
# Cache directory under runtime/ so it's git-ignored alongside the rest
# of the runtime state.
_DEFAULT_CACHE_DIR = Path("runtime/tmdb_cache")


@dataclass
class ShowMatch:
    """A resolved TMDB TV show."""
    tmdb_id: int
    name: str
    original_name: Optional[str] = None
    first_air_date: Optional[str] = None   # ISO YYYY-MM-DD
    popularity: Optional[float] = None
    overview: Optional[str] = None


# TMDB episode-group `type` enum values (per TMDB API docs):
#   1 = Original air date
#   2 = Absolute
#   3 = DVD
#   4 = Digital
#   5 = Story arc
#   6 = Production
#   7 = TV
TMDB_EPISODE_GROUP_TYPE_DVD = 3


@dataclass
class EpisodeGroupSummary:
    """A row from `/tv/{id}/episode_groups`. Use `id` to fetch full
    episode lists via `get_episode_group(id)`."""
    id: str
    name: str
    type: int
    group_count: int
    episode_count: int
    description: Optional[str] = None


@dataclass
class EpisodeGroupSubgroup:
    """One sub-group inside an Episode Group (typically a 'season' in
    DVD-order grouping). `order` is 1-indexed and usually corresponds
    to the season number, but that's curator convention — we don't
    rely on it; callers should match by `name` or `order` with care."""
    name: str
    order: int
    episodes: List["EpisodeData"]


@dataclass
class MovieMatch:
    """A resolved TMDB movie. Mirrors ShowMatch but for /movie endpoints."""
    tmdb_id: int
    title: str
    original_title: Optional[str] = None
    release_date: Optional[str] = None   # ISO YYYY-MM-DD
    overview: Optional[str] = None
    poster_path: Optional[str] = None
    backdrop_path: Optional[str] = None
    runtime: Optional[int] = None        # Minutes (only set after get_movie_details)
    popularity: Optional[float] = None


@dataclass
class EpisodeData:
    """A resolved TMDB episode. Holds every field we care about today,
    plus the raw TMDB response as a dict for future-proofing (so new
    display features don't require schema churn)."""
    tmdb_show_id: int
    season_number: int
    episode_number: int
    name: Optional[str] = None          # Episode title
    overview: Optional[str] = None      # Plot summary
    air_date: Optional[str] = None      # ISO date
    still_path: Optional[str] = None    # TMDB image path fragment
    runtime: Optional[int] = None       # Minutes, if TMDB reports it
    vote_average: Optional[float] = None
    raw: dict = field(default_factory=dict)


def best_show_result(results: List[Dict[str, Any]], name: str,
                     year: Optional[int] = None) -> Dict[str, Any]:
    """The search result that IS the folder's show. 'Most popular' alone
    matched Josie_Pussycats' 1970 original to 1972's 'in Outer Space'
    (both come back for 'Josie and the Pussycats'). An exact name (or
    original name) match wins — nearest the year when one is known, else
    the most popular of the exact matches — and only when nothing
    matches exactly does the most popular result stand."""
    import re as _re

    def norm(t: Optional[str]) -> str:
        # Any alphabet: "Кухня" must equal TMDB's original_name "Кухня".
        t = (t or "").lower().replace("&", "and")
        return _re.sub(r"[\W_]+", " ", t).strip()
    want = norm(name)
    exact = [r for r in results
             if want and want in (norm(r.get("name")),
                                  norm(r.get("original_name")))]
    pool = exact or results
    if exact and year:
        def yr(r):
            try:
                return int((r.get("first_air_date") or "")[:4])
            except ValueError:
                return 0
        return min(pool, key=lambda r: (abs(yr(r) - int(year)),
                                        -(r.get("popularity") or 0)))
    return max(pool, key=lambda r: (r.get("popularity") or 0))


class TMDBClient:
    """Thin wrapper around the TMDB v3 TV endpoints with disk caching.

    Construct with the API key (or None to get a safe-no-op client).
    Cache dir defaults to runtime/tmdb_cache but can be overridden for
    testing.
    """

    def __init__(self, api_key: Optional[str], cache_dir: Optional[Path] = None):
        self.api_key = api_key or None
        self._log = logging.getLogger("TMDB_TV")
        self._cache_dir = Path(cache_dir) if cache_dir else _DEFAULT_CACHE_DIR
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            # If we can't create the cache dir, we can still run -
            # just with no disk caching.
            self._log.warning("TMDB cache dir unavailable (%s), disk cache disabled", e)
            self._cache_dir = None
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json"})
        # In-memory cache for show lookups during a single build. Keeps
        # repeat find_show("Friends") calls free after the first one.
        self._show_lookup_memo: dict = {}

    # ------------------------------------------------------------------
    # Public API

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def find_show(self, name: str, year: Optional[int] = None) -> Optional[ShowMatch]:
        """Search TMDB for a TV show. Returns best match or None."""
        if not self.is_configured():
            return None
        if not name:
            return None

        memo_key = (name.lower().strip(), year or 0)
        if memo_key in self._show_lookup_memo:
            return self._show_lookup_memo[memo_key]

        cached = self._cache_load("show", f"{name}|{year or ''}")
        if cached is not None:
            match = self._decode_show_match(cached)
            self._show_lookup_memo[memo_key] = match
            return match

        try:
            params = {
                "api_key": self.api_key,
                "query": name,
                "language": "en-US",
                "page": 1,
                "include_adult": "false",
            }
            if year:
                params["first_air_date_year"] = year
            resp = self._session.get(
                f"{TMDB_BASE_URL}/search/tv",
                params=params,
                timeout=_REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data = repair(resp.json())
        except requests.exceptions.RequestException as e:
            self._log.warning("TMDB show search failed for '%s': %s", name, e)
            self._show_lookup_memo[memo_key] = None
            return None
        except Exception as e:
            self._log.warning("Unexpected error searching TMDB for '%s': %s", name, e)
            self._show_lookup_memo[memo_key] = None
            return None

        results = data.get("results") or []
        if not results:
            # Cache the negative result too so we don't re-query next build
            self._cache_save("show", f"{name}|{year or ''}", {"_not_found": True})
            self._show_lookup_memo[memo_key] = None
            return None

        best = best_show_result(results, name, year)
        match = ShowMatch(
            tmdb_id=int(best["id"]),
            name=best.get("name") or name,
            original_name=best.get("original_name"),
            first_air_date=best.get("first_air_date") or None,
            popularity=best.get("popularity"),
            overview=best.get("overview") or None,
        )
        self._cache_save("show", f"{name}|{year or ''}", asdict(match))
        self._show_lookup_memo[memo_key] = match
        return match

    def search_shows(self, name: str, limit: int = 10) -> List[ShowMatch]:
        """Every TMDB show matching `name`, best first — for a person to
        choose from (find_show picks one). Not cached: an interactive
        search wants TMDB's current answer."""
        if not self.is_configured() or not (name or "").strip():
            return []
        try:
            resp = self._session.get(
                f"{TMDB_BASE_URL}/search/tv",
                params={"api_key": self.api_key, "query": name.strip(),
                        "language": "en-US", "page": 1,
                        "include_adult": "false"},
                timeout=_REQUEST_TIMEOUT)
            resp.raise_for_status()
            results = (repair(resp.json()) or {}).get("results") or []
        except Exception as e:  # noqa: BLE001
            self._log.warning("TMDB show search failed for %r: %s", name, e)
            return []
        return [ShowMatch(tmdb_id=int(r["id"]),
                          name=r.get("name") or "",
                          original_name=r.get("original_name"),
                          first_air_date=r.get("first_air_date") or None,
                          popularity=r.get("popularity"),
                          overview=r.get("overview") or None)
                for r in results[:limit] if r.get("id")]

    def get_show_by_id(self, show_id: int) -> Optional[ShowMatch]:
        """Fetch a TV show directly by its TMDB id. Used when the caller
        has already pinned the id (e.g. user edited it on the TV Show
        detail page) and doesn't want a filename-based search.
        Returns None on any failure."""
        if not self.is_configured() or not show_id:
            return None

        cache_key = f"by_id|{int(show_id)}"
        cached = self._cache_load("show", cache_key)
        if cached is not None:
            if cached.get("_not_found"):
                return None
            return self._decode_show_match(cached)

        try:
            resp = self._session.get(
                f"{TMDB_BASE_URL}/tv/{int(show_id)}",
                params={"api_key": self.api_key, "language": "en-US"},
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code == 404:
                self._cache_save("show", cache_key, {"_not_found": True})
                return None
            resp.raise_for_status()
            raw = repair(resp.json()) or {}
        except requests.exceptions.RequestException as e:
            self._log.warning("TMDB show-by-id fetch failed for %s: %s", show_id, e)
            return None
        except Exception as e:
            self._log.warning("Unexpected error fetching show-by-id %s: %s", show_id, e)
            return None

        match = ShowMatch(
            tmdb_id=int(raw.get("id") or show_id),
            name=raw.get("name") or "",
            original_name=raw.get("original_name"),
            first_air_date=raw.get("first_air_date") or None,
            popularity=raw.get("popularity"),
            overview=raw.get("overview") or None,
        )
        self._cache_save("show", cache_key, asdict(match))
        return match

    def get_season(
        self, show_id: int, season: int,
    ) -> Optional[List[EpisodeData]]:
        """Fetch every episode in a season as a single TMDB call.

        TMDB's /tv/{id}/season/{n} endpoint returns the full episode
        list with names, overviews, runtimes, still_paths, etc — way
        cheaper than N per-episode calls when we want the whole
        season (which the disc-enricher matcher needs).

        Returns None on any failure (no API key, network error,
        unknown show/season). Returns [] when the season exists but
        has zero episodes (rare; TMDB usually 404s instead).
        """
        if not self.is_configured():
            return None

        cache_key = f"{show_id}|{season}|all"
        cached = self._cache_load("season", cache_key)
        if cached is not None:
            if cached.get("_not_found"):
                return None
            return [self._decode_episode_data(e) for e in cached.get("episodes") or []]

        try:
            resp = self._session.get(
                f"{TMDB_BASE_URL}/tv/{show_id}/season/{season}",
                params={"api_key": self.api_key, "language": "en-US"},
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code == 404:
                self._cache_save("season", cache_key, {"_not_found": True})
                return None
            resp.raise_for_status()
            raw = repair(resp.json()) or {}
        except requests.exceptions.RequestException as e:
            self._log.warning("TMDB season fetch failed for show=%s s%s: %s", show_id, season, e)
            return None

        episodes: List[EpisodeData] = []
        for ep_raw in (raw.get("episodes") or []):
            episodes.append(EpisodeData(
                tmdb_show_id=show_id,
                season_number=int(ep_raw.get("season_number") or season),
                episode_number=int(ep_raw.get("episode_number") or 0),
                name=ep_raw.get("name") or None,
                overview=ep_raw.get("overview") or None,
                air_date=ep_raw.get("air_date") or None,
                still_path=ep_raw.get("still_path") or None,
                runtime=ep_raw.get("runtime") or None,
                vote_average=ep_raw.get("vote_average") or None,
                raw=ep_raw,
            ))

        # Cache what we got. _decode_episode_data on read will
        # reconstruct from the dict shape we saved.
        self._cache_save("season", cache_key, {
            "episodes": [asdict(e) for e in episodes],
        })
        return episodes

    def find_movie(self, name: str, year: Optional[int] = None) -> Optional[MovieMatch]:
        """Search TMDB for a movie. Mirrors find_show. Returns best
        match or None on any failure / no results.

        Disc Channel uses this to enrich the volume name of a movie
        DVD into a real movie record (poster, overview, runtime).
        """
        if not self.is_configured() or not name:
            return None
        cache_key = f"{name}|{year or ''}"
        cached = self._cache_load("movie", cache_key)
        if cached is not None:
            if cached.get("_not_found"):
                return None
            try:
                return MovieMatch(**{k: v for k, v in cached.items()
                                     if k in MovieMatch.__dataclass_fields__})
            except (TypeError, ValueError):
                return None

        try:
            params = {
                "api_key": self.api_key,
                "query": name,
                "language": "en-US",
                "page": 1,
                "include_adult": "false",
            }
            if year:
                params["year"] = year
            resp = self._session.get(
                f"{TMDB_BASE_URL}/search/movie",
                params=params,
                timeout=_REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data = repair(resp.json())
        except requests.exceptions.RequestException as e:
            self._log.warning("TMDB movie search failed for '%s': %s", name, e)
            return None
        except Exception as e:
            self._log.warning("Unexpected error searching TMDB movie for '%s': %s", name, e)
            return None

        results = data.get("results") or []
        if not results:
            self._cache_save("movie", cache_key, {"_not_found": True})
            return None
        # Best = most popular.
        best = max(results, key=lambda r: (r.get("popularity") or 0))
        match = MovieMatch(
            tmdb_id=int(best["id"]),
            title=best.get("title") or name,
            original_title=best.get("original_title"),
            release_date=best.get("release_date") or None,
            overview=best.get("overview") or None,
            poster_path=best.get("poster_path") or None,
            backdrop_path=best.get("backdrop_path") or None,
            popularity=best.get("popularity"),
        )
        self._cache_save("movie", cache_key, asdict(match))
        return match

    def get_movie_details(self, movie_id: int) -> Optional[MovieMatch]:
        """Fetch full details for a movie (includes runtime that
        /search/movie omits). Cached on disk."""
        if not self.is_configured() or not movie_id:
            return None
        cache_key = f"by_id|{int(movie_id)}"
        cached = self._cache_load("movie_details", cache_key)
        if cached is not None:
            if cached.get("_not_found"):
                return None
            try:
                return MovieMatch(**{k: v for k, v in cached.items()
                                     if k in MovieMatch.__dataclass_fields__})
            except (TypeError, ValueError):
                return None
        try:
            resp = self._session.get(
                f"{TMDB_BASE_URL}/movie/{int(movie_id)}",
                params={"api_key": self.api_key, "language": "en-US"},
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code == 404:
                self._cache_save("movie_details", cache_key, {"_not_found": True})
                return None
            resp.raise_for_status()
            raw = repair(resp.json()) or {}
        except requests.exceptions.RequestException as e:
            self._log.warning("TMDB movie-details failed for %s: %s", movie_id, e)
            return None
        match = MovieMatch(
            tmdb_id=int(raw.get("id") or movie_id),
            title=raw.get("title") or "",
            original_title=raw.get("original_title"),
            release_date=raw.get("release_date") or None,
            overview=raw.get("overview") or None,
            poster_path=raw.get("poster_path") or None,
            backdrop_path=raw.get("backdrop_path") or None,
            runtime=raw.get("runtime"),
            popularity=raw.get("popularity"),
        )
        self._cache_save("movie_details", cache_key, asdict(match))
        return match

    def list_episode_groups(self, show_id: int) -> Optional[List[EpisodeGroupSummary]]:
        """List all episode groups (alternate orderings) for a show.

        TMDB's /tv/{id}/episode_groups returns ordering metadata only —
        names, types, sizes — not the actual episodes. Use the returned
        `id` of the group you want with `get_episode_group(group_id)` to
        fetch the episodes themselves.

        Returns None on configuration / network error, [] when the show
        has no curated groups.
        """
        if not self.is_configured() or not show_id:
            return None

        cache_key = f"groups|{int(show_id)}"
        cached = self._cache_load("episode_groups", cache_key)
        if cached is not None:
            if cached.get("_not_found"):
                return []
            return [
                EpisodeGroupSummary(
                    id=str(g.get("id") or ""),
                    name=g.get("name") or "",
                    type=int(g.get("type") or 0),
                    group_count=int(g.get("group_count") or 0),
                    episode_count=int(g.get("episode_count") or 0),
                    description=g.get("description") or None,
                )
                for g in (cached.get("results") or [])
            ]

        try:
            resp = self._session.get(
                f"{TMDB_BASE_URL}/tv/{int(show_id)}/episode_groups",
                params={"api_key": self.api_key, "language": "en-US"},
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code == 404:
                self._cache_save("episode_groups", cache_key, {"_not_found": True})
                return []
            resp.raise_for_status()
            raw = repair(resp.json()) or {}
        except requests.exceptions.RequestException as e:
            self._log.warning("TMDB episode_groups fetch failed for show=%s: %s", show_id, e)
            return None

        results = raw.get("results") or []
        # Cache the raw shape (id, name, type, etc.) so we don't lose
        # fields we might want later.
        self._cache_save("episode_groups", cache_key, {"results": results})
        return [
            EpisodeGroupSummary(
                id=str(g.get("id") or ""),
                name=g.get("name") or "",
                type=int(g.get("type") or 0),
                group_count=int(g.get("group_count") or 0),
                episode_count=int(g.get("episode_count") or 0),
                description=g.get("description") or None,
            )
            for g in results
        ]

    def find_dvd_order_group_id(self, show_id: int) -> Optional[str]:
        """Convenience: return the group id of the show's DVD-order
        group (type=3) if one exists, else None.

        When multiple DVD groups exist (rare — usually fan-curated
        variants), prefers the one with the most episodes (most
        complete coverage).
        """
        groups = self.list_episode_groups(show_id)
        if not groups:
            return None
        dvd_groups = [g for g in groups if g.type == TMDB_EPISODE_GROUP_TYPE_DVD]
        if not dvd_groups:
            return None
        best = max(dvd_groups, key=lambda g: g.episode_count)
        return best.id or None

    def get_episode_group(self, group_id: str) -> Optional[List[EpisodeGroupSubgroup]]:
        """Fetch the full structured contents of an episode group.

        Returns a list of sub-groups in `order` order (typically one
        per season), each holding a list of EpisodeData in DVD/group
        order. The episodes preserve their underlying aired-order
        season_number / episode_number — that's what TMDB returns —
        but their POSITION within the sub-group reflects the alternate
        ordering. For DVD groups, sub-groups often combine multi-part
        premieres into a single entry (e.g. Buffy S6 group's first
        sub-group entry is "Bargaining" merged, ~90min runtime).

        Returns None on configuration / network error, [] when the
        group exists but has no sub-groups.
        """
        if not self.is_configured() or not group_id:
            return None

        cache_key = f"group|{group_id}"
        cached = self._cache_load("episode_group", cache_key)
        if cached is not None:
            if cached.get("_not_found"):
                return []
            return [
                EpisodeGroupSubgroup(
                    name=sg.get("name") or "",
                    order=int(sg.get("order") or 0),
                    episodes=[self._decode_episode_data(e) for e in (sg.get("episodes") or []) if e],
                )
                for sg in (cached.get("groups") or [])
            ]

        try:
            resp = self._session.get(
                f"{TMDB_BASE_URL}/tv/episode_group/{group_id}",
                params={"api_key": self.api_key, "language": "en-US"},
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code == 404:
                self._cache_save("episode_group", cache_key, {"_not_found": True})
                return []
            resp.raise_for_status()
            raw = repair(resp.json()) or {}
        except requests.exceptions.RequestException as e:
            self._log.warning("TMDB episode_group fetch failed for group=%s: %s", group_id, e)
            return None

        # Persist the structured form (sub-group list, each with
        # episodes already in dataclass-friendly dicts).
        sub_groups: List[EpisodeGroupSubgroup] = []
        persisted_groups: List[dict] = []
        for sg in (raw.get("groups") or []):
            episodes: List[EpisodeData] = []
            persisted_eps: List[dict] = []
            # The default sub-group's episodes don't carry a
            # show_id field; we fall back to the request's show
            # context. The list_episode_groups call carried it,
            # but here we only have the group_id. The show_id
            # only matters for callers building TMDB image URLs
            # off the EpisodeData; episode_number / name /
            # runtime are what matters most for matching.
            tmdb_show_id = int(sg.get("show_id") or 0)
            for ep_raw in (sg.get("episodes") or []):
                ep = EpisodeData(
                    tmdb_show_id=tmdb_show_id or int(ep_raw.get("show_id") or 0),
                    season_number=int(ep_raw.get("season_number") or 0),
                    episode_number=int(ep_raw.get("episode_number") or 0),
                    name=ep_raw.get("name") or None,
                    overview=ep_raw.get("overview") or None,
                    air_date=ep_raw.get("air_date") or None,
                    still_path=ep_raw.get("still_path") or None,
                    runtime=ep_raw.get("runtime") or None,
                    vote_average=ep_raw.get("vote_average") or None,
                    raw=ep_raw,
                )
                episodes.append(ep)
                persisted_eps.append(self._encode_episode_data(ep))
            sub_groups.append(EpisodeGroupSubgroup(
                name=sg.get("name") or "",
                order=int(sg.get("order") or 0),
                episodes=episodes,
            ))
            persisted_groups.append({
                "name": sg.get("name") or "",
                "order": int(sg.get("order") or 0),
                "episodes": persisted_eps,
            })

        self._cache_save("episode_group", cache_key, {"groups": persisted_groups})
        return sub_groups

    def get_episode(
        self, show_id: int, season: int, episode: int
    ) -> Optional[EpisodeData]:
        """Fetch a specific episode. Returns None on any failure."""
        if not self.is_configured():
            return None

        cache_key = f"{show_id}|{season}|{episode}"
        cached = self._cache_load("episode", cache_key)
        if cached is not None:
            if cached.get("_not_found"):
                return None
            return self._decode_episode_data(cached)

        try:
            resp = self._session.get(
                f"{TMDB_BASE_URL}/tv/{show_id}/season/{season}/episode/{episode}",
                params={"api_key": self.api_key, "language": "en-US"},
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code == 404:
                # Legit "no such episode" - cache the negative result.
                self._cache_save("episode", cache_key, {"_not_found": True})
                return None
            resp.raise_for_status()
            raw = repair(resp.json())
        except requests.exceptions.RequestException as e:
            self._log.warning(
                f"TMDB episode fetch failed for show={show_id} s{season}e{episode}: {e}"
            )
            return None
        except Exception as e:
            self._log.warning(
                f"Unexpected error fetching episode show={show_id} "
                f"s{season}e{episode}: {e}"
            )
            return None

        data = EpisodeData(
            tmdb_show_id=show_id,
            season_number=int(raw.get("season_number") or season),
            episode_number=int(raw.get("episode_number") or episode),
            name=raw.get("name") or None,
            overview=raw.get("overview") or None,
            air_date=raw.get("air_date") or None,
            still_path=raw.get("still_path") or None,
            runtime=raw.get("runtime"),
            vote_average=raw.get("vote_average"),
            raw=raw,
        )
        self._cache_save("episode", cache_key, self._encode_episode_data(data))
        return data

    # ------------------------------------------------------------------
    # Cache helpers

    def _cache_path(self, kind: str, key: str) -> Optional[Path]:
        if self._cache_dir is None:
            return None
        h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        return self._cache_dir / f"{kind}_{h}.json"

    def _cache_load(self, kind: str, key: str) -> Optional[dict]:
        path = self._cache_path(kind, key)
        if path is None or not path.exists():
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                # Answers cached before the repair was applied on the way in.
                return repair(json.load(f))
        except Exception as e:
            self._log.debug("Cache read failed for %s: %s", path.name, e)
            return None

    def _cache_save(self, kind: str, key: str, data: dict) -> None:
        path = self._cache_path(kind, key)
        if path is None:
            return
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                json.dump(data, f)
        except Exception as e:
            self._log.debug("Cache write failed for %s: %s", path.name, e)

    # ------------------------------------------------------------------
    # Decoders (cache -> dataclass)

    @staticmethod
    def _decode_show_match(d: dict) -> Optional[ShowMatch]:
        if not d or d.get("_not_found"):
            return None
        try:
            return ShowMatch(
                tmdb_id=int(d["tmdb_id"]),
                name=d.get("name") or "",
                original_name=d.get("original_name"),
                first_air_date=d.get("first_air_date"),
                popularity=d.get("popularity"),
                overview=d.get("overview"),
            )
        except (KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _decode_episode_data(d: dict) -> Optional[EpisodeData]:
        if not d or d.get("_not_found"):
            return None
        try:
            return EpisodeData(
                tmdb_show_id=int(d["tmdb_show_id"]),
                season_number=int(d["season_number"]),
                episode_number=int(d["episode_number"]),
                name=d.get("name"),
                overview=d.get("overview"),
                air_date=d.get("air_date"),
                still_path=d.get("still_path"),
                runtime=d.get("runtime"),
                vote_average=d.get("vote_average"),
                raw=d.get("raw") or {},
            )
        except (KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _encode_episode_data(e: EpisodeData) -> dict:
        """Mirror of _decode_episode_data for persisting to disk."""
        return {
            "tmdb_show_id": e.tmdb_show_id,
            "season_number": e.season_number,
            "episode_number": e.episode_number,
            "name": e.name,
            "overview": e.overview,
            "air_date": e.air_date,
            "still_path": e.still_path,
            "runtime": e.runtime,
            "vote_average": e.vote_average,
            "raw": e.raw,
        }


def make_tmdb_client_from_server_conf(server_conf: dict) -> TMDBClient:
    """Construct a TMDBClient using the API key from StationManager's
    server_conf, matching the existing PPV helper's convention. Safe
    to call even if the key isn't set - the returned client will
    report is_configured() == False."""
    return TMDBClient(api_key=server_conf.get("tmdb_api_key") or None)
