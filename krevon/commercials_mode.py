"""A station's "Commercials" setting (2026-12-07), one of three:

- ``classic``      — ad breaks, the half-hour grid (the default);
- ``on_grid``      — no commercials, shows still on :00/:30 (what
                     ``commercial_free: true`` always meant);
- ``back_to_back`` — no commercials, episodes back to back off the grid
                     with only the Coming Up card between them
                     (scheduler_v2/back_to_back.py).

``commercial_free`` stays the flag the rest of Krevon reads: it is worked out
from the setting on every load and save (true for both no-commercial
choices), and a file without ``commercials`` reads as it always did.
"""
from __future__ import annotations

from typing import Any, Dict

CLASSIC = "classic"
ON_GRID = "on_grid"
BACK_TO_BACK = "back_to_back"
MODES = (CLASSIC, ON_GRID, BACK_TO_BACK)


def mode_of(conf: Dict[str, Any]) -> str:
    m = conf.get("commercials")
    if m in MODES:
        return m
    return ON_GRID if conf.get("commercial_free") else CLASSIC


def is_back_to_back(conf: Dict[str, Any]) -> bool:
    return (conf.get("network_type") or "standard") == "standard" and mode_of(conf) == BACK_TO_BACK


def normalize(conf: Dict[str, Any]) -> Dict[str, Any]:
    """Both keys, agreeing (in place)."""
    m = mode_of(conf)
    conf["commercials"] = m
    conf["commercial_free"] = m != CLASSIC
    return conf
