"""Read / write the schedule auto-extender config.

Stored at ``runtime/auto_extend_config.json`` so it's:
- Persistent across restarts
- Editable via the master portal UI without touching main_config.json
- Hot-reloadable — the agent re-reads on every tick, so a portal save
  takes effect within one tick interval (default 1 minute)

Schema
------
``enabled`` (bool, default false): master switch. False = agent ticks
    but takes no action.

``trigger_within_days`` (int, 1-90, default 7): if a station's
    schedule ends sooner than ``trigger_within_days`` from now, queue
    an extension for it.

``extend_by`` (str: "day" | "week" | "month", default "week"): how
    much to add per extension. Maps directly to the existing
    ``LiquidSchedule._increment`` semantics so we get identical
    behavior to the manual "Add 1 Week" button in the portal.

``check_interval_minutes`` (int, 5-1440, default 60): wake-up interval
    for the agent's tick loop. 60 (hourly) is a reasonable default —
    schedules don't change minute-to-minute, and the agent does
    nothing in 99% of ticks. Lower values make the response to a
    portal config save faster at the cost of more (cheap) wake-ups.

Defaults are deliberately conservative — agent ships disabled. User
must explicitly turn it on via the portal so we never silently
modify their schedule data on first deploy.

Why a JSON file rather than main_config.json
--------------------------------------------
main_config.json is owned by the user and edited by hand for static
deployment config (ports, role, master_url). Writing to it from the
portal would (a) risk clobbering a hand-edited comment-or-formatting
choice, (b) require shipping a Pydantic schema migration on every
schema tweak, (c) make hot-reload awkward because the rest of
main_config.json is loaded once at boot. A separate file dedicated
to portal-managed agent settings sidesteps all three.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from typing import Any, Dict

_log = logging.getLogger("Krevon.auto_extend_config")

DEFAULT_CONFIG_PATH = "runtime/auto_extend_config.json"

# On by default (2026-11-28): a new install that builds its first week
# of schedules otherwise goes to dead air when that week runs out, with
# nothing telling the owner why. An install that has saved its own
# setting (runtime/auto_extend_config.json) is unaffected.
DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "trigger_within_days": 7,
    "extend_by": "week",
    "check_interval_minutes": 60,
}

VALID_EXTEND_BY = {"day", "week", "month"}


def load(path: str = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    """Return current config, merged on top of defaults.

    Missing file → defaults. Unparseable file → defaults + warn. Any
    keys not in DEFAULTS are dropped silently (forward compatibility:
    a future field added by a newer version doesn't crash an older
    one running off the same file).
    """
    cfg = dict(DEFAULTS)
    if not os.path.exists(path):
        return cfg
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            _log.warning("auto_extend config at %s is not an object — using defaults", path)
            return cfg
        for k, v in raw.items():
            if k in DEFAULTS:
                cfg[k] = v
    except (OSError, json.JSONDecodeError) as e:
        _log.warning("Failed reading auto_extend config %s: %s — using defaults", path, e)
    # Defensive normalization — even if disk had a bad value, return
    # something safe.
    return _normalize(cfg)


def save(updates: Dict[str, Any], path: str = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    """Merge ``updates`` into existing config and persist atomically.

    Returns the post-save merged config. Validates each field and
    raises ValueError on bad values rather than silently ignoring
    them — the portal needs the feedback to show a clear error.
    """
    current = load(path)
    merged = dict(current)
    for k, v in updates.items():
        if k not in DEFAULTS:
            raise ValueError(f"Unknown config key: {k!r}")
        merged[k] = v
    merged = _validate(merged)

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=os.path.basename(path) + ".",
        suffix=".tmp",
        dir=os.path.dirname(path) or ".",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(merged, f, indent=2)
        os.chmod(tmp_path, 0o644)   # mkstemp makes 0600
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise

    _log.info("auto_extend config saved: %s", merged)
    return merged


def _validate(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Raise ValueError on any field that isn't safe to act on."""
    if not isinstance(cfg.get("enabled"), bool):
        raise ValueError("'enabled' must be true or false")
    twd = cfg.get("trigger_within_days")
    if not isinstance(twd, int) or twd < 1 or twd > 90:
        raise ValueError("'trigger_within_days' must be int 1-90")
    eb = cfg.get("extend_by")
    if eb not in VALID_EXTEND_BY:
        raise ValueError(f"'extend_by' must be one of {sorted(VALID_EXTEND_BY)}")
    cim = cfg.get("check_interval_minutes")
    if not isinstance(cim, int) or cim < 5 or cim > 1440:
        raise ValueError("'check_interval_minutes' must be int 5-1440")
    return cfg


def _normalize(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Best-effort coercion for tolerant load (so a hand-edit typo
    doesn't crash the agent — it falls back to defaults for the bad
    field instead). Validate-on-save is the strict gate; load is
    permissive."""
    out = dict(DEFAULTS)
    for k, default in DEFAULTS.items():
        v = cfg.get(k, default)
        if k == "enabled":
            out[k] = bool(v) if isinstance(v, (bool, int)) else default
        elif k in ("trigger_within_days", "check_interval_minutes"):
            try:
                out[k] = int(v)
            except (TypeError, ValueError):
                out[k] = default
        elif k == "extend_by":
            out[k] = v if v in VALID_EXTEND_BY else default
        else:
            out[k] = v
    return out
