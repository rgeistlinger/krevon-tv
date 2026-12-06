"""Background agent that keeps every station's on-TV screens rendered.

For each station the master keeps, in ``runtime/screens/``:
  * a Station ID (stations with a schedule) — shown in place of the
    black "be right back" filler;
  * Goodnight + Off-air (stations whose schedule has an off-air period
    coming) — saying when the channel is back and what is on first;
  * a Stand-by still (every station).
The TVs get them through the runtime-asset sync (release review
2026-11-28). See krevon/screens.py for the file names and the order in
which a player picks a file.

Same manners as the Coming Up Next agent: a singleton daemon thread,
paced, idempotent (a file whose content key still matches is left
alone, so tonight's Goodnight is rendered again only when the return
time or the first show changes). It renders at most ``per_tick_cap``
clips a tick, never while the master is busy (a schedule build, a
transcode, an import, a scan …), each one in its own niced process with
two encoder threads and a time limit, so the box never feels it.

Settings: main_config.json ``screens`` block
    {"enabled": true, "interval_seconds": 120, "per_tick_cap": 1,
     "startup_delay_seconds": 90}
A station that names its own sign_off_video / off_air_video /
standby_image keeps it: nothing is rendered for that screen.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from krevon import screens as S
from krevon.agent_supervisor import supervised

_log = logging.getLogger("Krevon.screens_agent")

_DEFAULT_INTERVAL_SECONDS = 120
_DEFAULT_PER_TICK_CAP = 1
_DEFAULT_STARTUP_DELAY_SECONDS = 90
# A clip that takes longer than this is wedged, not slow (an off-air
# loop takes about two minutes at the lowest priority).
_JOB_TIMEOUT = {"id": 600, "goodnight": 900, "offair": 1800, "standby": 120}
_ORDER = {"standby": 0, "goodnight": 1, "offair": 2, "id": 3}
# A render that failed is tried again after this long (and says so once).
_RETRY_FAILED_SECONDS = 6 * 3600


class Plan:
    """What every station should have: render jobs, the screens a
    station names its own file for, and the stations that exist."""

    def __init__(self):
        self.jobs: List[dict] = []
        self.custom: set = set()
        self.present: set = set()


class _Singleton:
    instance: Optional["ScreensAgent"] = None
    lock = threading.Lock()


class ScreensAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._noted: set = set()
        self._failed: Dict[tuple, float] = {}
        self._thread = threading.Thread(
            target=supervised(self._run, "screens_agent", self),
            name="screens-agent", daemon=True)

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ----- loop -----

    def _run(self) -> None:
        if not _is_master():
            return
        cfg = load_config()
        if not cfg.get("enabled", True):
            _log.info("screens_agent: switched off in settings")
            return
        delay = float(cfg.get("startup_delay_seconds", _DEFAULT_STARTUP_DELAY_SECONDS))
        if delay > 0 and self._stop.wait(delay):
            return
        _log.info("screens_agent: started")
        caught_up_logged = False
        while not self._stop.is_set():
            cfg = load_config()
            interval = max(30.0, float(cfg.get("interval_seconds", _DEFAULT_INTERVAL_SECONDS)))
            if cfg.get("enabled", True):
                try:
                    did, waiting = self.tick(cfg)
                    if did == 0 and waiting == 0 and not caught_up_logged:
                        _log.info("screens_agent: every station's screens are up to date")
                        caught_up_logged = True
                    elif did:
                        caught_up_logged = False
                except Exception as e:  # noqa: BLE001
                    _log.warning("screens_agent tick failed: %s", e)
            if self._stop.wait(interval):
                return

    def tick(self, cfg: dict, *, now: Optional[datetime.datetime] = None,
             busy=None, runner=None) -> Tuple[int, int]:
        """One pass. Returns (clips rendered, jobs still waiting)."""
        if (busy or _master_is_busy)():
            _log.debug("screens_agent: master busy — waiting")
            return 0, 1
        now = now or datetime.datetime.now()
        plan = plan_jobs(now=now, noted=self._noted)
        tidy_screens_dir(screens_dir(), plan)
        pending = [j for j in plan.jobs if not _current(j)]
        # Stand-by first (stills, instant), then each station's Goodnight
        # and Off-air by how soon it goes off the air, then Station IDs.
        # By kind first, a loop needed soon waited behind every other
        # station's Goodnight (release review 2026-12-04).
        pending.sort(key=lambda j: (j["kind"] != "standby", j["kind"] == "id",
                                    j.get("sort", 0), _ORDER[j["kind"]]))
        cap = max(1, int(cfg.get("per_tick_cap", _DEFAULT_PER_TICK_CAP)))
        clips = 0
        left = 0
        for job in pending:
            is_clip = job["kind"] != "standby"
            if self._stop.is_set() or (is_clip and clips >= cap):
                left += 1
                continue
            fkey = (job["out"], json.dumps(job.get("ctx"), sort_keys=True))
            failed_at = self._failed.get(fkey)
            if failed_at is not None and time.monotonic() - failed_at < _RETRY_FAILED_SECONDS:
                left += 1
                continue
            t0 = time.monotonic()
            ok = (runner or run_job)(job, quiet=failed_at is not None)
            if ok is None:          # drawn; waits for the old file to be free
                left += 1
                continue
            if not ok:
                self._failed[fkey] = time.monotonic()
                left += 1           # not "up to date" while one is failing
                continue
            self._failed.pop(fkey, None)
            if is_clip:
                clips += 1
            _log.info("screens: %s %s rendered in %.1fs%s", job["station"], job["kind"],
                      time.monotonic() - t0, _describe(job))
        return clips, left


def screens_dir() -> str:
    return os.path.join("runtime", S.SCREENS_DIRNAME)


def tidy_screens_dir(d: str, plan: "Plan") -> int:
    """Delete generated files nobody will ask for any more: stations that
    are gone, screens a station now names its own file for, a Station ID
    of a station that no longer has a schedule, and leftovers of an
    interrupted render. Goodnight / Off-air of a station with no off-air
    period coming stay (harmless; refreshed when one is scheduled). Only
    ever inside runtime/screens/ and only names this agent writes."""
    removed = 0
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    wanted = {(j["slug"], j["kind"]) for j in plan.jobs}
    for fn in names:
        fp = os.path.join(d, fn)
        if fn.startswith("."):
            if ".tmp." in fn:
                try:
                    if time.time() - os.path.getmtime(fp) > 3600:
                        os.remove(fp)
                except OSError:
                    pass
            elif fn.endswith(".key") and not os.path.exists(os.path.join(d, fn[1:-4])):
                try:
                    os.remove(fp)
                except OSError:
                    pass
            continue
        parsed = _parse_name(fn)
        if not parsed or (parsed in wanted):
            continue
        slug, kind = parsed
        keep = (slug in plan.present and parsed not in plan.custom
                and kind in ("goodnight", "offair"))
        if keep:
            continue
        for victim in (fp, os.path.join(d, f".{fn}.key")):
            try:
                os.remove(victim)
            except FileNotFoundError:
                pass
            except OSError as e:  # noqa: BLE001
                _log.debug("screens: could not remove %s: %s", victim, e)
        removed += 1
    if removed:
        _log.info("screens: removed %d screen file(s) no station uses any more", removed)
    return removed


def _parse_name(fn: str) -> Optional[Tuple[str, str]]:
    for kind in S.KINDS:
        suf = S.screen_filename("x", kind)[1:]
        if fn.endswith(suf) and len(fn) > len(suf):
            return fn[: -len(suf)], kind
    return None


def _current(job: dict) -> bool:
    from krevon import screens_render as R
    return R.is_current(job["kind"], _ctx(job), job["out"])


def _ctx(job: dict):
    from krevon.screens_render import ScreenContext
    return ScreenContext(**job["ctx"]) if job.get("ctx") else None


def _describe(job: dict) -> str:
    c = job.get("ctx") or {}
    if job["kind"] in ("goodnight", "offair"):
        back = c.get("back_time") or "time not known yet"
        if c.get("back_day"):
            back = f"{c['back_day']} {back}"
        first = f", first up {c['first_up']}" if c.get("first_up") else ""
        return f" (back {back}{first})"
    return ""


# Off the air starting in these hours: the Goodnight screen says "That's
# all for now" instead of "for tonight" (2026-12-02).
DAYTIME_FROM_HOUR = 5
DAYTIME_UNTIL_HOUR = 17


def plan_jobs(*, now: datetime.datetime, stations=None, liquid=None,
              noted: Optional[set] = None) -> Plan:
    """Every screen every station should have right now, with what it
    says. Reads the station list and the schedule; renders nothing."""
    noted = noted if noted is not None else set()
    if stations is None:
        from krevon.station_manager import StationManager
        stations = list(StationManager().stations)
    plan = Plan()
    seen: Dict[str, str] = {}
    for st in stations:
        name = (st.get("network_name") or "").strip()
        if not name or st.get("network_type") == "guide":
            continue
        slug = S.station_slug(name)
        if slug in seen and seen[slug] != name:
            if ("dup", name) not in noted:
                noted.add(("dup", name))
                _log.info("screens: %s and %s share the file name %s — only %s gets screens",
                          seen[slug], name, slug, seen[slug])
            continue
        seen[slug] = name
        plan.present.add(slug)
        logo = _logo_path(st)
        if not logo and ("nologo", name) not in noted:
            noted.add(("nologo", name))
            _log.info("screens: %s has no channel logo — its screens show the name only", name)
        base = {"channel_name": name, "channel_number": st.get("channel_number"),
                "logo_path": logo}

        def add(kind, ctx, sort=0.0):
            plan.jobs.append({"station": name, "slug": slug, "kind": kind, "ctx": ctx,
                              "out": S.screen_rel_path(name, kind), "sort": sort})

        custom = {k for k in ("standby", "goodnight", "offair") if S.has_custom_file(st, k)}
        plan.custom |= {(slug, k) for k in custom}
        if "standby" not in custom:
            add("standby", dict(base))
        if not st.get("_has_schedule"):
            continue
        add("id", dict(base))
        if {"goodnight", "offair"} <= custom:
            continue
        info = _off_air_info(name, now, liquid)
        if info is None:
            continue
        start, back_time, back_day, first = info
        ctx = dict(base, back_time=back_time, back_day=back_day, first_up=first)
        if DAYTIME_FROM_HOUR <= start.hour < DAYTIME_UNTIL_HOUR:
            ctx["daytime"] = True
        sort = (start - now).total_seconds()
        for k in ("goodnight", "offair"):
            if k not in custom:
                add(k, dict(ctx), sort)
    return plan


def _off_air_info(name: str, now: datetime.datetime, liquid=None):
    """(off_air_start, '6:00 AM', 'Saturday' or '', first show) for the
    off-air period on now or coming next; None when there is none."""
    try:
        if liquid is None:
            from krevon.liquid_manager import LiquidManager
            liquid = LiquidManager()
        blocks = liquid.get_schedule_by_name(name)
    except Exception as e:  # noqa: BLE001
        _log.debug("screens: schedule for %s not readable (%s)", name, e)
        return None
    found = S.next_return(blocks or [], now)
    if found is None:
        return None
    start, back = found
    if back is None:
        return start, "", "", ""
    back_time, back_day = S.return_text(back.start_time, start)
    return start, back_time, back_day, _show_title(liquid, name, back)


# " S01E03 - Pilot", " S01E01–07": what follows a show's name in a block
# title made from its episodes.
_EPISODE_TAIL = re.compile(r"\s+[-–:]?\s*S\d{1,3}\s*E\d{1,4}\b.*$", re.IGNORECASE)


def _show_title(liquid, name: str, block) -> str:
    """The show's name (not the episode's): the library's when it knows
    it, else the block's title without its episode numbers (2026-12-02:
    with no TMDB details the screen said "first up Manimal S01E01–07")."""
    title = (getattr(block, "title", "") or "").strip()
    title = _EPISODE_TAIL.sub("", title).strip() or title
    try:
        from krevon.server.api import now_showing as _ns
        rich = _ns._resolve_current_entry(
            liquid, name, block.start_time + datetime.timedelta(seconds=1))
        if rich and rich.get("show_title"):
            title = str(rich["show_title"]).strip()
    except Exception as e:  # noqa: BLE001
        _log.debug("screens: show title lookup failed for %s: %s", name, e)
    return title


def _logo_path(st: dict) -> Optional[str]:
    logo = (st.get("channel_logo") or "").strip()
    if not logo:
        return None
    p = logo if os.path.isabs(logo) else os.path.abspath(logo)
    return p if os.path.isfile(p) else None


def run_job(job: dict, quiet: bool = False) -> Optional[bool]:
    """Render one screen in its own low-priority process. A failure is
    a WARNING the first time and INFO when it repeats. None: drawn, but
    the old file is in use (Windows); it goes in at the next pass."""
    payload = json.dumps({"kind": job["kind"], "ctx": job.get("ctx"), "out": job["out"]})
    from krevon.low_priority import nice_prefix
    cmd = nice_prefix(15) + \
        [sys.executable, "-m", "krevon.screens_render", "--job", payload]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=_JOB_TIMEOUT[job["kind"]],
                           cwd=os.getcwd())
    except subprocess.TimeoutExpired:
        (_log.info if quiet else _log.warning)(
            "screens: %s %s took too long and was stopped; trying again later",
            job["station"], job["kind"])
        return False
    from krevon.screens_render import EXIT_IN_USE
    if r.returncode == EXIT_IN_USE:
        _log.info("screens: %s %s is drawn; it replaces the old one once that "
                  "is no longer in use", job["station"], job["kind"])
        return None
    if r.returncode != 0:
        tail = (r.stderr or b"")[-400:].decode("utf-8", "replace").strip()
        (_log.info if quiet else _log.warning)(
            "screens: %s %s failed (trying again later): %s", job["station"], job["kind"], tail)
        return False
    return True


def _master_is_busy() -> bool:
    try:
        from krevon.tmdb_refresh import _master_is_busy as busy
        return busy()
    except Exception:  # noqa: BLE001
        return False


def _is_master() -> bool:
    try:
        from krevon.station_manager import StationManager
        return (StationManager().server_conf or {}).get("role") in ("master", "standalone")
    except Exception:  # noqa: BLE001
        return False


def load_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = mc.get("screens") if isinstance(mc, dict) else None
        return block if isinstance(block, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def start_singleton() -> ScreensAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = ScreensAgent()
        _Singleton.instance.start()
        return _Singleton.instance
