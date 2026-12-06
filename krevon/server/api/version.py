"""GET /version endpoint.

Public, unauthenticated, exempt from the API version header check so
a brand-new client with no idea what version the server speaks can
call it first to find out.

Response shape is intentionally minimal and stable:

    {
        "name": "Krevon",
        "version": "1.0.0",
        "api_version": 1,
        "min_client_version": 1,
        "build": "<git short sha | env var | 'unknown'>"
    }

``version`` is the product release (krevon.__version__) — for people
and for update checks. Clients should use ``api_version`` to decide whether they can talk to
this server, ``min_client_version`` to decide whether they need to
upgrade themselves, and ``build`` for diagnostics / crash reports.
"""

from fastapi import APIRouter

from krevon import __version__

from krevon.server.api_version import (
    KREVON_API_VERSION,
    KREVON_API_MIN_CLIENT_VERSION,
    SERVER_BUILD,
)

router = APIRouter(tags=["version"])


@router.get("/version")
def get_version():
    return {
        "name": "Krevon",
        "version": __version__,
        "api_version": KREVON_API_VERSION,
        "min_client_version": KREVON_API_MIN_CLIENT_VERSION,
        "build": SERVER_BUILD,
    }
