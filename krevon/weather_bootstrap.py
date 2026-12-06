"""Weather channel bootstrap — guarantee a Weather station at channel 2
on every master boot.

Hardwired: users never create or delete it, channel 2 is reserved.
Display fields (network_name, guide_description) remain editable via
the standard station form; channel number + network_type + web_url
stay locked the same way PPV (ch 3) does.

The weather channel page itself is bundled at /static/weather/ — the
station is a `network_type: "web"` shell that points the player at the
self-contained channel page. Phase 1 ships with the mockup's static
demo data; later phases swap to live /weather/snapshot fetches from
master.

Master-only: players never auto-create stations.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from krevon.station_io import StationIO

_log = logging.getLogger("Krevon.weather_bootstrap")

WEATHER_CHANNEL = 2
WEATHER_NETWORK_NAME = "Weather"
WEATHER_GUIDE_DESCRIPTION = "Local weather and the forecast"
OLD_GUIDE_DESCRIPTION = "Krevon Weather"   # the default before 2026-12-04
WEATHER_WEB_URL_FRAGMENT = "/static/weather/"


def _default_weather_config() -> Dict[str, Any]:
    return {
        "station_conf": {
            "network_name": WEATHER_NETWORK_NAME,
            "channel_number": WEATHER_CHANNEL,
            "network_type": "web",
            "web_url": WEATHER_WEB_URL_FRAGMENT,
            "guide_description": WEATHER_GUIDE_DESCRIPTION,
        }
    }


def is_weather_station(station_conf: Dict[str, Any]) -> bool:
    if (station_conf.get("network_type") or "").strip().lower() != "web":
        return False
    web_url = (station_conf.get("web_url") or "").lower()
    return WEATHER_WEB_URL_FRAGMENT in web_url


def _find_at_channel(
    existing_configs: List[Dict[str, Any]],
    channel: int,
) -> Optional[Dict[str, Any]]:
    for s in existing_configs:
        try:
            if int(s.get("channel_number")) == channel:
                return s
        except (TypeError, ValueError):
            continue
    return None


def ensure_weather_station() -> Dict[str, Any]:
    """Idempotently guarantee a Weather station at channel 2.

    Same shape as ensure_ppv_station — see ppv_bootstrap.py for the
    rationale on each branch (StationManager reload after first
    create, non-clobber when a non-weather station occupies the slot,
    etc.)."""
    sio = StationIO()
    existing_configs = sio.load_and_process_all_stations()

    occupant = _find_at_channel(existing_configs, WEATHER_CHANNEL)

    if occupant is None:
        cfg = _default_weather_config()
        net_name = cfg["station_conf"]["network_name"]
        try:
            ok, msg, _ = sio.save_station_config(
                net_name, cfg, existing_configs, is_update=False,
            )
            if ok:
                _log.info(
                    "Created default Weather station on channel %d", WEATHER_CHANNEL,
                )
                try:
                    from krevon.station_manager import StationManager
                    StationManager()._reload_stations()
                except Exception as _re:
                    _log.warning("StationManager reload after Weather bootstrap failed: %s", _re)
                return {"status": "created", "channel": WEATHER_CHANNEL}
            return {"status": "error", "error": msg}
        except Exception as e:
            _log.exception("Weather bootstrap failed: %s", e)
            return {"status": "error", "error": str(e)}

    if is_weather_station(occupant):
        from krevon.station_defaults import replace_old_default
        replace_old_default(occupant, "guide_description",
                            OLD_GUIDE_DESCRIPTION, WEATHER_GUIDE_DESCRIPTION)
        return {"status": "ok", "channel": WEATHER_CHANNEL}

    _log.warning(
        "Cannot bootstrap Weather on channel %d — slot is occupied by "
        "non-weather station '%s' (type=%s). Move that station off "
        "channel %d and restart to provision the Weather station.",
        WEATHER_CHANNEL,
        occupant.get("network_name"),
        occupant.get("network_type"),
        WEATHER_CHANNEL,
    )
    return {
        "status": "channel_blocked",
        "channel": WEATHER_CHANNEL,
        "blocked_by": occupant.get("network_name"),
    }
