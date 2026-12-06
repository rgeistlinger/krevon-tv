"""Krevon Music channel bootstrap — guarantee the Krevon Music station at
channel 6 on every master boot.

Same shape as tvshows_bootstrap / studio_bootstrap: a `network_type: "web"`
shell pointing the player webview at the bundled /static/music/music.html
(the on-TV music hub — browse artists, albums and playlists from the music
library and play them). `web_app: "music"` tells the players to keep audio
running under the page.

Channel 6 since 2026-11-28 (moved there on request), next to TV Shows
on 5; it was 97 before. A station still on 97 is
moved to 6 on the next boot when 6 is free. One the owner put on any
other number stays where it is.

Until 2026-11-28 this station had no bootstrap: channel 97 was reserved
and the Features page named it, but it only existed where it had been made
by hand (confs/music_mockup.json on the first install), so a fresh install
had a reserved number with nothing on it. An existing hand-made station is
recognised and left exactly as it is.

With an empty music library the page says so; nothing here scans or needs
a music folder, so there is nothing to warn about on a fresh install.
Switching the Music feature off hides the channel (station_manager); the
number stays claimed.

Master-only — players never auto-create stations.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from krevon.station_io import StationIO

_log = logging.getLogger("Krevon.music_bootstrap")

MUSIC_CHANNEL = 6
OLD_MUSIC_CHANNEL = 97   # its number until 2026-11-28
# Neutral names on a household's TVs (2026-12-04); an existing install
# keeps whatever its channel is called.
MUSIC_NETWORK_NAME = "Music"
MUSIC_GUIDE_DESCRIPTION = "Play your music library by artist, album or playlist"
OLD_GUIDE_DESCRIPTION = "Krevon Music — play your music library by artist, album or playlist"
MUSIC_WEB_URL_FRAGMENT = "/static/music/music.html"
MUSIC_WEB_APP = "music"


def _default_music_config() -> Dict[str, Any]:
    return {
        "station_conf": {
            "network_name": MUSIC_NETWORK_NAME,
            "channel_number": MUSIC_CHANNEL,
            "network_type": "web",
            "web_url": MUSIC_WEB_URL_FRAGMENT,
            "web_app": MUSIC_WEB_APP,
            "guide_description": MUSIC_GUIDE_DESCRIPTION,
        }
    }


def is_music_station(station_conf: Dict[str, Any]) -> bool:
    """True for the Krevon Music station: a web station that runs the
    music hub (flagged web_app, or pointing at the bundled page)."""
    if (station_conf.get("network_type") or "").strip().lower() != "web":
        return False
    if (station_conf.get("web_app") or "") == MUSIC_WEB_APP:
        return True
    return MUSIC_WEB_URL_FRAGMENT in (station_conf.get("web_url") or "").lower()


def _find_at_channel(existing_configs: List[Dict[str, Any]],
                     channel: int) -> Optional[Dict[str, Any]]:
    for s in existing_configs:
        try:
            if int(s.get("channel_number")) == channel:
                return s
        except (TypeError, ValueError):
            continue
    return None


def _channel(s_conf: Dict[str, Any]) -> Optional[int]:
    try:
        return int(s_conf.get("channel_number"))
    except (TypeError, ValueError):
        return None


def _move(s_conf: Dict[str, Any]) -> bool:
    """Rewrite the station's own file with the new number (the rest of it
    exactly as it is) and reload; False if anything stands in the way."""
    sio = StationIO()
    name = s_conf.get("network_name")
    try:
        ok, raw, _err = sio.read_raw_station_config(name)
        conf = (raw or {}).get("station_conf") if isinstance(raw, dict) else None
        path = sio.find_config_by_network_name(name)
        if not ok or not isinstance(conf, dict) or not path:
            return False
        conf["channel_number"] = MUSIC_CHANNEL
        written, msg = sio.write_station_config(path, raw)
        if not written:
            _log.warning("Krevon Music could not be moved to channel %d: %s",
                         MUSIC_CHANNEL, msg)
            return False
        _log.info("Krevon Music moved from channel %d to %d",
                  OLD_MUSIC_CHANNEL, MUSIC_CHANNEL)
        try:
            from krevon.station_manager import StationManager
            StationManager()._reload_stations()
        except Exception as _re:  # noqa: BLE001
            _log.warning("StationManager reload after moving Krevon Music "
                         "failed: %s", _re)
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("Krevon Music could not be moved to channel %d: %s",
                     MUSIC_CHANNEL, e)
        return False


def ensure_music_station() -> Dict[str, Any]:
    """Idempotently guarantee the Krevon Music station at MUSIC_CHANNEL.

      - channel free, no music hub anywhere → create defaults
      - music hub already there             → no-op
      - music hub on its old channel (97)   → move it here
      - music hub on another channel        → leave it (never a twin)
      - other station there                 → warn + leave it alone
    """
    sio = StationIO()
    existing_configs = sio.load_and_process_all_stations()
    occupant = _find_at_channel(existing_configs, MUSIC_CHANNEL)

    if occupant is None:
        for s_conf in existing_configs:
            if is_music_station(s_conf):
                if _channel(s_conf) == OLD_MUSIC_CHANNEL and _move(s_conf):
                    return {"status": "relocated", "channel": MUSIC_CHANNEL}
                _log.info("Krevon Music is on channel %s; channel %d stays "
                          "reserved for it", s_conf.get("channel_number"),
                          MUSIC_CHANNEL)
                return {"status": "elsewhere",
                        "channel": s_conf.get("channel_number")}
        cfg = _default_music_config()
        try:
            ok, msg, _ = sio.save_station_config(
                cfg["station_conf"]["network_name"], cfg,
                existing_configs, is_update=False,
            )
            if ok:
                _log.info("Created Krevon Music station on channel %d",
                          MUSIC_CHANNEL)
                try:
                    from krevon.station_manager import StationManager
                    StationManager()._reload_stations()
                except Exception as _re:  # noqa: BLE001
                    _log.warning(
                        "StationManager reload after Krevon Music bootstrap "
                        "failed: %s", _re)
                return {"status": "created", "channel": MUSIC_CHANNEL}
            return {"status": "error", "error": msg}
        except Exception as e:  # noqa: BLE001
            _log.exception("Krevon Music bootstrap failed: %s", e)
            return {"status": "error", "error": str(e)}

    if is_music_station(occupant):
        from krevon.station_defaults import replace_old_default
        replace_old_default(occupant, "guide_description",
                            OLD_GUIDE_DESCRIPTION, MUSIC_GUIDE_DESCRIPTION)
        return {"status": "ok", "channel": MUSIC_CHANNEL}

    _log.warning(
        "Cannot bootstrap Krevon Music on channel %d — slot occupied by '%s' "
        "(type=%s). Move it and restart to provision Krevon Music.",
        MUSIC_CHANNEL, occupant.get("network_name"),
        occupant.get("network_type"),
    )
    return {"status": "channel_blocked", "channel": MUSIC_CHANNEL,
            "blocked_by": occupant.get("network_name")}
