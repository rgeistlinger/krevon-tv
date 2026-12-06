"""PPV channel bootstrap — guarantee a PPV station at channel 3 on
every master boot.

Hardwired: users never create or delete it, channel 3 is reserved.
Display fields (network_name, guide_description) remain editable via
the standard station form so an operator can rename it; channel
number + network_type + web_url stay locked (enforced in
server/api/stations.py).

The PPV browse page itself is bundled at /static/ppv/ppv.html — the
station is just a `network_type: "web"` shell that points the player
at it. Same shape as the previous user-creatable PPV station, so the
existing /ppv/* admin + /ppv/credits/* + ppv_movies.html flows all
work unchanged.

Master-only: players never auto-create stations (their config syncs
from master).
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from krevon.station_io import StationIO

_log = logging.getLogger("Krevon.ppv_bootstrap")

# Reserved channel for the PPV browse station. Hardwired: not
# configurable via the admin form. Sibling reservations: ch 1 (Guide)
# + ch 4 (Games browse) — see guide_bootstrap.py + game_rentals_pool.py.
PPV_CHANNEL = 3

# Default network_name used when bootstrapping a brand-new PPV. The
# admin can rename via the form — only the channel + network_type +
# web_url stay locked.
PPV_NETWORK_NAME = "PPV"

# Bundled PPV browse page. Substring used by _discover_ppv_channels +
# the create/update guards so any host/port/query-string variant still
# matches.
PPV_WEB_URL_FRAGMENT = "/static/ppv/ppv.html"


def _default_ppv_config() -> Dict[str, Any]:
    """Default PPV station config used when no PPV exists at boot.

    Modeled on a hand-tuned ppv_old.json from the test master
    (network_type: web, web_url to the bundled ppv.html, the modern
    variation theme). Anything the user sets via the admin form
    overwrites these on save (within the locked-field guards); the
    bootstrap only fires when no PPV station exists yet.
    """
    # Note: no content_dir. PPV resolves its movie list from
    # library_entries (filtered by category + ppv_available flag),
    # not by walking a content_dir on disk. Setting content_dir
    # here would just trigger a STATIONIO 'path does not exist'
    # warning every boot since the path is purely conceptual.
    return {
        "station_conf": {
            "network_name": PPV_NETWORK_NAME,
            "channel_number": PPV_CHANNEL,
            "network_type": "web",
            "web_url": f"{PPV_WEB_URL_FRAGMENT}?variation=krevon",
            "guide_description": "Movies on Demand!",
        }
    }


def is_ppv_station(station_conf: Dict[str, Any]) -> bool:
    """True if this station_conf shape is the bootstrapped PPV
    station (or a clone that points at the bundled ppv.html). Used by
    stations.py guards + by the discovery code in system_health.py."""
    if (station_conf.get("network_type") or "").strip().lower() != "web":
        return False
    web_url = (station_conf.get("web_url") or "").lower()
    return PPV_WEB_URL_FRAGMENT in web_url


def _find_ppv_at_channel(
    existing_configs: List[Dict[str, Any]],
    channel: int,
) -> Optional[Dict[str, Any]]:
    """Return the station already at the reserved channel (any type),
    or None if the channel is free. Mirrors guide_bootstrap pattern —
    we only check the reserved channel slot, not "is there any
    PPV-shape station anywhere," because users may have legacy
    PPV-shape stations at other channels (one existing install has one
    at ch 299, to be deleted after the bootstrap takes over)."""
    for s in existing_configs:
        try:
            if int(s.get("channel_number")) == channel:
                return s
        except (TypeError, ValueError):
            continue
    return None


def ensure_ppv_station() -> Dict[str, Any]:
    """Idempotently guarantee a PPV station at channel 3.

    Cases handled:
      - No station on ch 3 → create defaults at channel 3
      - PPV-shape station already on ch 3 → no-op (idempotent)
      - Non-PPV station already on ch 3 → log warning + leave alone
        (operator must move that station manually; we don't clobber)

    Note: Legacy PPV-shape stations at OTHER channels (e.g. an old
    ch 299 PPV from before this bootstrap) are intentionally not
    touched. Operator deletes them by hand once the new ch 3 station
    is verified working.

    Returns a summary dict for logging.
    """
    sio = StationIO()
    existing_configs = sio.load_and_process_all_stations()

    occupant = _find_ppv_at_channel(existing_configs, PPV_CHANNEL)

    if occupant is None:
        cfg = _default_ppv_config()
        net_name = cfg["station_conf"]["network_name"]
        try:
            ok, msg, _ = sio.save_station_config(
                net_name, cfg, existing_configs, is_update=False,
            )
            if ok:
                _log.info(
                    "Created default PPV station on channel %d", PPV_CHANNEL,
                )
                # Reload StationManager so the just-written file shows
                # up in in-memory indexes (station_by_channel, etc.) for
                # the running uvicorn process. Bootstraps run AFTER
                # StationManager init in headless_server.py, so without
                # this the new station is on disk but invisible to live
                # API requests until the next container restart. (Guide
                # + Games slot bootstrapping never hit this because
                # their files persisted from earlier deploys; PPV first
                # exposed the gap on 2026-05-01 with a fresh-create.)
                try:
                    from krevon.station_manager import StationManager
                    StationManager()._reload_stations()
                except Exception as _re:
                    _log.warning("StationManager reload after PPV bootstrap failed: %s", _re)
                return {"status": "created", "channel": PPV_CHANNEL}
            return {"status": "error", "error": msg}
        except Exception as e:
            _log.exception("PPV bootstrap failed: %s", e)
            return {"status": "error", "error": str(e)}

    # Something is already on ch 3. If it's the PPV station, no-op.
    # If it's anything else, warn — operator needs to move it because
    # we'll never auto-clobber.
    if is_ppv_station(occupant):
        return {"status": "ok", "channel": PPV_CHANNEL}

    _log.warning(
        "Cannot bootstrap PPV on channel %d — slot is occupied by "
        "non-PPV station '%s' (type=%s). Move that station off "
        "channel %d and restart to provision the PPV station.",
        PPV_CHANNEL,
        occupant.get("network_name"),
        occupant.get("network_type"),
        PPV_CHANNEL,
    )
    return {
        "status": "channel_blocked",
        "channel": PPV_CHANNEL,
        "blocked_by": occupant.get("network_name"),
    }
