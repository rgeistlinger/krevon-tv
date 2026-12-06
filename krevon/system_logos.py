"""The built-in channels' logos (2026-12-01: "fresh servers should get
our channel logos for the builtin system channels").

The logos ship in runtime/system_logos/ — the Docker image overlays the
shipped runtime files onto the server's runtime folder at every start,
and the Mac and Windows server apps copy the ones they lack into their
data folder (shipped_runtime). Uploaded logos live in runtime/
channel_logos/, which is the owner's.

give_missing() gives each built-in channel (Guide, Weather, PPV, Games
and its rental slots, TV Shows, Krevon Music, Studio) its logo when the
station has never had one: a station whose file has a channel_logo key
at all — even an empty one the owner cleared — is left alone.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

_log = logging.getLogger("Krevon.system_logos")

FOLDER = "runtime/system_logos"
FILES = {
    "guide": "guide.webp",
    "weather": "weather.webp",
    "ppv": "ppv.webp",
    "games": "games.webp",
    "tvshows": "tvshows.webp",
    "music": "music.webp",
    "studio": "studio.webp",
}


def path_for(kind: str) -> str:
    """The logo's path as a station's channel_logo names it."""
    return f"{FOLDER}/{FILES[kind]}"


def kind_of(sc: Dict[str, Any]) -> Optional[str]:
    """Which built-in channel this station is, or None."""
    ntype = (sc.get("network_type") or "").strip().lower()
    if ntype == "guide":
        return "guide"
    if ntype == "emulator":
        return "games"
    if ntype == "web" and "games_tv_browse" in (sc.get("web_url") or ""):
        return "games"
    from krevon import (music_bootstrap, ppv_bootstrap, studio_bootstrap,
                        tvshows_bootstrap, weather_bootstrap)
    for kind, test in (("weather", weather_bootstrap.is_weather_station),
                       ("ppv", ppv_bootstrap.is_ppv_station),
                       ("tvshows", tvshows_bootstrap.is_tvshows_station),
                       ("music", music_bootstrap.is_music_station),
                       ("studio", studio_bootstrap.is_studio_station)):
        try:
            if test(sc):
                return kind
        except Exception:  # noqa: BLE001
            continue
    return None


def give_missing() -> int:
    """Give built-in channels that never had a logo theirs. Returns how
    many stations got one."""
    from krevon.station_io import StationIO
    sio = StationIO()
    given = 0
    try:
        items = sio.load_all_station_configs()
    except Exception as e:  # noqa: BLE001
        _log.info("could not read the stations: %s", e)
        return 0
    for item in items:
        doc = item.get("config") or {}
        sc = doc.get("station_conf") if isinstance(doc, dict) else None
        if not isinstance(sc, dict) or "channel_logo" in sc:
            continue
        kind = kind_of(sc)
        if not kind or not os.path.isfile(path_for(kind)):
            continue
        name = sc.get("network_name")
        ok, raw, _why = sio.read_raw_station_config(name)
        if not ok or not isinstance(raw, dict) or \
                "channel_logo" in (raw.get("station_conf") or {}):
            continue
        raw["station_conf"]["channel_logo"] = path_for(kind)
        try:
            saved, msg, _p = sio.save_station_config(
                name, raw, sio.load_and_process_all_stations(), is_update=True)
        except Exception as e:  # noqa: BLE001
            saved, msg = False, str(e)
        if saved:
            given += 1
        else:
            _log.info("could not give %s its logo: %s", name, msg)
    if given:
        _log.info("gave %d built-in channel(s) their logo", given)
        try:
            from krevon.station_manager import StationManager
            StationManager()._reload_stations()
        except Exception as e:  # noqa: BLE001
            _log.info("station reload after the logos failed: %s", e)
    return given
