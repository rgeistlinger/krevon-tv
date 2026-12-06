"""Bring a built-in station's untouched default text up to date.

The built-in channels (Weather, Music…) are created with default text.
When a default changes (2026-12-04: no "Krevon" in what a household's TVs
show), a station still carrying the OLD default word for word gets the
new one; anything the owner typed is left exactly as it is. Names are
never changed here: a rename also moves a station's schedule and screens,
which only the portal's own rename does.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

_log = logging.getLogger("Krevon.station_defaults")


def replace_old_default(station_conf: Dict[str, Any], key: str, old: str, new: str) -> bool:
    """Rewrite `key` in the station's own file from `old` to `new` when it
    is exactly `old`; True when the file was changed."""
    if station_conf.get(key) != old or old == new:
        return False
    name = station_conf.get("network_name")
    try:
        from krevon.station_io import StationIO
        sio = StationIO()
        ok, raw, _err = sio.read_raw_station_config(name)
        conf = (raw or {}).get("station_conf") if isinstance(raw, dict) else None
        path = sio.find_config_by_network_name(name)
        if not ok or not isinstance(conf, dict) or not path or conf.get(key) != old:
            return False
        conf[key] = new
        written, msg = sio.write_station_config(path, raw)
        if not written:
            _log.info("%s: %s not updated to the new default (%s)", name, key, msg)
            return False
        _log.info("%s: %s updated to the new default", name, key)
        try:
            from krevon.station_manager import StationManager
            StationManager()._reload_stations()
        except Exception as e:  # noqa: BLE001
            _log.info("%s: reload after the new default failed (%s)", name, e)
        return True
    except Exception as e:  # noqa: BLE001
        _log.info("%s: %s not updated to the new default (%s)", name, key, e)
        return False
