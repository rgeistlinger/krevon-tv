"""Static TMDB genre-id → name maps + helpers.

TMDB's `search/movie` results and `discover` responses carry numeric
`genre_ids`; the per-title `/movie/{id}` and `/tv/{id}` detail calls
carry a full `genres: [{id, name}]` array. Translating ids → names
needs TMDB's genre list, which is SMALL and STATIC (TMDB hasn't
changed these in years), so we hardcode it rather than burn an API
call on `/genre/movie/list` per enrich.

Movie and TV genre vocabularies differ slightly (TV combines
"Sci-Fi & Fantasy" and "Action & Adventure"; movies split them and
add "TV Movie"). `genre_names_for_ids` takes a `kind` so callers
pick the right table.

We normalise to the names users actually read on the cards/filters.
If TMDB ever adds an id we don't know, it's silently dropped (better
a missing tag than a numeric one leaking into the UI).
"""
from __future__ import annotations

from typing import Iterable, List

# https://api.themoviedb.org/3/genre/movie/list (stable for years)
MOVIE_GENRES = {
    28: "Action",
    12: "Adventure",
    16: "Animation",
    35: "Comedy",
    80: "Crime",
    99: "Documentary",
    18: "Drama",
    10751: "Family",
    14: "Fantasy",
    36: "History",
    27: "Horror",
    10402: "Music",
    9648: "Mystery",
    10749: "Romance",
    878: "Science Fiction",
    10770: "TV Movie",
    53: "Thriller",
    10752: "War",
    37: "Western",
}

# https://api.themoviedb.org/3/genre/tv/list
TV_GENRES = {
    10759: "Action & Adventure",
    16: "Animation",
    35: "Comedy",
    80: "Crime",
    99: "Documentary",
    18: "Drama",
    10751: "Family",
    10762: "Kids",
    9648: "Mystery",
    10763: "News",
    10764: "Reality",
    10765: "Sci-Fi & Fantasy",
    10766: "Soap",
    10767: "Talk",
    10768: "War & Politics",
    37: "Western",
}


def genre_names_for_ids(genre_ids: Iterable, *, kind: str = "movie") -> List[str]:
    """Map a list of numeric TMDB genre ids → display names, in order,
    de-duplicated, unknown ids dropped. `kind` is 'movie' or 'tv'."""
    table = TV_GENRES if kind == "tv" else MOVIE_GENRES
    out: List[str] = []
    for gid in genre_ids or []:
        try:
            name = table.get(int(gid))
        except (TypeError, ValueError):
            name = None
        if name and name not in out:
            out.append(name)
    return out


def genre_names_from_detail(genres_array: Iterable) -> List[str]:
    """Extract names from a TMDB detail-call `genres` array
    ([{id, name}, ...]). Order-preserving + de-duplicated. Works for
    both movie and tv detail responses (names come straight off the
    objects, no id table needed)."""
    out: List[str] = []
    for g in genres_array or []:
        name = (g or {}).get("name") if isinstance(g, dict) else None
        if name and name not in out:
            out.append(name.strip())
    return out


# Full ordered display lists for the filter UIs (so chips render in a
# stable, sensible order regardless of which genres the library has).
ALL_MOVIE_GENRES = list(MOVIE_GENRES.values())
ALL_TV_GENRES = list(TV_GENRES.values())
