"""Studio channel bootstrap — guarantee the Studio station at channel 99
on every master boot (2026-09-25, the couch-side face of the Lineup
rules engine).

Same shape as tvshows_bootstrap / ppv_bootstrap: a
`network_type: "web"` shell pointing the player webview at the bundled
/static/studio_tv.html — the 10-foot, d-pad, PIN-gated station manager
(pause/resume/restart rules, rebuild with progress). Channel 99 was
Lab TV's number during the graduation test wave; it was chosen for
Studio the same day the sandbox was torn down.

Master-only — players never auto-create stations.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from krevon.station_io import StationIO

_log = logging.getLogger("Krevon.studio_bootstrap")

STUDIO_CHANNEL = 99
STUDIO_NETWORK_NAME = "Studio"
STUDIO_WEB_URL_FRAGMENT = "/static/studio_tv.html"


def _default_studio_config() -> Dict[str, Any]:
    return {
        "station_conf": {
            "network_name": STUDIO_NETWORK_NAME,
            "channel_number": STUDIO_CHANNEL,
            "network_type": "web",
            "web_url": STUDIO_WEB_URL_FRAGMENT,
            "guide_description":
                "Studio — manage your stations from the couch (PIN)",
        }
    }


def is_studio_station(station_conf: Dict[str, Any]) -> bool:
    if (station_conf.get("network_type") or "").strip().lower() != "web":
        return False
    return STUDIO_WEB_URL_FRAGMENT in (station_conf.get("web_url") or "").lower()


def _find_at_channel(existing_configs: List[Dict[str, Any]],
                     channel: int) -> Optional[Dict[str, Any]]:
    for s in existing_configs:
        try:
            if int(s.get("channel_number")) == channel:
                return s
        except (TypeError, ValueError):
            continue
    return None


def ensure_studio_station() -> Dict[str, Any]:
    """Idempotently guarantee the Studio station at channel 99."""
    sio = StationIO()
    existing_configs = sio.load_and_process_all_stations()
    occupant = _find_at_channel(existing_configs, STUDIO_CHANNEL)

    if occupant is None:
        cfg = _default_studio_config()
        try:
            ok, msg, _ = sio.save_station_config(
                cfg["station_conf"]["network_name"], cfg,
                existing_configs, is_update=False,
            )
            if ok:
                _log.info("Created Studio station on channel %d",
                          STUDIO_CHANNEL)
                try:
                    from krevon.station_manager import StationManager
                    StationManager()._reload_stations()
                except Exception as _re:  # noqa: BLE001
                    _log.warning(
                        "StationManager reload after Studio bootstrap "
                        "failed: %s", _re)
                return {"status": "created", "channel": STUDIO_CHANNEL}
            return {"status": "error", "error": msg}
        except Exception as e:  # noqa: BLE001
            _log.exception("Studio bootstrap failed: %s", e)
            return {"status": "error", "error": str(e)}

    if is_studio_station(occupant):
        return {"status": "ok", "channel": STUDIO_CHANNEL}

    _log.warning(
        "Cannot bootstrap Studio on channel %d — slot occupied by '%s' "
        "(type=%s). Move it and restart to provision Studio.",
        STUDIO_CHANNEL, occupant.get("network_name"),
        occupant.get("network_type"),
    )
    return {"status": "channel_blocked", "channel": STUDIO_CHANNEL,
            "blocked_by": occupant.get("network_name")}
