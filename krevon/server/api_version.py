"""API versioning for the Krevon HTTP server.

This module is the single source of truth for what "API version" the
server currently implements and what range of client versions it will
accept. Both the /version endpoint and the request-validating
middleware read their constants from here, so a single-line change
to KREVON_API_VERSION / KREVON_API_MIN_CLIENT_VERSION is enough to bump
the contract.

-----------------------------------------------------------------------
Why bother?
-----------------------------------------------------------------------
The Krevon server and the iOS remote app are released on independent
schedules. Without a version contract, any breaking change on either
side produces a mysterious failure on the other: old iOS binaries
pulled from the pocket weeks later try to parse a new response shape
and show blank screens or "Network error" alerts. A version header
lets us detect the mismatch up-front and surface a clear message
instead.

-----------------------------------------------------------------------
The contract (v1)
-----------------------------------------------------------------------
Clients SHOULD send an ``X-Krevon-API-Version`` header with every
request, set to an integer matching the API version they were
built against.

The server reads that header and, on every request:

- Header absent                 -> treat as legacy v1, allow through.
                                    This is the grace period so the
                                    existing iOS build keeps working
                                    on day one without any app-side
                                    changes. A future server version
                                    can drop this fallback once every
                                    deployed client is sending the
                                    header.
- Header present, int parse ok:
    * client_version < MIN       -> 426 Upgrade Required,
                                    error=client_too_old, tells the
                                    client which version the server
                                    needs.
    * client_version > CURRENT   -> 426 Upgrade Required,
                                    error=server_too_old, tells the
                                    client what the server supports
                                    so the app can prompt the user
                                    to update Krevon on the appliance.
    * MIN <= client <= CURRENT   -> allow through.
- Header present but not a valid integer -> 400 Bad Request.

Every response from an API route also carries the server's current
version back to the client as a response header, so a client can
discover the server version from any round trip without a separate
call to /version.

-----------------------------------------------------------------------
Exempt paths
-----------------------------------------------------------------------
Static assets, the root index, the favicon, and the /version endpoint
itself are not subject to the version check. A client with no idea
what version the server speaks can always GET /version to find out.
"""

from __future__ import annotations

import logging
import os
from typing import Iterable

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

# -----------------------------------------------------------------------
# Constants. Bump these in LOCKSTEP with actual API changes.
# -----------------------------------------------------------------------

KREVON_API_VERSION: int = 1
"""The API version the server currently implements."""

KREVON_API_MIN_CLIENT_VERSION: int = 1
"""The oldest client version the server still accepts."""

VERSION_HEADER: str = "x-krevon-api-version"
"""HTTP header name clients use to announce their API version. Starlette
lowercases header names on access; we match that here so lookups are
case-consistent."""


_log = logging.getLogger("Krevon.api_version")


_EXACT_EXEMPT = frozenset({
    "",           # safety for edge-case clients that send no path
    "/",          # root index
    "/version",   # version discovery endpoint
    "/favicon.ico",
})
"""Paths that must match EXACTLY to be exempt. Using exact match here
means /versioned or /version-legacy correctly hit the version check
instead of being mistaken for /version via a prefix collision."""

_PREFIX_EXEMPT = (
    "/static/",   # static file mount
    "/_next/",    # reserved for any future bundled JS framework
)
"""Path prefixes (with trailing slash) that exempt everything below
them. Trailing slash is load-bearing: /static/ matches /static/app.css
but NOT /static-api."""


def _exempt_paths() -> Iterable[str]:
    """Back-compat accessor used by test_api_version_middleware.

    Returns the union of exact and prefix exempt paths. Callers should
    prefer _is_exempt() for the real check.
    """
    return tuple(_EXACT_EXEMPT) + _PREFIX_EXEMPT


def _is_exempt(path: str) -> bool:
    if path in _EXACT_EXEMPT:
        return True
    for prefix in _PREFIX_EXEMPT:
        if path.startswith(prefix):
            return True
    return False


def _detect_server_build() -> str:
    """What code is running (krevon/build_id.py: KREVON_BUILD, the apps'
    build files, git only in a git checkout), else 'unknown'. Called once
    at import time so /version never forks git."""
    from krevon.build_id import current_build
    return current_build() or "unknown"


SERVER_BUILD: str = _detect_server_build()


# -----------------------------------------------------------------------
# Middleware
# -----------------------------------------------------------------------

class APIVersionMiddleware(BaseHTTPMiddleware):
    """Starlette middleware that validates the X-Krevon-API-Version header.

    Installs on the FastAPI app with
    ``app.add_middleware(APIVersionMiddleware)``. Every request is
    gated except for the paths returned by ``_exempt_paths()``. See
    the module docstring for the full contract.
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        # Skip static/index/version routes entirely.
        if _is_exempt(path):
            response = await call_next(request)
            # Still advertise the server version on exempt routes so
            # a client hitting / or /version gets a consistent hint.
            response.headers[VERSION_HEADER] = str(KREVON_API_VERSION)
            return response

        raw = request.headers.get(VERSION_HEADER)

        if raw is None:
            # Grace period: missing header is treated as legacy v1.
            # When we eventually drop the grace period we'll swap
            # this branch for a 400 with a clear message.
            client_version = 1
        else:
            try:
                client_version = int(raw)
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_api_version_header",
                        "message": f"{VERSION_HEADER} must be an integer, got {raw!r}.",
                    },
                    headers={VERSION_HEADER: str(KREVON_API_VERSION)},
                )

        if client_version < KREVON_API_MIN_CLIENT_VERSION:
            return JSONResponse(
                status_code=426,
                content={
                    "error": "client_too_old",
                    "message": (
                        f"This server requires client API version "
                        f"{KREVON_API_MIN_CLIENT_VERSION} or higher. "
                        f"Client sent {client_version}. Please update "
                        f"the Krevon remote app."
                    ),
                    "client_version": client_version,
                    "server_api_version": KREVON_API_VERSION,
                    "server_min_client_version": KREVON_API_MIN_CLIENT_VERSION,
                },
                headers={VERSION_HEADER: str(KREVON_API_VERSION)},
            )

        if client_version > KREVON_API_VERSION:
            return JSONResponse(
                status_code=426,
                content={
                    "error": "server_too_old",
                    "message": (
                        f"This server only implements API version "
                        f"{KREVON_API_VERSION}. Client requested "
                        f"{client_version}. Please update Krevon "
                        f"on the appliance."
                    ),
                    "client_version": client_version,
                    "server_api_version": KREVON_API_VERSION,
                    "server_min_client_version": KREVON_API_MIN_CLIENT_VERSION,
                },
                headers={VERSION_HEADER: str(KREVON_API_VERSION)},
            )

        response = await call_next(request)
        response.headers[VERSION_HEADER] = str(KREVON_API_VERSION)
        return response
