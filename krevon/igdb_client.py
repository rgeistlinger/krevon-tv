"""IGDB v4 client for Krevon's games library.

Fetches game metadata (name, cover, summary, release year) from
api.igdb.com using a Twitch app's Client ID + Client Secret stored
in runtime/secrets.json (set via secrets_store.set_igdb_credentials).

Auth flow
---------
IGDB sits behind Twitch's OAuth. We mint a Client Credentials token
from id.twitch.tv/oauth2/token using our app credentials, cache the
token (expires_at) in secrets.json, and refresh on demand. Tokens
last ~60 days; cache means real-world fetches are 1 HTTP call to
IGDB rather than 2 (token + query) per game.

Query language
--------------
IGDB v4 uses "apicalypse" — a tiny text query syntax POSTed as the
request body. Examples baked into search_games / fetch_game_by_id.

Rate limit
----------
4 requests/second on the free tier. The bulk-enrich endpoint paces
itself with a 250ms sleep between calls.

Attribution requirement
-----------------------
IGDB's TOS for free use REQUIRES visible attribution like "Powered
by IGDB" or "Game data courtesy of IGDB.com" on UI surfaces that
display IGDB-sourced data. Shown on the Games pages (games.html,
game_system_detail.html) and listed on the About page.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests

from krevon import secrets_store


_log = logging.getLogger("Krevon.igdb")


# Twitch OAuth + IGDB endpoints.
_TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
_IGDB_BASE = "https://api.igdb.com/v4"

# Client expires Twitch tokens ~5 minutes before the real expiry to
# avoid edge-case 401s from clock drift between us and Twitch.
_TOKEN_REFRESH_MARGIN = timedelta(minutes=5)

# Free-tier rate limit. The bulk enricher sleeps this long between
# requests to stay under the 4/sec cap with a comfortable margin.
_BULK_REQUEST_INTERVAL_S = 0.25


# --------------------------------------------------------------------
# Platform-slug → IGDB platform-id mapping
# --------------------------------------------------------------------
# Slugs match the immediate subfolder names under library_roots.games
# that the scanner uses (lowercased). IGDB platform IDs from
# https://www.igdb.com/api (cross-referenced via /v4/platforms).
# Multiple slugs can map to the same id (genesis/megadrive both = 29).
# Add new entries as we add new ROMs to the library.
PLATFORM_ID_MAP: Dict[str, int] = {
    "nes":            18,   # Nintendo Entertainment System
    "snes":           19,   # Super Nintendo
    "n64":             4,   # Nintendo 64
    "gb":             33,   # Game Boy
    "gbc":            22,   # Game Boy Color
    "gba":            24,   # Game Boy Advance
    "gamecube":      21,   # GameCube
    "wii":            5,
    "ds":             20,   # Nintendo DS
    "3ds":            37,
    "switch":        130,
    "genesis":        29,   # Sega Mega Drive/Genesis
    "megadrive":      29,
    "sms":            64,   # Master System
    "gg":             35,   # Game Gear
    "saturn":         32,
    "dreamcast":      23,
    "ps1":             7,
    "psx":             7,
    "ps2":             8,
    "ps3":             9,
    "psp":            38,
    "psvita":         46,
    "pce":            86,   # TurboGrafx-16 / PC Engine
    "neogeo":         80,   # Neo Geo (MVS/AES)
    "ngp":           119,   # Neo Geo Pocket
    "ngc":           120,   # Neo Geo Pocket Color
    "a2600":          59,   # Atari 2600
    "a5200":          66,
    "a7800":          60,
    "lynx":           61,
    "jaguar":         62,
    "colecovision":   68,
    "intellivision":  67,
    "vectrex":        70,
    "wonderswan":     57,
    "wonderswancolor":123,
    "arcade":         52,
    "msx":            27,
    "amstrad":        25,
    "c64":            15,
    "spectrum":       26,
    "amiga":          16,
}


# --------------------------------------------------------------------
# Token management
# --------------------------------------------------------------------


class IgdbAuthError(Exception):
    """Raised when credentials are missing or Twitch refuses to mint."""


class IgdbApiError(Exception):
    """Raised on a non-2xx response from IGDB beyond auth errors."""


def _utc_iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def _parse_iso(s: str) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def get_access_token(force_refresh: bool = False) -> str:
    """Return a valid IGDB access token, minting + caching as needed.

    Reads cached token from secrets.json. If missing or expired
    (with safety margin), mints a new one via Twitch OAuth and
    persists it back to secrets.json. force_refresh=True bypasses
    the cache (useful for testing / after rotating creds).
    """
    if not force_refresh:
        cached = secrets_store.get_igdb_token_cache()
        if cached:
            exp = _parse_iso(cached["expires_at"])
            if exp and exp - _TOKEN_REFRESH_MARGIN > datetime.now(timezone.utc):
                return cached["access_token"]

    creds = secrets_store.get_igdb_credentials()
    if not creds:
        raise IgdbAuthError(
            "IGDB credentials not configured. Set client_id + client_secret "
            "via secrets_store.set_igdb_credentials() (master only)."
        )
    client_id, client_secret = creds

    resp = requests.post(
        _TWITCH_TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
        },
        timeout=10,
    )
    if resp.status_code != 200:
        raise IgdbAuthError(
            f"Twitch token mint failed: HTTP {resp.status_code} {resp.text[:200]}"
        )
    data = resp.json()
    token = data.get("access_token")
    expires_in = int(data.get("expires_in", 0))
    if not token or expires_in <= 0:
        raise IgdbAuthError(f"Twitch returned invalid token payload: {data!r}")
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    secrets_store.set_igdb_token_cache(token, _utc_iso(expires_at))
    _log.info("Minted new IGDB access token (expires in %ds)", expires_in)
    return token


# --------------------------------------------------------------------
# Low-level query helper
# --------------------------------------------------------------------


def _igdb_post(endpoint: str, body: str) -> List[Dict[str, Any]]:
    """POST an apicalypse query to /v4/<endpoint>. Auto-retries once
    on 401 (token may be revoked even before our cached expiry —
    Twitch lets you invalidate tokens manually in the dev console).
    Returns the parsed JSON array.
    """
    creds = secrets_store.get_igdb_credentials()
    if not creds:
        raise IgdbAuthError("IGDB credentials not configured.")
    client_id, _ = creds

    def _do_request(token: str) -> requests.Response:
        return requests.post(
            f"{_IGDB_BASE}/{endpoint}",
            headers={
                "Client-ID": client_id,
                "Authorization": f"Bearer {token}",
                "Content-Type": "text/plain",
                "Accept": "application/json",
            },
            data=body,
            timeout=10,
        )

    token = get_access_token()
    resp = _do_request(token)
    if resp.status_code == 401:
        _log.warning("IGDB 401 — refreshing token and retrying once")
        token = get_access_token(force_refresh=True)
        resp = _do_request(token)
    if resp.status_code != 200:
        raise IgdbApiError(f"IGDB {endpoint} returned HTTP {resp.status_code}: {resp.text[:200]}")
    payload = resp.json()
    if not isinstance(payload, list):
        raise IgdbApiError(f"IGDB {endpoint} returned non-array payload: {payload!r}")
    return payload


# --------------------------------------------------------------------
# Filename → search-query cleaner
# --------------------------------------------------------------------


import re

# Strip ALL parenthesized chunks: (U), (E), (J), (JU), (Rev 1),
# (PRG 0), (Beta), (Proto), (Sample), etc. ROM filenames overload
# parens for region/version/dump-status; for search we want just
# the title text.
_PARENS_RE = re.compile(r"\([^)]*\)")
# Brackets are dump-status markers: [!], [b], [f], [h], [a], [o], [t1].
_BRACKETS_RE = re.compile(r"\[[^\]]*\]")
# Common multi-space collapse + leading/trailing punctuation cleanup.
_WHITESPACE_RE = re.compile(r"\s+")


# Common retro-gaming abbreviations that fail IGDB search because
# IGDB indexes the full canonical name. Word-boundary matched + case-
# sensitive. Two layers, merged at first use:
#
#   1. _HARDCODED_REGEX_EXPANSIONS below — full-power regex pairs for
#      complex cases that need things like \s*, escaped dots, or
#      optional punctuation.
#   2. runtime/igdb_abbreviations.json (optional) — simple key→value
#      pairs the user can edit without touching code. Each key gets
#      auto-wrapped in \b...\b and re.escape()'d so it's literal-
#      match. User entries with the same logical pattern as a
#      hardcoded one are appended after — last-match-wins via the
#      ordering in clean_filename_for_search.
_HARDCODED_REGEX_EXPANSIONS = [
    # Most common false-negatives in a real NES library:
    (r"\bAD&D\b",  "Advanced Dungeons & Dragons"),
    (r"\bD&D\b",   "Dungeons & Dragons"),
    (r"\bTMNT\b",  "Teenage Mutant Ninja Turtles"),
    (r"\bT\.M\.N\.T\.",  "Teenage Mutant Ninja Turtles"),
    # General gaming brands. Keep narrow — broader expansions risk
    # over-matching titles that legitimately use the abbreviation.
    (r"\bWCW vs\.?\s*nWo\b", "WCW vs. nWo"),  # canonical IGDB form
    (r"\bM\.U\.S\.C\.L\.E\b", "M.U.S.C.L.E."),
    # The (U), (E), (J) tags are stripped by _PARENS_RE earlier so
    # they don't appear here. (USA), (Europe), (Japan) similarly.
]

_USER_ABBREVIATIONS_PATH = "runtime/igdb_abbreviations.json"
_abbreviation_expansions_cache: Optional[List] = None


def _load_user_abbreviations() -> List:
    """Load runtime/igdb_abbreviations.json (if present) and convert
    each non-underscore key→value pair into a (pattern, replacement)
    tuple with auto-wrapped word-boundary anchors. Returns [] on
    missing file / malformed JSON / read error — never raises."""
    pairs = []
    try:
        import json as _json
        with open(_USER_ABBREVIATIONS_PATH, "r") as f:
            data = _json.load(f)
    except FileNotFoundError:
        return pairs
    except Exception as e:
        logging.getLogger(__name__).warning(
            "igdb_abbreviations.json: failed to load (%s) — using built-ins only", e)
        return pairs
    if not isinstance(data, dict):
        return pairs
    for key, value in data.items():
        # _README, _note, etc. are the documented comment convention.
        if not isinstance(key, str) or key.startswith("_"):
            continue
        if not isinstance(value, str) or not value:
            continue
        pairs.append((r"\b" + re.escape(key) + r"\b", value))
    return pairs


def _abbreviation_expansions() -> List:
    """Lazy-loaded combined expansion list — hardcoded regex pairs first,
    user JSON entries appended (so a user pair with the same word can
    refine a hardcoded one). Cached for the process lifetime; bulk-
    enrich jobs that span multiple processes pick up edits naturally."""
    global _abbreviation_expansions_cache
    if _abbreviation_expansions_cache is None:
        _abbreviation_expansions_cache = (
            list(_HARDCODED_REGEX_EXPANSIONS) + _load_user_abbreviations()
        )
    return _abbreviation_expansions_cache


def clean_filename_for_search(filename: str) -> str:
    """Turn a ROM filename into a clean IGDB search query.

    Examples:
      "Super Mario Bros 2 (U) (PRG 0).nes"     → "Super Mario Bros 2"
      "Legend_of_Zelda,_The_(U)_(PRG1).nes"    → "Legend of Zelda, The"
      "Mega Man X [!].sfc"                     → "Mega Man X"
      "AD&D Heroes of the Lance (U).nes"       → "Advanced Dungeons & Dragons Heroes of the Lance"
      "TMNT III (U).nes"                       → "Teenage Mutant Ninja Turtles III"
    """
    name = filename
    # Strip extension (last dot onward).
    dot = name.rfind(".")
    if dot > 0:
        name = name[:dot]
    # Strip parens + brackets.
    name = _PARENS_RE.sub(" ", name)
    name = _BRACKETS_RE.sub(" ", name)
    # Underscores → spaces.
    name = name.replace("_", " ")
    # Expand known retro-gaming abbreviations BEFORE whitespace
    # collapse so the regex word boundaries match cleanly. Hardcoded
    # regex pairs + user JSON entries from runtime/igdb_abbreviations.json.
    for pattern, replacement in _abbreviation_expansions():
        name = re.sub(pattern, replacement, name)
    # Collapse whitespace + trim.
    name = _WHITESPACE_RE.sub(" ", name).strip()
    # Strip leading/trailing punctuation that often hangs around.
    name = name.strip(" ,.-_")
    return name


# --------------------------------------------------------------------
# Game search + detail
# --------------------------------------------------------------------


def _platform_filter_clause(system_slug: Optional[str]) -> str:
    """Build a "where platforms = (...)" SQL-like clause for the IGDB
    query, OR empty string if the slug isn't in our map. Returns the
    full clause including a trailing semicolon, or "".
    """
    if not system_slug:
        return ""
    pid = PLATFORM_ID_MAP.get(system_slug.lower())
    if not pid:
        return ""
    return f"where platforms = ({pid});"


def _shape_game_payload(g: Dict[str, Any]) -> Dict[str, Any]:
    """Map an IGDB game object to our library_entries shape.
    Returns {title, release_year, description, image_url, igdb_game_id}.
    Missing IGDB fields surface as None.
    """
    cover = g.get("cover") or {}
    cover_url = cover.get("url") if isinstance(cover, dict) else None
    if cover_url:
        # IGDB serves "//images.igdb.com/..." with a t_thumb image
        # template by default. Upgrade to t_cover_big for portal-grid
        # display (264x352 ≈ usable at our card size). HTTPS + the
        # better-resolution image template.
        if cover_url.startswith("//"):
            cover_url = "https:" + cover_url
        cover_url = cover_url.replace("/t_thumb/", "/t_cover_big/")
    year = None
    ts = g.get("first_release_date")
    if isinstance(ts, (int, float)) and ts > 0:
        year = str(datetime.fromtimestamp(int(ts), tz=timezone.utc).year)
    return {
        "title": g.get("name"),
        "release_year": year,
        "description": g.get("summary"),
        "image_url": cover_url,
        "igdb_game_id": g.get("id"),
    }


def search_games(query: str,
                 system_slug: Optional[str] = None,
                 limit: int = 8,
                 platform_filter: str = "soft") -> List[Dict[str, Any]]:
    """Free-text search IGDB for games matching `query`.

    `platform_filter` controls how strictly the system_slug constrains
    results:
      - "soft" (default): try filtered first; if 0 results, retry
        unfiltered. Maximizes hit rate. Some IGDB game records only
        list arcade or primary platform even though NES/SNES versions
        exist (e.g. BurgerTime, Mario Bros, many compilations) — soft
        catches these. Trade-off: occasional cross-platform false
        positive (e.g. Duck Tales SNES matched for a NES ROM); admin
        can rescue via per-game picker.
      - "strict": only return results whose platforms array contains
        the system. May return [] for many real games. Use when
        platform precision matters (interactive single-game refetch
        where admin will see the picker).
      - "off": no platform filtering at all.

    Returns shaped library_entries fields:
      [{title, release_year, description, image_url, igdb_game_id}].
    """
    q = query.strip().replace('"', '\\"')
    if not q:
        return []
    raw_limit = max(limit * 3, 25) if system_slug else limit
    body = (
        f'fields name, summary, first_release_date, cover.url, platforms;'
        f' search "{q}"; limit {int(raw_limit)};'
    )
    rows = _igdb_post("games", body)
    pid = PLATFORM_ID_MAP.get(system_slug.lower()) if system_slug else None

    if pid and platform_filter in ("soft", "strict"):
        filtered = [r for r in rows if pid in (r.get("platforms") or [])]
        if filtered:
            rows = filtered
        elif platform_filter == "strict":
            rows = []
        # soft + 0 filtered: fall through to use unfiltered rows.
    elif platform_filter == "off" or not pid:
        pass  # use rows as returned

    rows = rows[:limit]
    return [_shape_game_payload(g) for g in rows]


def fetch_game_by_id(igdb_game_id: int) -> Optional[Dict[str, Any]]:
    """Fetch one game by its IGDB id. Used when the admin pastes a
    known id into the modal's IGDB game ID field. Returns the same
    shape as search_games entries, or None if not found.
    """
    if not isinstance(igdb_game_id, int) or igdb_game_id <= 0:
        return None
    body = (
        f'fields name, summary, first_release_date, cover.url, platforms;'
        f' where id = {igdb_game_id}; limit 1;'
    )
    rows = _igdb_post("games", body)
    if not rows:
        return None
    return _shape_game_payload(rows[0])


# --------------------------------------------------------------------
# High-level helpers used by the API layer
# --------------------------------------------------------------------


def fetch_for_filename(filename: str,
                       system_slug: Optional[str] = None,
                       igdb_game_id: Optional[int] = None,
                       query_override: Optional[str] = None,
                       auto_pick_top: bool = False) -> Dict[str, Any]:
    """High-level "give me IGDB data for this ROM file" helper.

    - igdb_game_id passed in → fetch_game_by_id, return as preview.
    - query_override passed in → use that as the search string.
    - Otherwise → derive query from filename via clean_filename_for_search.

    auto_pick_top mode:
      - False (default, interactive): single match → preview; multi-
        match → results list (so the UI shows a picker).
      - True (bulk): always return preview = top search result if any,
        results=[] if no matches. IGDB ranks search results by
        relevance and the top is almost always the canonical game
        for retro titles (subsequent results are usually ROM hacks
        + compilation re-releases). Trades occasional wrong-pick for
        ~10x higher bulk-enrich success rate.

    Returns one of:
      {"preview": {...}}    — match selected, ready to apply
      {"results": [...]}    — multi-match (interactive only)
      {"results": []}       — no matches found
    """
    if igdb_game_id:
        preview = fetch_game_by_id(igdb_game_id)
        if preview:
            return {"preview": preview}
        return {"results": []}

    query = (query_override or clean_filename_for_search(filename)).strip()
    if not query:
        return {"results": []}

    matches = search_games(query, system_slug=system_slug, limit=8)
    if not matches:
        return {"results": []}
    if auto_pick_top:
        return {"preview": matches[0]}
    if len(matches) == 1:
        return {"preview": matches[0]}
    return {"results": matches}


def bulk_enrich_pause():
    """Sleep one rate-limit interval. Used by the bulk-enrich endpoint
    between IGDB calls to stay under the 4/sec free-tier cap."""
    time.sleep(_BULK_REQUEST_INTERVAL_S)
