"""Background agent that materializes "Coming Up Next" bumper MP4s.

The scheduler reserves a bumper slot at each program→program boundary
(a block's end_bump, media-relative path keyed by the block start —
see coming_up_bumper.bumper_rel_path). Rendering can't happen inline
during regen (thousands of blocks, and the *next* block often isn't
built yet), so this agent renders the actual files out-of-band: it
sweeps the upcoming schedule window for enabled stations, resolves
now/next/later at each boundary, and renders the MP4 to the reserved
path — staying ahead of air and of the broadcaster's ~30-min peek.

Mirrors the D.1/D.2 agents: singleton daemon thread, config-driven,
paced, idempotent (skips files that already exist). No state file —
the work set is "upcoming boundaries whose file is missing", directly
derivable from the live schedule each tick.

Gating:
  * GLOBAL: main_config.json `coming_up_bumper` block
      {"enabled": true, "interval_seconds": 120, "window_hours": 12,
       "per_tick_cap": 24, "startup_delay_seconds": 30}
  * PER-STATION: the station config's truthy `coming_up_bumper` field
    (default off — we enable one channel first).
  * Requires server_conf.library_roots["Coming_Up"] (or the legacy
    "Bumpers" key) to be set — the writable dir the media/Coming_Up/...
    paths map to. Idle if absent.

2026-05-30, "Coming Up Next" bumper.
"""
from __future__ import annotations

import datetime
import logging
from krevon.agent_supervisor import supervised
import os
import threading
from typing import List, Optional, Tuple

_log = logging.getLogger("Krevon.coming_up_bumper_agent")

_DEFAULT_INTERVAL_SECONDS = 120
_DEFAULT_WINDOW_HOURS = 12
# Conservative batch — each render is a niced, thread-capped ffmpeg
# encode, but rendering a big backlog in one tick can still spike the
# NAS. 6/tick × 120s comfortably keeps a 12h window warm without ever
# hogging the box. Tunable via main_config.coming_up_bumper.per_tick_cap.
_DEFAULT_PER_TICK_CAP = 6
_DEFAULT_STARTUP_DELAY_SECONDS = 30
# Bumper files are named by the START of the block they close (the
# bumper airs at that block's END). Each tick reaps any bumper (+ its .key
# sidecar) whose block ended more than this grace ago, which bounds the
# Coming_Up dir to roughly the active window. Grace keeps a just-aired
# bumper around briefly.
_DEFAULT_REAP_GRACE_HOURS = 2.0


class _Singleton:
    instance: Optional["ComingUpBumperAgent"] = None
    lock = threading.Lock()


class ComingUpBumperAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "coming_up_bumper_agent", self), name="coming-up-bumper-agent", daemon=True,
        )

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ----- main loop -----

    def _run(self) -> None:
        cfg = _load_config()
        if not cfg.get("enabled", True):
            _log.info("coming_up_bumper_agent: disabled via config")
            return
        delay = float(cfg.get("startup_delay_seconds",
                              _DEFAULT_STARTUP_DELAY_SECONDS))
        if delay > 0 and self._stop.wait(delay):
            return
        _log.info("coming_up_bumper_agent: started")
        idle_logged = False
        while not self._stop.is_set():
            cfg = _load_config()
            if not cfg.get("enabled", True):
                if self._stop.wait(60):
                    return
                continue
            interval = max(30.0, float(cfg.get("interval_seconds",
                                               _DEFAULT_INTERVAL_SECONDS)))
            try:
                did = self._tick(cfg)
                if did == 0 and not idle_logged:
                    _log.info("coming_up_bumper_agent: caught up")
                    idle_logged = True
                elif did > 0:
                    idle_logged = False
            except Exception as e:  # noqa: BLE001
                _log.warning("coming_up_bumper_agent tick failed: %s", e)
            if self._stop.wait(interval):
                return
        _log.info("coming_up_bumper_agent: stopped")

    def _tick(self, cfg: dict) -> int:
        """Render up to per_tick_cap missing bumpers across all enabled
        stations for the upcoming window. Returns count rendered."""
        bumpers_root = _bumpers_root()
        if not bumpers_root:
            # Said once, not every tick (2026-12-02).
            if not getattr(self, "_told_no_root", False):
                _log.info("coming_up_bumper_agent: no Coming Up folder (not a master) — idle")
                self._told_no_root = True
            return 0
        self._told_no_root = False

        # Reap stale/orphaned bumpers first (cheap; bounds disk growth).
        try:
            self._reap_stale(bumpers_root, cfg)
        except Exception as e:  # noqa: BLE001
            _log.warning("coming_up_bumper_agent: reap failed: %s", e)

        from krevon import coming_up_bumper as cub
        from krevon.liquid_manager import LiquidManager
        from krevon.station_manager import StationManager

        window_hours = float(cfg.get("window_hours", _DEFAULT_WINDOW_HOURS))
        cap = max(1, int(cfg.get("per_tick_cap", _DEFAULT_PER_TICK_CAP)))
        now = datetime.datetime.now()
        horizon = now + datetime.timedelta(hours=window_hours)

        try:
            stations = StationManager().stations
        except Exception as e:  # noqa: BLE001
            _log.warning("coming_up_bumper_agent: station list failed: %s", e)
            return 0

        liquid = LiquidManager()
        rendered = 0
        for station in stations:
            if self._stop.is_set() or rendered >= cap:
                break
            # Commercial-free stations end every block with the card
            # (LiquidBlock.make_plan, 2026-12-07), so the agent renders
            # for them too.
            if not (station.get("coming_up_bumper")
                    or station.get("commercial_free")):
                continue
            name = station.get("network_name")
            if not name:
                continue
            for key_time, boundary in self._boundaries(
                    liquid, name, now, horizon):
                if self._stop.is_set() or rendered >= cap:
                    break
                rel = cub.bumper_rel_path(name, key_time)
                # Resolve rel→disk via the shared resolver so the media/ prefix
                # (now Coming_Up, legacy Bumpers) is handled in ONE place.
                abs_path = cub._abs_for_rel(rel)
                if not abs_path:
                    continue
                if os.path.isfile(abs_path):
                    continue
                try:
                    out = cub.render_for_boundary(
                        name, boundary, abs_path, liquid=liquid)
                    if out:
                        rendered += 1
                        _log.info("coming_up_bumper: %s @ %s → %s",
                                  name, boundary.strftime("%m/%d %H:%M"),
                                  os.path.basename(out))
                except Exception as e:  # noqa: BLE001
                    _log.warning("coming_up_bumper render failed (%s @ %s): %s",
                                 name, key_time, e)
        return rendered

    def _boundaries(self, liquid, station_name: str,
                    now: datetime.datetime, horizon: datetime.datetime
                    ) -> List[Tuple[datetime.datetime, datetime.datetime]]:
        """Yield (key_time, boundary_time) for each program→program
        transition in [now, horizon]. key_time = the ending block's
        start (stable path key); boundary_time = that block's end (=
        next block start), where now/next/later is resolved."""
        try:
            blocks = liquid.get_schedule_by_name(station_name)
        except Exception:
            blocks = None
        if not blocks:
            return []
        ordered = sorted(blocks, key=lambda b: b.start_time)
        out = []
        for i, blk in enumerate(ordered[:-1]):
            nxt = ordered[i + 1]
            if blk.end_time < now or blk.end_time > horizon:
                continue
            if not _is_program_block(blk) or not _is_program_block(nxt):
                continue
            out.append((blk.start_time, blk.end_time))
        return out

    def _reap_stale(self, bumpers_root: str, cfg: dict) -> int:
        """Delete bumper MP4s (+ their .key sidecars) whose block ended
        longer ago than the reap grace, plus orphaned .key files and
        failed-render .tmp.mp4 leftovers. Filenames are the START of the
        block the bumper closes (<YYYYMMDDTHHMMSS>.mp4); a file whose
        start is past the grace is checked against the schedule, and kept
        while its block has not ended (a film longer than the grace: its
        bumper was deleted and rendered again every tick until the film
        ended). A start no block has any more (a regen moved it) is
        reaped by the start as before. Unparseable names are left
        untouched. Returns the number of MP4s removed."""
        grace_h = float(cfg.get("reap_grace_hours", _DEFAULT_REAP_GRACE_HOURS))
        cutoff = datetime.datetime.now() - datetime.timedelta(
            hours=max(0.0, grace_h))
        cutoff_ts = cutoff.timestamp()
        reaped = 0
        freed = 0
        try:
            stations = os.listdir(bumpers_root)
        except OSError:
            return 0
        live = _station_folders()
        for st in stations:
            if self._stop.is_set():
                break
            d = os.path.join(bumpers_root, st)
            if not os.path.isdir(d):
                continue
            if live is not None and st not in live:
                # A station that no longer exists (deleted): its cards
                # and then its folder go now, not as they age out.
                reaped += _clear_gone_station(d)
                continue
            station_name = None     # looked up once a file needs it
            try:
                entries = os.listdir(d)
            except OSError:
                continue
            for fn in entries:
                fp = os.path.join(d, fn)
                # Failed-render leftover — remove if old enough.
                if fn.endswith(".tmp.mp4"):
                    try:
                        if os.path.getmtime(fp) < cutoff_ts:
                            os.remove(fp)
                    except OSError:
                        pass
                    continue
                # Orphaned key (its .mp4 already gone) — remove.
                if fn.endswith(".key"):
                    if not os.path.isfile(fp[:-len(".key")]):
                        try:
                            os.remove(fp)
                        except OSError:
                            pass
                    continue
                if not fn.endswith(".mp4"):
                    continue
                try:
                    bt = datetime.datetime.strptime(
                        fn[:-len(".mp4")], "%Y%m%dT%H%M%S")
                except ValueError:
                    continue  # not a boundary-keyed bumper → leave it
                if bt >= cutoff:
                    continue
                if station_name is None:
                    from krevon.coming_up_bumper import station_for_token
                    station_name = station_for_token(st)
                block_end = _block_end_for(station_name, bt)
                if block_end is not None and block_end >= cutoff:
                    continue        # its block is still on (or just ended)
                try:
                    freed += os.path.getsize(fp)
                except OSError:
                    pass
                for victim in (fp, fp + ".key"):
                    try:
                        os.remove(victim)
                    except FileNotFoundError:
                        pass
                    except OSError as e:  # noqa: BLE001
                        _log.debug("reap: could not remove %s: %s", victim, e)
                reaped += 1
        if reaped:
            _log.info(
                "coming_up_bumper_agent: reaped %d stale bumper(s), "
                "freed %.1f MB", reaped, freed / 1e6)
        return reaped


def _station_folders() -> Optional[set]:
    """The Coming Up folder names of the stations there are, or None when
    the list can't be read (then no folder counts as a removed station's)."""
    try:
        from krevon.coming_up_bumper import _safe_token
        from krevon.station_manager import StationManager
        names = [s.get("network_name") for s in StationManager().stations
                 if isinstance(s, dict) and s.get("network_name")]
    except (Exception, SystemExit):  # noqa: BLE001 — no settings to read
        return None
    if not names:
        return None
    return {_safe_token(n) for n in names} | set(names)


def _clear_gone_station(d: str) -> int:
    """Remove a removed station's cards (boundary-keyed .mp4, their .key,
    failed .tmp.mp4) and then its folder when nothing else is in it.
    Anything else in the folder is left alone. Returns MP4s removed."""
    n = 0
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    for fn in names:
        fp = os.path.join(d, fn)
        card = False
        if fn.endswith(".tmp.mp4") or fn.endswith(".mp4.key"):
            card = True
        elif fn.endswith(".mp4"):
            try:
                datetime.datetime.strptime(fn[:-len(".mp4")], "%Y%m%dT%H%M%S")
                card = True
            except ValueError:
                card = False
        if not card or not os.path.isfile(fp):
            continue
        try:
            os.remove(fp)
            if fn.endswith(".mp4") and not fn.endswith(".tmp.mp4"):
                n += 1
        except OSError as e:  # noqa: BLE001
            _log.debug("reap: could not remove %s: %s", fp, e)
    try:
        os.rmdir(d)
        _log.info("coming_up_bumper_agent: removed the Coming Up folder of "
                  "a station that no longer exists (%s)", os.path.basename(d))
    except OSError:
        pass
    return n


def _block_end_for(station_name: str, start: datetime.datetime
                   ) -> Optional[datetime.datetime]:
    """The end of the station's block that starts at `start`, or None
    (no such block, no database, any error)."""
    try:
        from krevon.db_util import connect_db
        from krevon.station_manager import StationManager
        db_path = (StationManager().server_conf or {}).get("db_path")
        if not db_path or not os.path.isfile(db_path):
            return None
        lo = start.replace(microsecond=0)
        hi = lo + datetime.timedelta(seconds=1)
        with connect_db(db_path) as conn:
            row = conn.execute(
                "SELECT MAX(end_time) FROM liquid_blocks WHERE station = ? "
                "AND start_time >= ? AND start_time < ?",
                (station_name, lo.strftime("%Y-%m-%d %H:%M:%S"),
                 hi.strftime("%Y-%m-%d %H:%M:%S"))).fetchone()
        if not row or not row[0]:
            return None
        end = row[0]
        return (datetime.datetime.fromisoformat(end)
                if isinstance(end, str) else end)
    except (Exception, SystemExit):  # noqa: BLE001 — no settings to read
        return None


def _is_program_block(blk) -> bool:
    """Real program block (not off-air / sign-off)."""
    lt = getattr(blk, "liquid_type", None)
    if lt and lt != "LiquidBlock":
        return False
    title = (getattr(blk, "title", "") or "").strip().lower()
    return title not in ("offair", "off air", "off-air", "sign off", "signoff")


def _bumpers_root() -> Optional[str]:
    """The writable dir that media/Coming_Up/... maps to (master only)."""
    try:
        from krevon.coming_up_bumper import bumpers_root_dir
        return bumpers_root_dir()
    except Exception:
        return None


def _load_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = (mc.get("coming_up_bumper") or {}) if isinstance(mc, dict) else {}
        return block if isinstance(block, dict) else {}
    except Exception:
        return {}


def start_singleton() -> ComingUpBumperAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = ComingUpBumperAgent()
        _Singleton.instance.start()
        return _Singleton.instance
