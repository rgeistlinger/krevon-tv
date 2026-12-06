"""Helpers for proxying GETs from a player box to its master.

Player boxes have a synced copy of the DB (so liquid_blocks, the guide,
PPV credits etc. all work locally) but they DON'T have:

  - The TMDB API key — we keep that on master only so we don't have to
    distribute it to every box on the network
  - The TMDB cache (``catalog/.tmdb_cache/``) — populated as a
    side-effect of master's PPV listing endpoint
  - User-curated PPV NFOs and posters — sit in master's content_dir,
    not in the synced runtime/ tree

Without these, player-side endpoints that read this metadata
(``GET /ppv/{ch}``, ``GET /ppv/movies/all``, ``GET /ppv/image/...``)
fall through to the raw filename and "no poster" — which is what was
showing on the living-room test player while master had the proper
"Ginger Snaps Back: The Beginning" + poster.

The fix: when ``role=player``, transparently proxy these reads to
master and return master's response verbatim. The caller (the static
PPV browser HTML, the PPV Movies admin page) doesn't need to know it's
talking through a proxy.

We never proxy WRITES from a player — those are gated upstream by
``require_master()``. Only safe reads ride this helper.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

import requests
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from krevon.server.api.role_guard import is_player
from krevon.station_manager import StationManager

_log = logging.getLogger("Krevon.master_proxy")

# A short timeout so a slow/unreachable master doesn't hang the player's
# UI — surface 504 quickly and let the caller retry. 5s is enough for a
# healthy LAN master to respond, short enough that humans notice the
# failure rather than waiting indefinitely.
_PROXY_TIMEOUT_SECONDS = 5


def _master_url() -> Optional[str]:
    """Return the configured master_url, or None if not set."""
    try:
        return StationManager().server_conf.get("master_url")
    except Exception as e:  # noqa: BLE001
        _log.warning("master_url lookup failed: %s", e)
        return None


async def proxy_get_to_master_if_player(request: Request) -> Optional[Response]:
    """If this box is a player, fetch the same path+query from master and
    return the response wrapped in a FastAPI Response. If the box is a
    master/standalone, return None (caller proceeds with local handling).

    The proxy preserves status code, content-type, and body bytes
    verbatim — JSON endpoints stay JSON, image endpoints stay binary.

    Async because the underlying ``requests.get`` is sync; callers are
    FastAPI ``async def`` handlers and we don't want to block the
    uvicorn event loop on the upstream HTTP roundtrip. We wrap the
    sync call in ``asyncio.to_thread`` rather than migrating to
    ``httpx.AsyncClient`` — same shape as the rent_game fix in commit
    f0dda0b.

    Failure modes:
      - master_url missing on a player → 503 (config error, can't proxy)
      - master returns non-2xx → that status code is forwarded as-is
        so the caller sees master's error verbatim
      - network error / timeout → 504 with a clear message
    """
    if not is_player():
        return None

    base = _master_url()
    if not base:
        raise HTTPException(
            status_code=503,
            detail=("This is a player box but the server URL is not configured. "
                    "Set the server URL in main_config.json so PPV reads can "
                    "reach the server."),
        )

    # request.url.path includes the router prefix (e.g. /ppv/100). Query
    # params come from request.url.query as a raw string — preserve the
    # original encoding instead of round-tripping through dict/parse.
    path = request.url.path
    qs = request.url.query
    target = f"{base.rstrip('/')}{path}"
    if qs:
        target = f"{target}?{qs}"

    try:
        upstream = await asyncio.to_thread(
            requests.get, target, timeout=_PROXY_TIMEOUT_SECONDS,
        )
    except requests.RequestException as e:
        _log.warning("Proxy GET %s failed: %s", target, e)
        raise HTTPException(
            status_code=504,
            detail=f"Server at {base} is unreachable: {e}",
        )

    content_type = upstream.headers.get("Content-Type", "application/octet-stream")
    if content_type.startswith("application/json"):
        # Use the parsed JSON so JSONResponse re-serializes consistently.
        try:
            return JSONResponse(content=upstream.json(),
                                status_code=upstream.status_code)
        except ValueError:
            # Master returned a non-JSON 4xx/5xx body with json content-type.
            # Fall through to raw forwarding.
            pass

    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=content_type,
    )


def fetch_from_master(path: str, *, params: Optional[dict] = None,
                      timeout: int = _PROXY_TIMEOUT_SECONDS) -> Any:
    """Convenience: fetch a JSON response from master and return the parsed
    body. For internal callers that need master data without forwarding a
    request — e.g. enriching a player-side response with master-only data.
    Raises HTTPException on failure so the caller's endpoint surfaces the
    error to the client.
    """
    base = _master_url()
    if not base:
        raise HTTPException(status_code=503,
                            detail="Server URL not configured on this player.")
    target = f"{base.rstrip('/')}{path}"
    try:
        r = requests.get(target, params=params or None, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as e:
        raise HTTPException(status_code=504,
                            detail=f"Server fetch {target} failed: {e}")
