"""Station settings Krevon no longer has (2026-12-07): "Keep aspect ratio",
"Panscan" and the scrambling effect (a station's and a schedule slot's),
left over from the project Krevon grew out of and never used by its TVs
since. strip() takes them out of the station files once, at the server's
start; a station without them is untouched (and the schema no longer lists
them, so a file that still had one would load all the same).
"""
from __future__ import annotations

import logging
from typing import Any

_log = logging.getLogger("Krevon.retired_settings")

STATION_KEYS = ("video_keepaspect", "panscan", "video_scramble_fx")
SLOT_KEYS = ("video_scramble_fx",)


def _clean(conf: Any, top: bool = True) -> bool:
    """Remove the retired keys in place; True when anything went."""
    changed = False
    if isinstance(conf, dict):
        for k in (STATION_KEYS if top else SLOT_KEYS):
            if k in conf:
                conf.pop(k)
                changed = True
        for v in conf.values():
            if isinstance(v, (dict, list)):
                changed = _clean(v, top=False) or changed
    elif isinstance(conf, list):
        for v in conf:
            changed = _clean(v, top=False) or changed
    return changed


def strip() -> int:
    """Take the retired settings out of every station file. Returns how
    many stations changed."""
    from krevon.station_io import StationIO
    sio = StationIO()
    try:
        items = sio.load_all_station_configs()
    except Exception as e:  # noqa: BLE001
        _log.info("could not read the stations: %s", e)
        return 0
    changed = 0
    for item in items:
        doc = item.get("config") or {}
        sc = doc.get("station_conf") if isinstance(doc, dict) else None
        if not isinstance(sc, dict):
            continue
        name = sc.get("network_name")
        ok, raw, _why = sio.read_raw_station_config(name)
        if not ok or not isinstance(raw, dict) or not isinstance(raw.get("station_conf"), dict):
            continue
        if not _clean(raw["station_conf"]):
            continue
        try:
            saved, msg, _p = sio.save_station_config(
                name, raw, sio.load_and_process_all_stations(), is_update=True)
        except Exception as e:  # noqa: BLE001
            saved, msg = False, str(e)
        if saved:
            changed += 1
        else:
            _log.info("could not tidy %s: %s", name, msg)
    if changed:
        _log.info("took retired display settings out of %d station(s)", changed)
        try:
            from krevon.station_manager import StationManager
            StationManager()._reload_stations()
        except Exception as e:  # noqa: BLE001
            _log.info("station reload after tidying failed: %s", e)
    return changed
