"""TV Shows channel bootstrap — guarantee a TV Shows station at channel 5
on every master boot.

Same shape as ppv_bootstrap: a `network_type: "web"`
shell that points the player webview at the bundled /static/tv_shows_tv.html
(the on-TV Netflix-style TV Shows hub — browse the library, resume, autoplay).
The catalog + native playback all run off the master; players forward
watch-progress there with the media secret.

History: first hand-made on ch 6, moved to 96 in the 2026-09-26 system-
channel realignment, and to 5 on 2026-11-28 (the retired DVD channel's
spot). The relocation branch below moves an existing station on boot.
Together with features.tvshows + the station_manager binding this makes it a
toggleable system channel (off → hidden from the guide, number stays claimed).

Display fields (network_name, guide_description) stay editable via the station
form; channel number + network_type + web_url are the locked identity.
Master-only — players never auto-create stations (their config syncs from
master).
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from krevon.station_io import StationIO

_log = logging.getLogger("Krevon.tvshows_bootstrap")

# Reserved channel for the on-TV TV Shows station.
TVSHOWS_CHANNEL = 5
TVSHOWS_NETWORK_NAME = "TV Shows"
# Bundled on-TV TV Shows hub. Substring match so any host/port/cache-bust
# query variant (e.g. ?v=20260626a on the existing station) still resolves
# to "this is the TV Shows station".
TVSHOWS_WEB_URL_FRAGMENT = "/static/tv_shows_tv.html"


def _default_tvshows_config() -> Dict[str, Any]:
    """Default TV Shows station config, used only when its channel is free at boot."""
    return {
        "station_conf": {
            "network_name": TVSHOWS_NETWORK_NAME,
            "channel_number": TVSHOWS_CHANNEL,
            "network_type": "web",
            "web_url": TVSHOWS_WEB_URL_FRAGMENT,
            "guide_description": "TV Shows — browse, resume & binge your library",
        }
    }


def is_tvshows_station(station_conf: Dict[str, Any]) -> bool:
    """True if this station_conf is the bootstrapped TV Shows station (or a
    clone pointing at the bundled tv_shows_tv.html)."""
    if (station_conf.get("network_type") or "").strip().lower() != "web":
        return False
    web_url = (station_conf.get("web_url") or "").lower()
    return TVSHOWS_WEB_URL_FRAGMENT in web_url


def _find_at_channel(existing_configs: List[Dict[str, Any]],
                     channel: int) -> Optional[Dict[str, Any]]:
    """Return whatever station occupies the reserved channel, or None."""
    for s in existing_configs:
        try:
            if int(s.get("channel_number")) == channel:
                return s
        except (TypeError, ValueError):
            continue
    return None


def ensure_tvshows_station() -> Dict[str, Any]:
    """Idempotently guarantee a TV Shows station at TVSHOWS_CHANNEL.

      - channel free              → create defaults
      - TV Shows already there → no-op (recognizes the hand-made station)
      - other station there    → warn + leave it alone (never clobber)
    """
    sio = StationIO()
    existing_configs = sio.load_and_process_all_stations()
    occupant = _find_at_channel(existing_configs, TVSHOWS_CHANNEL)

    if occupant is None:
        # Relocation (2026-09-26 system-channel realignment): if our
        # station exists on some OTHER channel, MOVE it here instead of
        # creating a twin.
        for s_conf in existing_configs:
            if is_tvshows_station(s_conf) and int(s_conf.get("channel_number") or -1) != TVSHOWS_CHANNEL:
                try:
                    from krevon.station_io import StationIO as _SIO
                    _sio2 = _SIO()
                    nm = s_conf.get("network_name")
                    okr, raw, _e = _sio2.read_raw_station_config(nm)
                    sc = (raw or {}).get("station_conf") or raw
                    if okr and sc:
                        old = sc.get("channel_number")
                        sc["channel_number"] = TVSHOWS_CHANNEL
                        pth = _sio2.find_config_by_network_name(nm)
                        ok2, msg2 = _sio2.write_station_config(pth, raw)
                        if ok2:
                            _log.info("%s relocated ch %s -> %s", nm, old, TVSHOWS_CHANNEL)
                            from krevon.station_manager import StationManager as _SM2
                            _SM2()._reload_stations()
                            return {"status": "relocated", "channel": TVSHOWS_CHANNEL}
                except Exception as _re:  # noqa: BLE001
                    _log.warning("relocation failed: %s", _re)
                break
        cfg = _default_tvshows_config()
        net_name = cfg["station_conf"]["network_name"]
        try:
            ok, msg, _ = sio.save_station_config(
                net_name, cfg, existing_configs, is_update=False,
            )
            if ok:
                _log.info("Created default TV Shows station on channel %d",
                          TVSHOWS_CHANNEL)
                # Reload so the just-written station shows up in the running
                # process's in-memory indexes (same gap PPV hit on a
                # fresh create — bootstraps run after StationManager init).
                try:
                    from krevon.station_manager import StationManager
                    StationManager()._reload_stations()
                except Exception as _re:  # noqa: BLE001
                    _log.warning("StationManager reload after TV Shows bootstrap failed: %s", _re)
                return {"status": "created", "channel": TVSHOWS_CHANNEL}
            return {"status": "error", "error": msg}
        except Exception as e:  # noqa: BLE001
            _log.exception("TV Shows bootstrap failed: %s", e)
            return {"status": "error", "error": str(e)}

    if is_tvshows_station(occupant):
        return {"status": "ok", "channel": TVSHOWS_CHANNEL}

    _log.warning(
        "Cannot bootstrap TV Shows on channel %d — slot occupied by non-TV-Shows "
        "station '%s' (type=%s). Move it and restart to provision TV Shows.",
        TVSHOWS_CHANNEL, occupant.get("network_name"), occupant.get("network_type"),
    )
    return {"status": "channel_blocked", "channel": TVSHOWS_CHANNEL,
            "blocked_by": occupant.get("network_name")}
