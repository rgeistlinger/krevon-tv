"""System Health endpoint.

Serves a single aggregated snapshot of the things a human wants to
glance at when they load the Krevon home page to know the appliance
is in good shape:

    - Disk free / used / total on the partition holding runtime/
    - Database size (krevon_fluid.db + WAL sidecar files)
    - Log file count and total size (all krevon.log* files)
    - Backup count, total size, pinned count, and retention quota
    - API server / player uptime
    - Total catalog entry count across all stations

All values are cheap to compute (stat() + one SELECT COUNT) so the
endpoint is safe to poll every 30 seconds from the Home page. The
endpoint is read-only and does not require authentication beyond
the existing LAN trust model every other endpoint uses.

Uptime note
-----------
This file records a module-level timestamp at import time. The API
server process imports this module at startup, so that timestamp
becomes "API server started at". In the normal Krevon launch path
the API server is a child process of krevon_player.py spawned at
the same moment the player's main loop begins, so in practice
server uptime == player uptime to within a second or two. If a
user runs the player standalone (with --no_server) or the API is
restarted independently, the value reported here is the API
process's own uptime and not the player's - this is clearly
labelled in the response.
"""

from __future__ import annotations

import datetime as _dt
import glob
import logging
import os
import shutil
import subprocess
import time
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from krevon.auth import require_admin, require_player_or_admin

from krevon import backup_manager
from krevon import screens as _screens_mod
from krevon.db_util import connect_db
from krevon.station_manager import StationManager

router = APIRouter(prefix="/system", tags=["system"])

_log = logging.getLogger("Krevon.system_health_api")


# Recorded once at import time. Wall-clock is used for the display
# timestamp; monotonic is used for the duration delta so it is
# unaffected by clock changes (NTP sync, daylight savings).
_SERVER_WALL_START = _dt.datetime.now().isoformat(timespec="seconds")
_SERVER_MONOTONIC_START = time.monotonic()


# -----------------------------------------------------------------------
# Individual collectors. Each one returns a plain dict and never raises -
# if anything goes wrong we surface an "error" string in the returned
# dict so the UI can show "unavailable" without the whole panel breaking.
# -----------------------------------------------------------------------


def _disk_info(path: str = "runtime") -> dict:
    # shutil.disk_usage resolves the parent filesystem of whatever
    # path we hand it, so a missing runtime/ just means we fall back
    # to the current working directory. Both cases land on the same
    # physical partition for a normal Krevon install.
    try:
        target = path if os.path.isdir(path) else "."
        usage = shutil.disk_usage(target)
        percent_used = (usage.used / usage.total * 100.0) if usage.total else 0.0
        return {
            "path": os.path.abspath(target),
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "percent_used": round(percent_used, 1),
        }
    except OSError as e:
        _log.warning("disk_usage failed for %r: %s", path, e)
        return {"error": str(e)}


def _configured_db_path() -> str:
    """Return the active DB path: prefer main_config.json's `db_path`,
    fall back to backup_manager.DEFAULT_DB_PATH if config can't be
    read or the field is unset.

    Centralizes the db-path lookup so checkpoint / dump / catalog
    info all see the same file. Without this, an install with a
    custom db_path in main_config would have its sync work correctly
    (sync uses the configured path) but checkpoint / dump still
    operate on the default path — sync downloads stale never-checkpointed
    data because the checkpoint endpoint flushed the wrong file.
    """
    try:
        return StationManager().server_conf.get("db_path") or backup_manager.DEFAULT_DB_PATH
    except Exception:
        return backup_manager.DEFAULT_DB_PATH


def _database_info(db_path: str = backup_manager.DEFAULT_DB_PATH) -> dict:
    # Report the main file plus its -wal and -shm sidecars separately
    # so the user can see how much of the total is the in-memory
    # journal after a large write burst. WAL size fluctuates but
    # should normally stay under a few MB during steady state.
    main = {"path": db_path, "size_bytes": None, "wal_bytes": None, "shm_bytes": None}

    def size(path):
        # SQLite removes its -wal and -shm files when the last
        # connection closes: one can go between a look and a measure
        # (2026-12-01, the Windows server). Gone counts as 0.
        try:
            return os.path.getsize(path)
        except FileNotFoundError:
            return None

    try:
        main["size_bytes"] = size(db_path)
        if main["size_bytes"] is None:
            main["size_bytes"] = 0
            main["missing"] = True
        main["wal_bytes"] = size(db_path + "-wal") or 0
        main["shm_bytes"] = size(db_path + "-shm") or 0
        total = (main["size_bytes"] or 0) + main["wal_bytes"] + main["shm_bytes"]
        main["total_bytes"] = total
    except OSError as e:
        _log.warning("database size lookup failed: %s", e)
        main["error"] = str(e)
    return main


def _log_info(log_dir: str = "runtime") -> dict:
    # Matches anything the RotatingFileHandler would produce:
    # krevon.log (live) plus krevon.log.1, krevon.log.2, ... backups.
    import re
    pattern = re.compile(r"^krevon\.log(\.\d+)?$")
    files = []
    total = 0
    try:
        if os.path.isdir(log_dir):
            for name in sorted(os.listdir(log_dir)):
                if not pattern.match(name):
                    continue
                full = os.path.join(log_dir, name)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                files.append({"name": name, "size_bytes": size})
                total += size
    except OSError as e:
        return {"error": str(e), "files": [], "total_bytes": 0, "file_count": 0}
    return {
        "file_count": len(files),
        "total_bytes": total,
        "files": files,
    }


def _backup_info() -> dict:
    try:
        entries = backup_manager.list_backups()
    except Exception as e:
        _log.warning("backup listing failed: %s", e)
        return {"error": str(e)}

    pinned = sum(1 for e in entries if e.pinned)
    total = sum(e.size_bytes for e in entries)

    # Try to read the configured retention from main_config, falling
    # back to the default if anything goes wrong. Matches the logic
    # used by the /system/backups router.
    retention = backup_manager.DEFAULT_RETENTION_COUNT
    try:
        sm_conf = StationManager().server_conf
        raw = sm_conf.get("backup_retention_count")
        if raw is not None:
            retention = max(0, int(raw))
    except Exception:
        pass

    return {
        "count": len(entries),
        "pinned_count": pinned,
        "total_bytes": total,
        "retention_count": retention,
        "backup_dir": backup_manager.DEFAULT_BACKUP_DIR,
    }


def _uptime_info() -> dict:
    elapsed = time.monotonic() - _SERVER_MONOTONIC_START
    return {
        "api_server_started_at": _SERVER_WALL_START,
        "seconds": round(elapsed, 1),
        "note": (
            "API server uptime. On a normal launch this equals the "
            "player process uptime; if the player is running standalone "
            "or was restarted without the API server this is only the "
            "API server's own uptime."
        ),
    }


def _catalog_info(db_path: str = backup_manager.DEFAULT_DB_PATH) -> dict:
    """Return an entry-count summary for /system/health.

    Universal-library installs (every fresh setup since the v1.5
    cutover) don't create the legacy `catalog_entries` table — the
    canonical source is `library_entries`. Pre-v1.5 installs still
    have catalog_entries; we honor it for back-compat.

    Strategy: introspect first via sqlite_master, count whichever
    table exists, prefer library_entries when both are present
    (modern truth wins). Silent on missing tables — used to log a
    WARN every healthcheck tick (~30s), which spammed the log on
    every fresh install.
    """
    if not os.path.exists(db_path):
        return {"total_entries": 0, "missing": True}
    try:
        conn = connect_db(db_path)
        try:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            # Prefer the modern table when present.
            if "library_entries" in tables:
                row = conn.execute(
                    "SELECT COUNT(*) FROM library_entries"
                ).fetchone()
                total = int(row[0]) if row else 0
                return {"total_entries": total, "source": "library_entries"}
            if "catalog_entries" in tables:
                row = conn.execute(
                    "SELECT COUNT(*) FROM catalog_entries"
                ).fetchone()
                total = int(row[0]) if row else 0
                return {"total_entries": total, "source": "catalog_entries"}
            # Neither table — fresh DB, scan hasn't run yet.
            return {"total_entries": 0, "source": "none"}
        finally:
            conn.close()
    except Exception as e:
        _log.warning("catalog count failed: %s", e)
        return {"error": str(e)}


# -----------------------------------------------------------------------
# Endpoint
# -----------------------------------------------------------------------


# -----------------------------------------------------------------------
# PPV channel discovery
#
# Players need to know which channel(s) carry the PPV browse so the
# remote's PPV-back button (and the wizard) can target it. Historically
# the player.py module hardcoded `PPV_BACK_CHANNEL = 299`, which only
# worked because the first two Linux players both happened to
# use 299. Cross-fleet correctness requires the master to advertise
# whichever channel is actually configured.
#
# Convention: PPV browse channels are `network_type: "web"` with a
# `web_url` that points at the bundled `/static/ppv/ppv.html` template.
# We match on path substring so any host/port works (master URL,
# localhost dev URL, etc).
# -----------------------------------------------------------------------


def _discover_ppv_channels() -> list[int]:
    """Return the hardwired PPV browse channel.

    Historically scanned loaded station configs because PPV was
    user-creatable on any channel. As of 2026-05-01 PPV is hardwired
    at ch 3 by ppv_bootstrap (mirrors Guide @ ch 1, Games @ ch 4),
    so this just returns [PPV_CHANNEL]. Kept as a function (vs. an
    inline constant) so /system/server-info clients don't need to
    change shape.
    """
    try:
        from krevon import ppv_bootstrap
        return [ppv_bootstrap.PPV_CHANNEL]
    except Exception as e:
        _log.warning("ppv channel resolution failed: %s", e)
        return []


@router.post("/schedule-integrity-check", dependencies=[Depends(require_admin)])
def schedule_integrity_check(station: str = None):
    """Run the schedule integrity audit and return the report.

    Optional ``?station=<name>`` scopes to a single station. Default:
    every standard/loop station with a schedule.

    Returns the same shape `audit_schedule_integrity()` returns:
    `{stations: [...], ok: bool, checked_at: iso}`. Each per-station
    entry has `ok`, `block_count`, and a list of `issues` describing
    any drift from the schedule contract (off-grid, gap, overlap,
    plan-duration mismatch, cross-show sequence content).

    Master-only — players don't author schedules.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    from krevon.schedule_integrity import audit_schedule_integrity
    return audit_schedule_integrity(station_name=station)


@router.get("/reserved-channels")
def get_reserved_channels():
    """Return the system-reserved channel registry.

    Frontend (station_form.js, stations.html) calls this to:
      - disable the channel_number input when editing a station
        whose current channel is reserved
      - flag invalid channel choices when creating a new station
        (so the user gets feedback before hitting save and bouncing
        off a 400 from POST /stations)

    Shape: ``{"reserved": {"1": "Guide", "3": "PPV", ...},
              "channels": [1, 3, 4, 401, 402, ...]}``
    Channel keys are strings in ``reserved`` (JSON quirk); the
    flat ``channels`` list is integers and keeps frontends from
    needing to int-coerce.
    """
    from krevon import system_reserved_channels
    snap = system_reserved_channels.reserved_channels()
    return {
        "reserved": {str(k): v for k, v in sorted(snap.items())},
        "channels": sorted(snap.keys()),
    }


@router.get("/server-info")
def get_server_info():
    """Player-discovery snapshot.

    Cheap, unauthenticated, safe to poll. Players call this on startup
    and after each sync-from-master to learn:
      - Which channel(s) carry the PPV browse (so the remote's PPV
        back button can target the right channel).
      - The master's hostname (for display in player UI).
      - Server time (for cross-box clock-skew diagnostics).

    Forward-compatible: clients should use .get() with sensible
    defaults — fields may be added in future versions.
    """
    import socket
    return {
        "ppv_channels": _discover_ppv_channels(),
        "hostname": socket.gethostname(),
        "timestamp": _dt.datetime.now().isoformat(timespec="seconds"),
    }


@router.get("/ping")
async def ping():
    """Is this server there? What a TV asks every few seconds (2026-12-05).

    It used to ask /system/health, which also measures the disk, logs,
    backups and the library on a worker thread; while Incoming filed a new
    show, TVs went seconds without an answer and showed "lost connection"
    for a moment. This answers from the event loop itself, touching
    nothing: if it is slow, the server really is stuck."""
    return {"ok": True}


@router.get("/health")
def get_system_health():
    """Aggregated health snapshot for the Home page.

    All sub-collectors are independent and swallow their own errors
    so a single failing metric never blanks out the whole panel.
    """
    return {
        "disk": _disk_info(),
        "database": _database_info(),
        "logs": _log_info(),
        "backups": _backup_info(),
        "uptime": _uptime_info(),
        "catalog": _catalog_info(),
        "timestamp": _dt.datetime.now().isoformat(timespec="seconds"),
    }


# -----------------------------------------------------------------------
# Live server resources (CPU / RAM / load) for the health-screen widget.
# Reads /proc directly — no psutil dependency. Inside the container these
# reflect the HOST (Docker does not namespace /proc/stat or /proc/meminfo),
# which is exactly what we want: the server's overall CPU + RAM, not the
# container cgroup.
# -----------------------------------------------------------------------

_prev_cpu_sample: Optional[tuple] = None  # (total_jiffies, idle_jiffies)


def _psutil_call(name: str, *args, **kwargs):
    """psutil.<name>(...) where psutil is installed (the Mac and Windows
    server apps), else None. The Docker image reads /proc instead."""
    try:
        import psutil
        return getattr(psutil, name)(*args, **kwargs)
    except Exception:  # noqa: BLE001 — not installed, or no answer
        return None


def _read_cpu_totals() -> Optional[tuple]:
    """(total, idle) jiffies from the aggregate 'cpu ' line of /proc/stat."""
    try:
        with open("/proc/stat", "r") as f:
            for line in f:
                if line.startswith("cpu "):
                    parts = [int(x) for x in line.split()[1:]]
                    # idle + iowait count as not-busy
                    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
                    return sum(parts), idle
    except Exception:  # noqa: BLE001
        pass
    return None


def _gpu_info() -> Optional[dict]:
    """NVIDIA GPU stats via nvidia-smi (utilization, encoder load, VRAM, temp).

    Returns None when there's no GPU / nvidia-smi isn't present — so this is
    safe + inert on the NAS and player boxes. Requires the container to expose
    nvidia-smi (NVIDIA_DRIVER_CAPABILITIES including 'utility'); on the GPU
    server that's set in docker-compose.override.yml. First GPU only."""
    smi = shutil.which("nvidia-smi")
    if not smi:
        return None
    try:
        r = subprocess.run(
            [smi, "--query-gpu=name,utilization.gpu,utilization.encoder,"
                  "memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        f = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]

        def _num(x):
            try:
                return float(x)
            except Exception:  # noqa: BLE001
                return None

        return {
            "name": f[0] if f else None,
            "gpu_util": _num(f[1]) if len(f) > 1 else None,
            "enc_util": _num(f[2]) if len(f) > 2 else None,
            "mem_used_mb": _num(f[3]) if len(f) > 3 else None,
            "mem_total_mb": _num(f[4]) if len(f) > 4 else None,
            "temp_c": _num(f[5]) if len(f) > 5 else None,
        }
    except Exception:  # noqa: BLE001
        return None


def _cpu_temp_c() -> Optional[float]:
    """CPU package temp (°C) from /sys/class/hwmon — AMD k10temp 'Tctl'/'Tdie'
    or Intel coretemp 'Package id 0'. /sys is host-visible inside the container.
    Returns None where unavailable (e.g. the Synology NAS)."""
    def _input_for(hwdir: str, want_labels: set) -> Optional[float]:
        for tin in sorted(glob.glob(os.path.join(hwdir, "temp*_input"))):
            try:
                lbl = open(tin[:-len("_input")] + "_label").read().strip()
            except Exception:  # noqa: BLE001
                lbl = ""
            if lbl in want_labels:
                try:
                    return int(open(tin).read().strip()) / 1000.0
                except Exception:  # noqa: BLE001
                    return None
        return None

    try:
        sensors = []
        for d in glob.glob("/sys/class/hwmon/hwmon*"):
            try:
                sensors.append((open(os.path.join(d, "name")).read().strip(), d))
            except Exception:  # noqa: BLE001
                continue
        for name, d in sensors:                       # preferred chips first
            if name in ("k10temp", "zenpower"):
                v = _input_for(d, {"Tctl", "Tdie"})
                if v is not None:
                    return round(v, 1)
            if name == "coretemp":
                v = _input_for(d, {"Package id 0"})
                if v is not None:
                    return round(v, 1)
        for name, d in sensors:                       # last resort
            if name == "acpitz" and os.path.exists(os.path.join(d, "temp1_input")):
                try:
                    return round(int(open(os.path.join(d, "temp1_input")).read().strip()) / 1000.0, 1)
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass
    return None


def _resources_info() -> dict:
    """Live CPU% (delta since the previous call), RAM, and load average.

    CPU% is the busy fraction over the interval between successive calls —
    the health widget polls every few seconds, so the delta covers that
    window without a blocking sleep. The first call after process start has
    no prior sample and returns ``cpu_percent=None`` (the widget shows '—').
    """
    global _prev_cpu_sample
    out: dict = {}

    cur = _read_cpu_totals()
    cpu_percent: Optional[float] = None
    if cur is not None:
        if _prev_cpu_sample is not None:
            d_total = cur[0] - _prev_cpu_sample[0]
            d_idle = cur[1] - _prev_cpu_sample[1]
            if d_total > 0:
                cpu_percent = round(max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100)), 1)
        _prev_cpu_sample = cur
    if cur is None:
        # No /proc on the Mac and Windows servers: psutil, which their
        # apps bring (install/requirements-native.txt), where it's there.
        cpu_percent = _psutil_call("cpu_percent", interval=None)
    out["cpu_percent"] = cpu_percent
    out["cpu_count"] = os.cpu_count() or 0
    out["cpu_temp_c"] = _cpu_temp_c()

    try:
        total = avail = free = 0
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    total = int(line.split()[1]) * 1024
                elif line.startswith("MemAvailable:"):
                    avail = int(line.split()[1]) * 1024
                elif line.startswith("MemFree:"):
                    free = int(line.split()[1]) * 1024
        available = avail if avail > 0 else free
        used = total - available
        out["mem"] = {
            "total_gb": round(total / (1024 ** 3), 1),
            "used_gb": round(used / (1024 ** 3), 1),
            "used_percent": round(used / total * 100, 1) if total else None,
        }
    except Exception:  # noqa: BLE001
        vm = _psutil_call("virtual_memory")
        if vm is not None and vm.total:
            used = vm.total - vm.available
            out["mem"] = {
                "total_gb": round(vm.total / (1024 ** 3), 1),
                "used_gb": round(used / (1024 ** 3), 1),
                "used_percent": round(used / vm.total * 100, 1),
            }
        else:
            out["mem"] = {"error": "unavailable"}

    try:
        with open("/proc/loadavg", "r") as f:
            la = f.read().split()
        out["load"] = {"1m": float(la[0]), "5m": float(la[1]), "15m": float(la[2])}
    except Exception:  # noqa: BLE001
        try:
            # The Mac has getloadavg; psutil works one out on Windows.
            la = os.getloadavg() if hasattr(os, "getloadavg") \
                else _psutil_call("getloadavg")
            out["load"] = {"1m": round(la[0], 2), "5m": round(la[1], 2),
                           "15m": round(la[2], 2)}
        except Exception:  # noqa: BLE001
            out["load"] = {"error": "unavailable"}

    out["gpu"] = _gpu_info()  # None on non-GPU hosts (NAS/players)

    return out


@router.get("/resources")
def get_system_resources():
    """Live host CPU / RAM / load for the health-screen resources widget
    (rendered in clients.html). Lightweight + safe to poll every few
    seconds; CPU% is computed from the delta between calls, no sleep."""
    return _resources_info()


# -----------------------------------------------------------------------
# WAL checkpoint
#
# In WAL journal mode (the default for Krevon since krevon/db_util.py
# always issues PRAGMA journal_mode=WAL), every committed write lands
# in the sidecar krevon_fluid.db-wal file first. SQLite only folds those
# pages into the main krevon_fluid.db file at "checkpoint" boundaries:
# automatically every ~1000 pages (~4 MB), or on the last connection
# closing the database. Between checkpoints, the main .db file is a
# stale snapshot from the previous checkpoint - the *current* database
# state requires reading both .db AND .db-wal together.
#
# This is fine inside one process (SQLite handles it transparently)
# but breaks any external sync that copies just the .db file. Player
# boxes do exactly that: they `cp` the master's .db to a local copy
# so the player can read it without going over NFS for every query.
# Without a checkpoint first, the player gets whatever was the world
# at the last automatic checkpoint, which can be hours stale.
#
# This endpoint runs `PRAGMA wal_checkpoint(TRUNCATE)`, which:
#   1. Forces all pending WAL pages into the main .db file
#   2. Truncates the WAL file back to zero bytes
# After it returns successfully, the main .db file alone contains
# the complete current state and is safe for any external tool to
# copy. Player sync scripts call this before their `cp`.
#
# This endpoint is intentionally NOT role-gated. The whole point is
# that players (which can't do their own checkpoint - the master is
# the one writing) hit it on the master before pulling.
# -----------------------------------------------------------------------


# Checkpoint rate-limit via the shared CooldownLimiter primitive
# (krevon/server/api/_rate_limit.py). At most one checkpoint per
# second per IP — wal_checkpoint(TRUNCATE) opens a new connection
# and forces a synchronous fsync, so an unprotected endpoint could
# be DoS'd by a tight LAN-side loop. One per second per client is
# far more than any legitimate sync script needs (cron pulls hourly).
import threading as _threading
from krevon.server.api._rate_limit import CooldownLimiter as _CooldownLimiter

_CHECKPOINT_LIMIT = _CooldownLimiter(1.0, name="checkpoint")


@router.post("/db/checkpoint", dependencies=[Depends(require_admin)])
def checkpoint_database(request: Request):
    """Force a SQLite WAL checkpoint so external syncs see a complete
    snapshot in the main .db file.

    Includes a write-quiesce loop: after the initial checkpoint we
    sleep briefly and checkpoint AGAIN to catch any writes that
    committed during the sleep window. This catches the common race
    where the user clicks "Generate Day" on the master portal (which
    queues an async write task) and immediately runs sync — without
    quiesce, the first checkpoint would flush only the writes that
    had committed so far, and the rest would land in a fresh WAL
    that the sync never sees.

    Query params (all optional):
      settle_seconds:  how long to wait between consecutive
                       checkpoints to detect ongoing writes
                       (default 1.5, max 5.0)
      max_iterations:  hard cap on settle loop iterations so the
                       endpoint never hangs forever even if master
                       is sustained-write-busy (default 5, max 10)

    Returns the busy/log/checkpointed counts from the FINAL checkpoint
    plus on-disk byte sizes (captured inside the connection lifetime
    to avoid a TOCTOU race), plus settle_iterations and settle_total_ms
    so callers can see whether the master needed time to settle.
    """
    # 1/s per-IP cap — see _CHECKPOINT_LIMIT.
    client_ip = (request.client.host if request.client else "") or "unknown"
    _CHECKPOINT_LIMIT.check(client_ip)

    # Parse + clamp settle params.
    try:
        settle_seconds = float(request.query_params.get("settle_seconds", "1.5"))
    except (TypeError, ValueError):
        settle_seconds = 1.5
    settle_seconds = max(0.0, min(5.0, settle_seconds))
    try:
        max_iterations = int(request.query_params.get("max_iterations", "5"))
    except (TypeError, ValueError):
        max_iterations = 5
    max_iterations = max(1, min(10, max_iterations))

    db_path = _configured_db_path()
    result = {"db_path": db_path}
    try:
        if not os.path.exists(db_path):
            return {**result, "ok": False, "error": "database file does not exist"}

        import time as _time_local
        loop_started = _time_local.monotonic()
        connection = connect_db(db_path)
        try:
            # Quiesce loop: checkpoint, wait, checkpoint again. If the
            # second checkpoint finds nothing new, master is settled.
            # If it finds new pages, repeat — there's still a writer
            # active, so wait for them too.
            #
            # busy semantics:
            #   busy=0:  no other connection blocked the truncation
            #   busy=1:  at least one other connection held the WAL
            #            open and prevented full truncation; the
            #            requested pages were still flushed though
            #
            # We treat "settled" as: log_pages == 0 AND busy == 0 on
            # the LATEST checkpoint, meaning nothing committed during
            # the sleep window we just observed.
            iterations = 0
            busy = log_pages = checkpointed = None
            for i in range(max_iterations):
                iterations = i + 1
                cur = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                row = cur.fetchone()
                busy, log_pages, checkpointed = (row or (None, None, None))

                # Idle case: log_pages was 0 going in (no WAL at all)
                # AND we're past iteration 1 (so we know the previous
                # iter ALSO saw an empty WAL after sleeping). Safe to
                # bail without further sleep.
                if i > 0 and log_pages == 0 and busy == 0:
                    break

                # If this is the last allowed iteration, don't bother
                # sleeping — we're going to return whatever this state is.
                if i >= max_iterations - 1:
                    break

                # Otherwise sleep and retry. A writer mid-transaction
                # will commit during this window; the next iter's
                # checkpoint will pull those pages forward.
                _time_local.sleep(settle_seconds)

            settle_total_ms = int((_time_local.monotonic() - loop_started) * 1000)

            # Capture sizes INSIDE the connection lifetime. The OS
            # filesystem layer is shared, but holding the connection
            # open means SQLite's own cross-process WAL lock keeps
            # any other writer from starting a fresh transaction
            # mid-read, so the wal_bytes value we report is the one
            # callers actually got from this exact checkpoint.
            sizes = {}
            for suffix, key in (("", "db_bytes"), ("-wal", "wal_bytes"), ("-shm", "shm_bytes")):
                p = db_path + suffix
                sizes[key] = os.path.getsize(p) if os.path.exists(p) else 0

            result.update({
                "ok": True,
                "busy": busy,
                "log_pages": log_pages,
                "checkpointed_pages": checkpointed,
                "settle_iterations": iterations,
                "settle_total_ms": settle_total_ms,
                "settle_seconds": settle_seconds,
                **sizes,
            })
        finally:
            connection.close()
        return result
    except Exception as e:
        _log.exception("WAL checkpoint failed: %s", e)
        return {**result, "ok": False, "error": str(e)}


# -----------------------------------------------------------------------
# Player-side: sync-from-master endpoint
#
# Performs the same sequence as a Linux player's ~/sync-krevon-db.sh shell
# script, but as a Python endpoint inside the player's API process.
# Lets the user trigger a manual sync from the web portal without
# SSHing into the box. Cron continues to run the shell script for
# unattended hourly syncs (works even if the API process is wedged).
#
# Sequence (must match the shell script for behavior parity):
#   1. POST master /system/db/checkpoint to flush WAL into main .db
#   2. Force NFS attribute revalidation (os.stat on src)
#   3. Copy master DB → local .tmp
#   4. PRAGMA integrity_check on the .tmp copy
#   5. Atomic rename .tmp → live local DB
#   6. Push reload_data to local player command queue
#
# Refuses with 403 unless this box is in player mode — running it on
# a master/standalone box would either no-op (master_url not set) or
# attempt to overwrite the box's own DB with itself.
# -----------------------------------------------------------------------


import datetime as _sync_dt
import shutil as _sync_shutil
import sqlite3 as _sync_sqlite
import time as _sync_time
import requests as _sync_requests
import json as _sync_json


# Per-process lock guarding the entire sync sequence. Without this,
# two concurrent /sync-from-master calls would both write to the same
# `dst.tmp` path simultaneously — best case one fails noisily, worst
# case both believe they succeeded and the rename order corrupts the
# live DB. The lock serializes them: the first call holds the lock
# until done, the second returns HTTP 409 immediately so the user
# (or the Mac app) gets fast feedback that they double-tapped instead
# of the system silently doing the wrong thing.
_sync_in_progress_lock = _threading.Lock()

# Minimum interval between successful sync calls. Even with the
# concurrency lock, doing back-to-back syncs while the player is
# actively reading the live DB risks corruption: each swap can land
# in the middle of a SQLite query and leave the player's WAL/SHM
# state inconsistent with the new .db. Cron sync (1/hour) almost
# never hits an active query; rapid sync (5/30sec) almost always
# does. This guard caps the rate so the danger window shrinks back
# to "rare". Configurable via main_config.json sync_min_interval_seconds.
_DEFAULT_SYNC_MIN_INTERVAL = 10.0
_last_sync_completed_at: float = 0.0
_last_sync_lock = _threading.Lock()  # protects the timestamp read/write


@router.post("/sync-from-master")
def sync_from_master(request: Request):
    """Manually trigger a master→player DB sync.

    Returns a JSON summary on success or failure. The endpoint never
    swaps in a corrupt DB — if integrity_check fails on the temp
    copy, the existing live DB is left untouched and the temp file
    is removed.

    Concurrency: only one sync runs at a time per box. Concurrent
    callers receive HTTP 409.
    """
    from krevon.server.api.role_guard import is_player

    if not is_player():
        raise HTTPException(
            status_code=403,
            detail=(
                "Sync is a player-only operation. This box is not "
                "configured as role=player."
            ),
        )

    # Declare the rate-limit timestamp as global up front, before any
    # reference. Python requires `global` to appear before the first
    # use of the name within a function — putting it at the top keeps
    # the read AND the write both bound to the module-level variable.
    global _last_sync_completed_at

    # Min-interval check. Reads the timestamp the LAST successful sync
    # set when it finished. If we're inside the cooldown window, refuse
    # immediately with HTTP 429 — DON'T touch the lock yet because the
    # in-progress lock is for serializing concurrent calls, while this
    # check is for rate-limiting completed calls.
    import time as _t_local
    conf = StationManager().server_conf
    try:
        min_interval = float(conf.get("sync_min_interval_seconds", _DEFAULT_SYNC_MIN_INTERVAL))
    except (TypeError, ValueError):
        min_interval = _DEFAULT_SYNC_MIN_INTERVAL
    now_mono = _t_local.monotonic()
    with _last_sync_lock:
        since_last = now_mono - _last_sync_completed_at if _last_sync_completed_at else None
    if since_last is not None and since_last < min_interval:
        wait = max(1, int(min_interval - since_last) + 1)
        raise HTTPException(
            status_code=429,
            detail=(
                f"Last sync ran {since_last:.1f}s ago. Sync is rate-limited to "
                f"once per {min_interval:.0f}s to protect the live DB. "
                f"Try again in {wait}s."
            ),
        )

    # Non-blocking lock acquire — if another sync is in flight, fail
    # fast with 409 so the caller knows their click was a no-op rather
    # than waiting on an opaque timeout.
    if not _sync_in_progress_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail=(
                "A sync is already in progress on this box. "
                "Wait a moment and try again."
            ),
        )
    try:
        result = _do_sync_from_master(request)
        # Only stamp the rate-limit timer on a successful sync. A
        # failed sync (master unreachable, integrity check failed,
        # etc.) shouldn't lock the user out of trying again.
        if isinstance(result, dict) and result.get("ok"):
            with _last_sync_lock:
                _last_sync_completed_at = _t_local.monotonic()
            # Sentinel file (runtime/.last_sync) is now written inside
            # _do_sync_from_master so both this manual path and the
            # auto-sync agent's direct calls update it consistently.
        return result
    finally:
        _sync_in_progress_lock.release()


def _do_sync_from_master(request: Request) -> dict:
    """Run one sync and leave its outcome for the TV's screen
    (krevon/sync_progress.py): done, or failed with the reason."""
    from krevon import sync_progress
    try:
        result = _do_sync_steps(request)
    except Exception as e:  # noqa: BLE001
        sync_progress.report("failed", note=str(e)[:120])
        raise
    if isinstance(result, dict) and result.get("ok"):
        sync_progress.report("done")
    else:
        sync_progress.report("failed", note=str((result or {}).get("error") or "")[:120])
    return result



def _note_player_behind(db_path: str, summary: dict, *, live: bool = False) -> None:
    """A server that runs a newer Krevon than this TV: the database is
    still used (schema changes are additive), but say "update this TV" in
    the log and in the sync result (krevon/db_schema.py)."""
    try:
        from krevon import db_schema
        behind = db_schema.newer_than_this_player(db_path, live=live)
        if behind:
            summary["player_behind_server"] = behind
    except Exception as e:  # noqa: BLE001
        _log.info("sync-from-master: schema version check skipped: %s", e)


def _check_and_swap(tmp: str, dst: str, summary: dict) -> Optional[dict]:
    """Steps 2-3 of a sync that downloaded a whole copy (``tmp``): check
    it, then copy it into the live database. Returns ``summary`` with the
    error when it failed (the live database untouched), None when done
    (``summary["_db_bytes"]``: the copy's size)."""
    from krevon import sync_progress
    # Step 2: integrity-check the downloaded file. Refuses to swap a
    # corrupt DB into place — leaves the existing live DB untouched.
    sync_progress.report("check")
    try:
        connection = _sync_sqlite.connect(tmp)
        try:
            cur = connection.execute("PRAGMA integrity_check;")
            row = cur.fetchone()
            check = (row[0] if row else "unknown") or "unknown"
            # An EMPTY database passes integrity_check. If the download
            # was removed under us (two syncs on one temp file — review
            # 2026-10-03), connect() just made a fresh empty one, and
            # swapping that in blanks every channel on this box.
            if check == "ok" and not connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'liquid_blocks'").fetchone():
                check = "downloaded database has no schedule table"
        finally:
            connection.close()
    except Exception as e:
        summary["error"] = f"integrity_check raised: {e}"
        summary["stage"] = "integrity_check"
        try:
            os.remove(tmp)
        except OSError:
            pass
        return summary

    if check != "ok":
        summary["error"] = (
            f"synced DB failed integrity_check ({check}); "
            "live DB left unchanged"
        )
        summary["stage"] = "integrity_check"
        summary["integrity_check"] = check
        try:
            os.remove(tmp)
        except OSError:
            pass
        return summary

    db_bytes = 0
    try:
        db_bytes = os.path.getsize(tmp)
    except OSError:
        pass

    _note_player_behind(tmp, summary)

    # Step 3: copy pages from tmp INTO the live dst using SQLite's
    # online backup API. See the original commit message for why
    # os.replace is unsafe with active readers — the backup API is
    # the right tool for "swap a DB while connections are open."
    try:
        src_conn = connect_db(tmp)
        try:
            dst_conn = connect_db(dst)
            try:
                # In steps of 4096 pages (16 MB), reporting how far it is:
                # the screen shows it, and readers get in between steps.
                sync_progress.report("apply", 0, 0)
                src_conn.backup(
                    dst_conn, pages=4096, sleep=0.02,
                    progress=lambda _status, remaining, total:
                        sync_progress.report("apply", total - remaining, total))
                # backup() writes EVERY page of the ~300MB master DB into
                # dst's -wal sidecar (connect_db opens WAL mode). Without
                # an explicit truncating checkpoint here, that 300MB stays
                # in the WAL: the player process's own long-lived reader
                # connections keep SQLite's automatic checkpoint from
                # reclaiming it, so the WAL only grows — ~300MB per hourly
                # sync — until it's so large SQLite can't lock the file
                # inside busy_timeout and the whole DB wedges with
                # "database is locked" (the 2026-06-13 player incident:
                # a 62GB WAL). TRUNCATE folds the pages into the main file
                # and shrinks the WAL back to zero every sync, the same
                # healthy steady-state a non-wedged player already shows.
                try:
                    dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception as ckpt_err:
                    # Non-fatal: the swap itself succeeded. Log loudly so a
                    # checkpoint that can't complete (a reader pinning the
                    # WAL) is visible before it ratchets out of control.
                    _log.warning(
                        "sync-from-master: post-swap WAL checkpoint failed "
                        "(%s) — WAL may not have truncated; watch its size.",
                        ckpt_err,
                    )
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        try:
            os.remove(tmp)
        except OSError:
            pass
    except Exception as e:
        summary["error"] = (
            f"sqlite backup {tmp} -> {dst} failed: {e}. "
            "Live DB may be in an inconsistent state — check integrity."
        )
        summary["stage"] = "db_swap"
        try:
            os.remove(tmp)
        except OSError:
            pass
        return summary
    summary["_db_bytes"] = db_bytes
    return None


def _do_sync_steps(request: Request) -> dict:
    """Inner implementation — caller holds _sync_in_progress_lock.

    Sequence (all over HTTP, no NFS):
      1. Only the changed pages, written straight into the live local DB
         (krevon/db_pages.py) — when that is not possible, a copy of the
         master's snapshot: by delta (krevon/db_delta.py) or in full from
         GET /system/db/dump, then
      2. Integrity-check the downloaded copy
      3. Backup-API swap of the copy into the live local DB
      4. List station configs from master GET /system/confs
      5. Download each config to confs/<name>.json.tmp + atomic rename
      6. Remove local *.json that master no longer has (skip main_config.json)
      7. Push reload_data to player command queue
    """
    from krevon import sync_progress
    conf = StationManager().server_conf
    master_url = (conf.get("master_url") or "").rstrip("/")
    if not master_url:
        raise HTTPException(
            status_code=400,
            detail="master_url is not configured.",
        )

    dst = conf.get("db_path") or "runtime/krevon_fluid.db"
    tmp = dst + ".tmp"
    confs_dir = _confs_dir()

    started = _sync_time.monotonic()
    summary = {
        "ok": False,
        "started_at": _sync_dt.datetime.now().isoformat(timespec="seconds"),
        "master_url": master_url,
        "dst": dst,
    }

    # Step 1: download fresh DB snapshot from master.
    # Streamed in 64 KB chunks straight to a temp file so a large DB
    # doesn't sit in memory. The dump endpoint uses sqlite's backup API
    # so what we download is guaranteed consistent even if master is
    # mid-write — no "checkpoint first" dance needed.
    #
    # First try a DELTA: fetch only the 4 KiB blocks that differ from the
    # database this box already has (krevon/db_delta.py). The assembled
    # file is checksum-verified to be exactly the master's snapshot; on
    # any problem — or an older master without the routes — fall through
    # to the full download below.
    delta = _download_db_by_delta(master_url, dst, tmp)
    if delta is not None and delta.get("unpaired"):
        summary["error"] = "this TV is not paired with the server yet"
        summary["stage"] = "pairing"
        return summary
    if delta is not None:
        summary["db_delta"] = delta
    else:
        sync_progress.report("snapshot")
        # Set once the whole file is down: a download that fails part way
        # (connection lost, disk full) must not leave a partial copy of
        # the database (hundreds of MB) behind in runtime/.
        downloaded = False
        try:
            r = _sync_requests.get(
                f"{master_url}/system/db/dump",
                stream=True,
                timeout=60,
            )
            if r.status_code == 401:
                # Not paired with this master yet — krevon/master_pairing.py is
                # asking, and syncs as soon as an admin approves this TV.
                summary["error"] = "this TV is not paired with the server yet"
                summary["stage"] = "pairing"
                return summary
            if r.status_code == 403 and "Cloudflare Access" in (r.text or ""):
                summary["error"] = (
                    "the server's address is behind Cloudflare Access and this "
                    "TV has no Access token (runtime/cf_access.json)")
                summary["stage"] = "db_download"
                return summary
            if not r.ok:
                summary["error"] = (
                    f"master DB dump returned HTTP {r.status_code}: "
                    f"{r.text[:200] if r.text else ''}"
                )
                summary["stage"] = "db_download"
                return summary
            bytes_downloaded = 0
            try:
                expected = int(r.headers.get("Content-Length") or 0)
            except ValueError:
                expected = 0
            sync_progress.report("download", 0, expected)
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
                        bytes_downloaded += len(chunk)
                        sync_progress.report("download", bytes_downloaded, expected)
            # The delta path says what it did; so does this one (a TV's
            # first sync used to leave no line at all in its own log).
            _log.info("database synced by full download: %.1f MB",
                      bytes_downloaded / 1e6)
            downloaded = True
        except _sync_requests.exceptions.RequestException as e:
            summary["error"] = f"could not reach master to download DB: {e}"
            summary["stage"] = "db_download"
            return summary
        except OSError as e:
            summary["error"] = f"could not save the downloaded DB to {tmp}: {e}"
            summary["stage"] = "db_download"
            return summary
        finally:
            if not downloaded:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    if delta is not None and delta.get("written_in_place"):
        # The live database already IS the server's snapshot (checked by
        # the server, matched by checksum): nothing to check or copy.
        db_bytes = 0
        try:
            db_bytes = os.path.getsize(dst)
        except OSError:
            pass
        _note_player_behind(dst, summary, live=True)
    else:
        failed = _check_and_swap(tmp, dst, summary)
        if failed is not None:
            return failed
        db_bytes = summary.pop("_db_bytes", 0)

    sync_progress.report("settings")

    # Step 4-6: confs sync. Done after DB so a confs failure doesn't
    # leave the player with new station configs but stale schedules.
    confs_summary = _sync_confs_from_master(master_url, confs_dir)
    summary["confs"] = confs_summary
    if not confs_summary.get("ok"):
        # Confs failure is reported but doesn't roll back the DB sync.
        # The DB IS the master's latest state; missing some configs is
        # recoverable on the next sync.
        summary["confs_warning"] = (
            "DB synced successfully but station configs sync failed; "
            "see 'confs' for details."
        )

    # Step 6a.5: library_roots merge. The player's main_config.json
    # holds its OWN library_roots (pointing at the player's local
    # filesystem — e.g. /mnt/synology/shows on a Linux box). When
    # master adds a brand-new library_roots category (e.g. 'music'),
    # players would keep silently ignoring it until the user hand-
    # edited main_config.json. This merge adds missing KEYS only,
    # inferring the player's local path from its existing roots'
    # common parent directory. Paths for keys the player already has
    # are LEFT ALONE — the user's explicit overrides win.
    try:
        roots_summary = _merge_library_roots_from_master(master_url)
        summary["library_roots"] = roots_summary
    except Exception as e:
        _log.warning("sync-from-master: library_roots merge failed: %s", e)
        summary["library_roots"] = {"ok": False, "error": str(e)}

    # Step 6b: runtime-assets sync. Pulls off_air/signoff/standby/brb
    # + everything under guide_images/ and guide_audio/ so a player
    # has all the media files its station configs reference. Done
    # after confs so new stations that reference new assets have
    # those assets available by the time the player's StationManager
    # reloads. See `_sync_runtime_assets_from_master` for the long
    # comment on why this was missing for so long.
    runtime_dir = _runtime_dir()
    assets_summary = _sync_runtime_assets_from_master(master_url, runtime_dir)
    summary["runtime_assets"] = assets_summary
    if not assets_summary.get("ok"):
        summary["runtime_assets_warning"] = (
            "DB + confs synced but runtime-assets sync had errors; "
            "see 'runtime_assets' for details."
        )

    # Step 7a: reload OUR OWN process's StationManager. The API server
    # is a separate multiprocessing.Process from the player, so its
    # StationManager Borg singleton is independent. Without this call,
    # endpoints that read from StationManager().stations (e.g. /summary,
    # /schedules/*) keep showing whatever station list this process
    # loaded at startup — even after we've written fresh confs to disk.
    # _reload_stations() also chains LiquidManager.reload_schedules(),
    # so both caches refresh together.
    api_reloaded = False
    try:
        StationManager()._reload_stations()
        api_reloaded = True
    except Exception as e:
        _log.warning("sync-from-master: API process StationManager reload failed: %s", e)

    # Step 7b: push reload_data so the running player ALSO drops its
    # in-memory schedule + station cache. Best-effort — if the queue
    # isn't available (rare, would mean the player subprocess is gone),
    # the sync still succeeded; the next restart picks up new data.
    reloaded = False
    try:
        command_queue = getattr(request.app.state, "player_command_queue", None)
        if command_queue is not None:
            command_queue.put({"command": "reload_data"})
            reloaded = True
    except Exception as e:
        _log.warning("sync-from-master: reload push failed: %s", e)

    # Step 8: pull the user list from master so portal logins work
    # locally on this box. Best-effort — a sync failure here doesn't
    # rollback the DB+confs sync that already succeeded; it just
    # means logins will use the previously-cached file (or none if
    # this is a brand-new player). The endpoint streams back
    # users.json verbatim including PBKDF2-600k hashes; same trust
    # model as the DB dump above.
    users_synced = False
    try:
        # Pass the cached media-auth secret if we have one — master
        # gates /auth/users-snapshot on this header to keep the
        # password-hash dump from being anonymously LAN-pullable.
        media_secret = (conf.get("cached_media_secret") or "").strip()
        users_headers = {}
        if media_secret:
            users_headers["X-Krevon-Media-Auth"] = media_secret
        ur = _sync_requests.get(
            f"{master_url}/auth/users-snapshot",
            headers=users_headers,
            timeout=10,
        )
        if ur.ok:
            payload = ur.json()
            users_list = (payload or {}).get("users") or []
            if isinstance(users_list, list):
                # Route through krevon.auth so the cross-process
                # _users_lock is acquired AND the in-process mtime
                # cache is invalidated. Direct os.replace would
                # win the last-writer race against a concurrent
                # update_user() and clobber a just-saved password.
                from krevon import auth as _kauth
                with _kauth._users_lock:  # noqa: SLF001
                    _kauth._save_users_raw({"users": users_list})  # noqa: SLF001
                users_synced = True
        else:
            _log.info("sync-from-master: users snapshot HTTP %d (skipped)",
                      ur.status_code)
    except Exception as e:  # noqa: BLE001
        _log.info("sync-from-master: users snapshot fetch failed: %s", e)

    elapsed_ms = int((_sync_time.monotonic() - started) * 1000)
    summary.update({
        "ok": True,
        "duration_ms": elapsed_ms,
        "db_bytes": db_bytes,
        "integrity_check": "ok",
        "reloaded": reloaded,
        "users_synced": users_synced,
    })

    # Persist the wall-clock timestamp every successful sync — both
    # manual (HTTP endpoint) and auto (SyncAgent._tick) paths flow
    # through here, so writing the sentinel inside this function is the
    # only place that catches both. Was previously written only in the
    # HTTP wrapper, which meant auto-syncs fired every hour but the
    # admin "last sync" timestamp stayed pinned to the last manual
    # sync — players appeared to be hours stale even though they
    # weren't. Bug surfaced 2026-05-05.
    try:
        sentinel = os.path.join(os.path.dirname(dst) or ".", ".last_sync")
        now_utc = _sync_dt.datetime.utcnow().replace(microsecond=0)
        with open(sentinel, "w", newline="\n") as f:
            f.write(now_utc.isoformat() + "Z")
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not write last-sync sentinel: %s", e)

    return summary


def _merge_library_roots_from_master(master_url: str) -> dict:
    """Ensure every library_roots category on master exists in the
    player's main_config.json. Paths are NEVER overwritten on existing
    keys — the player's local filesystem convention is sacred and
    must survive a sync.

    Missing keys get a path inferred from the common parent directory
    of the player's existing roots (e.g. if shows=/mnt/synology/shows,
    the new music root becomes /mnt/synology/music). On a fresh install
    with zero existing roots, master's path is used verbatim as a
    starting point; the user adjusts after.
    """
    import os as _os
    import json as _json
    summary = {"ok": True, "added": [], "unchanged": [], "errors": []}

    # Read master's canonical roots
    try:
        resp = _sync_requests.get(master_url.rstrip("/") + "/library/roots", timeout=10)
        resp.raise_for_status()
        master_roots = (resp.json() or {}).get("library_roots") or {}
    except Exception as e:
        summary["ok"] = False
        summary["errors"].append(f"fetch /library/roots: {e}")
        return summary

    # Read-merge-write inside StationIO.update_main_config so this
    # is process-wide-locked + atomic. Second review 2026-05-13. The
    # decision is made from the file as read under that lock, and
    # update_main_config writes nothing when no key was added — this
    # runs on every sync, and an unchanged rewrite raced the player
    # process's own settings saves.
    changed = [False]

    def _apply(cfg: dict) -> None:
        changed[0] = False
        summary["added"] = []
        summary["unchanged"] = []
        local_roots = dict(cfg.get("library_roots") or {})
        # Infer a base directory from any existing local root.
        existing_paths = [p for p in local_roots.values() if isinstance(p, str) and p]
        inferred_base = None
        if existing_paths:
            parents = {_os.path.dirname(p.rstrip("/")) for p in existing_paths}
            if len(parents) == 1:
                inferred_base = parents.pop()

        for key in master_roots.keys():
            if key in local_roots and local_roots[key]:
                summary["unchanged"].append(key)
                continue
            if inferred_base:
                path = _os.path.join(inferred_base, key)
            else:
                # No existing roots — use master's path as a starting
                # point; user will edit after.
                path = master_roots[key]
            local_roots[key] = path
            summary["added"].append({"key": key, "path": path})
            changed[0] = True

        if changed[0]:
            cfg["library_roots"] = local_roots

    try:
        from krevon.station_io import StationIO
        StationIO().update_main_config(_apply)
    except FileNotFoundError:
        # No main_config.json at all on a fresh install — write a new
        # one with just library_roots.
        try:
            from krevon.station_io import StationIO as _SIO
            _SIO().update_main_config(lambda c: c.__setitem__("library_roots", dict()))
            # Re-run with the fresh config now in place.
            _SIO().update_main_config(_apply)
        except Exception as e:
            summary["ok"] = False
            summary["errors"].append(f"write main_config.json: {e}")
            return summary
    except Exception as e:
        summary["ok"] = False
        summary["errors"].append(f"write main_config.json: {e}")
        return summary

    if not changed[0]:
        return summary

    # Reload server_conf so the running process picks up the new keys
    # without a restart (same pattern as PUT /library/roots).
    try:
        sm = StationManager()
        if hasattr(sm, "load_main_config"):
            sm.load_main_config()
    except Exception as e:
        summary["errors"].append(f"reload server_conf: {e}")

    return summary


def _sync_confs_from_master(master_url: str, confs_dir: str) -> dict:
    """Pull the station config files from master into the local confs/ dir.

    For each file in master's GET /system/confs:
      - if local file is missing or sha256 differs, download to .tmp and
        atomic-rename
    For each local *.json (other than main_config.json):
      - if master no longer has it, delete it (the station was removed)

    Returns a summary dict suitable for inclusion in the parent sync
    response. Never raises — failures land in the summary so the parent
    can decide how to handle them.
    """
    summary = {
        "ok": False,
        "added": [],
        "updated": [],
        "removed": [],
        "unchanged_count": 0,
        "errors": [],
    }
    if not os.path.isdir(confs_dir):
        # Player should always have this dir (created during setup).
        # If it doesn't, surface that loudly rather than try to mkdir
        # and hide a configuration mistake.
        summary["error"] = f"local confs dir not found: {confs_dir}"
        return summary

    # Step 4: list master's files + their hashes
    try:
        r = _sync_requests.get(
            f"{master_url}/system/confs",
            timeout=15,
        )
        if not r.ok:
            summary["error"] = (
                f"master confs list returned HTTP {r.status_code}: "
                f"{r.text[:200]}"
            )
            return summary
        master_files = r.json().get("files") or []
    except _sync_requests.exceptions.RequestException as e:
        summary["error"] = f"could not reach master to list confs: {e}"
        return summary
    except Exception as e:
        summary["error"] = f"master confs list parse failed: {e}"
        return summary

    master_names = {f["name"] for f in master_files}

    # Step 5: download/update each file that's new or changed.
    for entry in master_files:
        name = entry.get("name")
        master_sha = entry.get("sha256")
        if not name or not _is_safe_confs_filename(name):
            summary["errors"].append({
                "name": name,
                "error": "master returned an unsafe or invalid filename — skipped",
            })
            continue
        local_path = os.path.join(confs_dir, name)
        local_sha = None
        if os.path.exists(local_path):
            try:
                with open(local_path, "rb") as f:
                    local_sha = _h_hashlib.sha256(f.read()).hexdigest()
            except OSError as e:
                summary["errors"].append({
                    "name": name,
                    "error": f"could not hash local file: {e}",
                })
                continue
        if local_sha == master_sha:
            summary["unchanged_count"] += 1
            continue

        # Download to .tmp, validate JSON, atomic rename
        tmp_path = local_path + ".tmp"
        try:
            dr = _sync_requests.get(
                f"{master_url}/system/confs/{name}",
                timeout=15,
            )
            if not dr.ok:
                summary["errors"].append({
                    "name": name,
                    "error": f"download HTTP {dr.status_code}",
                })
                continue
            content = dr.content
            # Validate JSON parses before installing
            try:
                import json as _json_local
                _json_local.loads(content.decode("utf-8"))
            except Exception as e:
                summary["errors"].append({
                    "name": name,
                    "error": f"downloaded file is not valid JSON: {e}",
                })
                continue
            # Verify the hash master told us about matches what we got
            actual_sha = _h_hashlib.sha256(content).hexdigest()
            if master_sha and actual_sha != master_sha:
                summary["errors"].append({
                    "name": name,
                    "error": (
                        f"hash mismatch: master said {master_sha[:12]}... "
                        f"got {actual_sha[:12]}... — content changed mid-sync"
                    ),
                })
                continue
            with open(tmp_path, "wb") as f:
                f.write(content)
            try:
                os.replace(tmp_path, local_path)
            except PermissionError:
                if local_sha is None:
                    raise
                # Windows: the player has the old file open (an off-air
                # loop plays all night). Kept beside it until it is free.
                os.replace(tmp_path, _screens_mod.pending_path(local_path))
                summary.setdefault("waiting", []).append(name)
                _log.info("sync: %s is playing; the new copy goes in when "
                          "the player lets go of it", name)
                continue
            if local_sha is None:
                summary["added"].append(name)
            else:
                summary["updated"].append(name)
        except _sync_requests.exceptions.RequestException as e:
            summary["errors"].append({"name": name, "error": str(e)})
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            continue
        except OSError as e:
            summary["errors"].append({
                "name": name,
                "error": f"write failed: {e}",
            })
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            continue

    # Step 6: delete local files master no longer has.
    # Skip main_config.json (per-box) and anything that isn't a safe
    # *.json (don't accidentally nuke .bak files or hidden stuff).
    #
    # TOCTOU note: same-process concurrent syncs are serialized by
    # _sync_in_progress_lock, so within-process races on this loop
    # don't happen. The remaining race window is microseconds between
    # the os.listdir snapshot and the actual os.remove — a cross-
    # process actor (rare: another sync agent, manual shell, fresh-
    # install wizard writing a conf) could move/delete the file in
    # that window. Defensive: snapshot the listing once, re-verify
    # the file still exists right before removal, and treat
    # FileNotFoundError as a no-op (someone else already removed it).
    candidates = []
    for local_name in os.listdir(confs_dir):
        if local_name == "main_config.json":
            continue
        if not local_name.endswith(".json"):
            continue
        if local_name in master_names:
            continue
        local_path = os.path.join(confs_dir, local_name)
        if not os.path.isfile(local_path):
            continue
        candidates.append((local_name, local_path))

    for local_name, local_path in candidates:
        try:
            os.remove(local_path)
            summary["removed"].append(local_name)
        except FileNotFoundError:
            # Already gone — concurrent sync / external delete won
            # the race. Not an error from our perspective; the end
            # state matches what we wanted.
            pass
        except OSError as e:
            summary["errors"].append({
                "name": local_name,
                "error": f"remove failed: {e}",
            })

    summary["ok"] = (len(summary["errors"]) == 0)
    return summary


def _sync_runtime_assets_from_master(master_url: str, runtime_dir: str) -> dict:
    """Pull replicable runtime assets from master into the local runtime/ dir.

    Mirrors `_sync_confs_from_master` structure (same summary shape) but
    handles binary files + nested paths (guide_images/foo.png,
    guide_audio/bar.mp3). For each file in master's GET
    /system/runtime-assets:
      - if local file is missing or sha256 differs, download to .tmp and
        atomic-rename into place. Creates parent subdirs as needed.

    For orphan cleanup: only touches files INSIDE the replicable
    subdirs (guide_images/, guide_audio/). Top-level replicable files
    are added if missing but never deleted — they're rare enough that
    the user almost certainly wants to keep them around. Critically,
    this never touches the DB, sockets, logs, HLS segments, or backups
    because those live outside the replicable allowlist.

    Returns a summary dict suitable for inclusion in the parent sync
    response. Never raises — failures land in the summary.

    Added 2026-04-20 to fix a long-standing gap: the master exposes
    /system/runtime-assets (listing + per-file download) but nothing
    on the player called those endpoints, so runtime assets only ever
    propagated via manual scp. New shows/logos/audio added to master
    silently failed to reach players. Adding this call to the sync
    orchestrator means every sync refreshes runtime assets too.
    """
    summary = {
        "ok": False,
        "added": [],
        "updated": [],
        "removed": [],
        "unchanged_count": 0,
        "errors": [],
    }
    if not os.path.isdir(runtime_dir):
        summary["error"] = f"local runtime dir not found: {runtime_dir}"
        return summary

    # List master's files + their hashes
    try:
        r = _sync_requests.get(
            f"{master_url}/system/runtime-assets",
            timeout=15,
        )
        if not r.ok:
            summary["error"] = (
                f"master runtime-assets list returned HTTP {r.status_code}: "
                f"{r.text[:200]}"
            )
            return summary
        master_files = r.json().get("files") or []
    except _sync_requests.exceptions.RequestException as e:
        summary["error"] = f"could not reach master to list runtime-assets: {e}"
        return summary
    except Exception as e:
        summary["error"] = f"master runtime-assets list parse failed: {e}"
        return summary

    master_names = {f["name"] for f in master_files}

    # Download/update each file that's new or changed.
    # Files can be nested (e.g. "guide_images/promo.png") so mkdir -p
    # the parent before writing. Binary content, so no JSON validation
    # like the confs sync does — just sha256 check on download.
    for entry in master_files:
        name = entry.get("name")
        master_sha = entry.get("sha256")
        if name and name.split("/", 1)[0] == _OLD_RUNTIME_IMAGES_DIR:
            # A master not yet updated still lists its old picture
            # folder. Nothing on this TV reads those copies (the guide
            # page comes from the master), so skip them quietly rather
            # than report an error (release review 2026-11-28).
            continue
        if not name or not _is_safe_runtime_path(name):
            summary["errors"].append({
                "name": name,
                "error": "master returned an unsafe or invalid runtime path — skipped",
            })
            continue
        local_path = os.path.join(runtime_dir, name)
        local_sha = None
        if os.path.exists(local_path):
            try:
                with open(local_path, "rb") as f:
                    local_sha = _h_hashlib.sha256(f.read()).hexdigest()
            except OSError as e:
                summary["errors"].append({
                    "name": name,
                    "error": f"could not hash local file: {e}",
                })
                continue
        if local_sha == master_sha:
            summary["unchanged_count"] += 1
            if _screens_mod.has_pending(local_path):
                try:    # an older copy than what is here now: not wanted
                    os.remove(_screens_mod.pending_path(local_path))
                except OSError:
                    pass
            continue
        # This copy was downloaded already and waits for the player to let
        # go of the old one (Windows): swap it in when it can, no download.
        if master_sha and _screens_mod.has_pending(local_path):
            try:
                with open(_screens_mod.pending_path(local_path), "rb") as f:
                    pending_sha = _h_hashlib.sha256(f.read()).hexdigest()
            except OSError:
                pending_sha = None
            if pending_sha == master_sha:
                if _screens_mod.take_pending(local_path):
                    summary["updated"].append(name)
                else:
                    summary.setdefault("waiting", []).append(name)
                continue

        # Make sure parent dir exists (guide_images/, guide_audio/).
        parent = os.path.dirname(local_path)
        if parent and not os.path.isdir(parent):
            try:
                os.makedirs(parent, exist_ok=True)
            except OSError as e:
                summary["errors"].append({
                    "name": name,
                    "error": f"could not create parent dir {parent}: {e}",
                })
                continue

        # Stream-download to .tmp, verify hash, atomic rename.
        # Streamed because these can be big (mp4s, png logos).
        tmp_path = local_path + ".tmp"
        try:
            dr = _sync_requests.get(
                f"{master_url}/system/runtime-assets/{name}",
                stream=True,
                timeout=120,  # bigger timeout — signoff.mp4 is ~70MB
            )
            if not dr.ok:
                summary["errors"].append({
                    "name": name,
                    "error": f"download HTTP {dr.status_code}",
                })
                continue
            hasher = _h_hashlib.sha256()
            with open(tmp_path, "wb") as f:
                for chunk in dr.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
                        hasher.update(chunk)
            actual_sha = hasher.hexdigest()
            if master_sha and actual_sha != master_sha:
                summary["errors"].append({
                    "name": name,
                    "error": (
                        f"hash mismatch: master said {master_sha[:12]}... "
                        f"got {actual_sha[:12]}... — content changed mid-sync"
                    ),
                })
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                continue
            try:
                os.replace(tmp_path, local_path)
            except PermissionError:
                if local_sha is None:
                    raise
                # Windows: the player has the old file open (an off-air
                # loop plays all night). Kept beside it until it is free.
                os.replace(tmp_path, _screens_mod.pending_path(local_path))
                summary.setdefault("waiting", []).append(name)
                _log.info("sync: %s is playing; the new copy goes in when "
                          "the player lets go of it", name)
                continue
            if local_sha is None:
                summary["added"].append(name)
            else:
                summary["updated"].append(name)
        except _sync_requests.exceptions.RequestException as e:
            summary["errors"].append({"name": name, "error": str(e)})
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            continue
        except OSError as e:
            summary["errors"].append({
                "name": name,
                "error": f"write failed: {e}",
            })
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            continue

    # Orphan cleanup — ONLY inside the replicable subdirs. Never touches
    # top-level files (preserve user's manually-placed stuff) and never
    # touches non-replicable dirs like hls/, backups/, etc. Guarded by
    # _is_safe_runtime_path so a bug above can't nuke arbitrary files.
    for subdir in _RUNTIME_REPLICABLE_DIRS:
        full_subdir = os.path.join(runtime_dir, subdir)
        if not os.path.isdir(full_subdir):
            continue
        for child in os.listdir(full_subdir):
            if child.startswith("."):
                continue
            rel = f"{subdir}/{child}"
            if rel in master_names:
                continue
            if not _is_safe_runtime_path(rel):
                continue
            full_child = os.path.join(full_subdir, child)
            if not os.path.isfile(full_child):
                continue
            try:
                os.remove(full_child)
                summary["removed"].append(rel)
            except OSError as e:
                summary["errors"].append({
                    "name": rel,
                    "error": f"remove failed: {e}",
                })

    _tidy_old_guide_pictures(runtime_dir, summary)

    summary["ok"] = (len(summary["errors"]) == 0)
    return summary


def _tidy_old_guide_pictures(runtime_dir: str, summary: dict) -> None:
    """Delete this TV's synced copies of the five pictures Krevon used
    to ship in runtime/logo_images/ (release review 2026-11-28) — by
    name, nothing else — and the folder once it is empty. A user's own
    pictures now arrive in guide_images/ from the master."""
    old_dir = os.path.join(runtime_dir, _OLD_RUNTIME_IMAGES_DIR)
    if not os.path.isdir(old_dir) or os.path.islink(old_dir):
        return
    for name in _OLD_SHIPPED_PICTURES:
        full = os.path.join(old_dir, name)
        if os.path.isfile(full) and not os.path.islink(full):
            try:
                os.remove(full)
                summary["removed"].append(f"{_OLD_RUNTIME_IMAGES_DIR}/{name}")
            except OSError:
                pass   # tried again at the next sync
    try:
        os.rmdir(old_dir)
    except OSError:
        pass   # not empty: what is left is not ours to delete


@router.get("/sync-status")
def sync_status():
    """Lightweight status endpoint for the web portal's sync widget.

    Returns role, master URL (if player), and the local DB's last
    modified timestamp so the UI can show "last synced X minutes ago".
    Cheap to call — just two stat calls and a config lookup.
    """
    conf = StationManager().server_conf
    role = conf.get("role", "standalone")
    master_url = conf.get("master_url") or ""
    db_path = conf.get("db_path") or "runtime/krevon_fluid.db"
    src = conf.get("master_db_path") or "/mnt/krevon/runtime/krevon_fluid.db"

    out = {
        "role": role,
        "master_url": master_url,
        "db_path": db_path,
        "master_db_path": src,
    }

    # "When did we last successfully sync?" — the sync code uses
    # SQLite's online backup API which writes the WAL, not the main
    # .db file, so its mtime doesn't advance on sync. Use a sentinel
    # file (runtime/.last_sync) written by sync_from_master on success.
    # Fall back to db mtime for boxes that haven't run sync yet
    # (e.g. cron-shell-script syncs from the old scheme).
    try:
        sentinel = os.path.join(os.path.dirname(db_path) or ".", ".last_sync")
        if os.path.exists(sentinel):
            # Prefer the sentinel's FILE CONTENTS (a UTC ISO string
            # written by sync_from_master) over the mtime — that
            # carries the "Z" suffix so the browser parses it as UTC.
            # Falls back to mtime if the contents can't be read.
            try:
                with open(sentinel, "r") as f:
                    iso = f.read().strip()
                if iso:
                    out["local_db_iso"] = iso
                else:
                    raise ValueError("empty sentinel")
                out["local_db_mtime"] = os.path.getmtime(sentinel)
            except Exception:
                mtime = os.path.getmtime(sentinel)
                out["local_db_mtime"] = mtime
                out["local_db_iso"] = _sync_dt.datetime.utcfromtimestamp(mtime).isoformat(timespec="seconds") + "Z"
        elif os.path.exists(db_path):
            mtime = os.path.getmtime(db_path)
            out["local_db_mtime"] = mtime
            out["local_db_iso"] = _sync_dt.datetime.utcfromtimestamp(mtime).isoformat(timespec="seconds") + "Z"
        else:
            out["local_db_mtime"] = None
        if os.path.exists(db_path):
            out["local_db_bytes"] = os.path.getsize(db_path)
    except OSError as e:
        out["local_db_mtime"] = None
        out["local_db_error"] = str(e)

    # Master DB mtime over NFS — best-effort. If the mount isn't there
    # or NFS is slow, just skip it rather than blocking the response.
    try:
        if role == "player" and os.path.exists(src):
            m = os.path.getmtime(src)
            out["master_db_mtime"] = m
            out["master_db_iso"] = _sync_dt.datetime.fromtimestamp(m).isoformat(timespec="seconds")
    except OSError as e:
        out["master_db_error"] = str(e)

    return out


# -----------------------------------------------------------------------
# Station config .bak file cleanup
#
# Every successful station edit and every station deletion writes a
# <station>.json.bak file in confs/ (see krevon/station_io.py). These
# accumulate forever — there's no rotation. Long-running installations
# end up with dozens of stale .bak files cluttering the confs/ dir.
#
# These endpoints let the user list and delete .bak files from the
# web portal instead of having to SSH in and rm them. Admin-only via
# require_master() since they mutate shared state on the master's
# (or standalone's) disk; on a player box they'd be operating on the
# NFS-mounted confs share which would corrupt the master's state.
# -----------------------------------------------------------------------


def _list_bak_files() -> list:
    """Return a list of {name, size, mtime, iso} for every .bak in confs/."""
    confs_dir = "confs"
    if not os.path.isdir(confs_dir):
        return []
    out = []
    for name in sorted(os.listdir(confs_dir)):
        if not name.endswith(".bak"):
            continue
        full = os.path.join(confs_dir, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        out.append({
            "name": name,
            "path": full,
            "size_bytes": st.st_size,
            "mtime": st.st_mtime,
            "iso": _sync_dt.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
        })
    return out


@router.get("/station-backups")
def list_station_backups():
    """List all .bak files in confs/ with size + modification time.

    Used by the System → Clean Station Backups modal so the user
    can see what would be deleted before clicking the button.
    """
    files = _list_bak_files()
    total_bytes = sum(f["size_bytes"] for f in files)
    return {"files": files, "count": len(files), "total_bytes": total_bytes}


@router.delete("/station-backups", dependencies=[Depends(require_admin)])
def delete_all_station_backups():
    """Delete every .bak file in confs/.

    Master/standalone only — on a player box this would mutate the
    NFS-mounted confs share, which is owned by the master. Returns
    the list of deleted filenames + how many bytes were freed.
    """
    from krevon.server.api.role_guard import require_master
    require_master()

    files = _list_bak_files()
    deleted = []
    errors = []
    freed_bytes = 0
    for f in files:
        try:
            os.remove(f["path"])
            deleted.append(f["name"])
            freed_bytes += f["size_bytes"]
        except OSError as e:
            errors.append({"name": f["name"], "error": str(e)})
    _log.info(
        "station-backups cleanup: deleted %d files (%d bytes freed), %d errors",
        len(deleted), freed_bytes, len(errors),
    )
    return {
        "deleted": deleted,
        "deleted_count": len(deleted),
        "freed_bytes": freed_bytes,
        "errors": errors,
    }


@router.delete("/station-backups/{filename}", dependencies=[Depends(require_admin)])
def delete_one_station_backup(filename: str):
    """Delete a single .bak file by name (no path components allowed).

    Master/standalone only.
    """
    from krevon.server.api.role_guard import require_master
    require_master()

    # Path traversal guard: reject any name with separators or that
    # doesn't end in .bak. The .bak suffix check also prevents
    # deletion of legitimate confs/*.json files. Also reject embedded
    # null bytes — Python's open/os.remove rejects them but defense in
    # depth in case any future change in the chain doesn't.
    if "/" in filename or "\\" in filename or filename in (".", "..") or "\x00" in filename:
        raise HTTPException(status_code=400, detail="invalid filename")
    if not filename.endswith(".bak"):
        raise HTTPException(status_code=400, detail="only .bak files may be deleted via this endpoint")

    full = os.path.join("confs", filename)
    if not os.path.exists(full):
        raise HTTPException(status_code=404, detail=f"backup file not found: {filename}")
    try:
        size = os.path.getsize(full)
    except OSError:
        size = 0
    try:
        os.remove(full)
    except OSError as e:
        raise HTTPException(status_code=500, detail="delete failed. See server logs for details.")
    _log.info("station-backups: deleted %s (%d bytes)", filename, size)
    return {"deleted": filename, "freed_bytes": size}


# -----------------------------------------------------------------------
# HTTP-based replication endpoints
#
# Originally players synced master state via NFS: /mnt/krevon/runtime
# for the DB and /mnt/krevon/confs symlinks for station configs.
# That approach has nasty failure modes:
#   - NFS readdir/lookup cache lag -> "file vanished mid-load"
#   - Per-file symlink workaround required for each new station
#   - Directory-symlink workaround clobbered the player's main_config.json
#   - Plenty of subtle staleness races
#
# These HTTP endpoints replace the NFS dependency for everything except
# the media library (which is large, read-only, and a natural NFS fit).
# Players fetch DB + station configs over HTTP from master, write them
# locally, and don't need any NFS mount of the master's runtime/confs.
# -----------------------------------------------------------------------


import hashlib as _h_hashlib
import tempfile as _h_tempfile

from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask


def _confs_dir() -> str:
    """The local confs/ directory. Same path StationIO uses."""
    return "confs"


def _is_safe_confs_filename(name: str) -> bool:
    """Reject path traversal, hidden files, anything that isn't a plain
    *.json filename. Also reject main_config.json — that's per-box,
    never replicated.
    """
    if "/" in name or "\\" in name or name in (".", "..") or name.startswith("."):
        return False
    if not name.endswith(".json"):
        return False
    if name == "main_config.json":
        return False
    return True


# SHA-256 cache for the listing endpoints. Re-hashing every confs file
# (~10s of small files) and every runtime asset (signoff.mp4 alone is
# 70 MB) on every list call wastes meaningful CPU on master — a Linux
# player hits these endpoints hourly via cron, plus any portal page-load.
#
# Cache key is (path, mtime_ns, size). When a file is rewritten its
# mtime advances; on the next call we detect the mismatch and re-hash.
# Pure file-stat (~µs) replaces the read+hash (~ms-to-seconds) for
# unchanged files. Memory cost is trivial — one dict entry per
# replicable file (~30 entries even on the busiest install).
#
# Thread-safety note: dict ops are GIL-protected for this access
# pattern; worst case two concurrent requests both compute the same
# hash and the second wins. Harmless waste, no correctness issue.
#
# Bounded LRU eviction so a long-running master that churns through
# many file paths (test masters that swap library_roots, deletes +
# re-creates of confs) doesn't grow the dict without limit. Cap is
# generous enough to fit every replicable file on a typical install
# (~30 confs + ~tens of runtime assets) plus headroom.
import collections as _h_collections
_SHA256_CACHE_MAX = 1024
_sha256_cache: "_h_collections.OrderedDict" = _h_collections.OrderedDict()

def _sha256_cached(path: str, st_size: int, st_mtime_ns: int) -> str:
    """Return sha256 for `path`, using cached value when (size, mtime_ns)
    match the previous read. Caller passes pre-fetched stat fields so
    we don't double-stat."""
    key = (path, st_size, st_mtime_ns)
    cached = _sha256_cache.get(path)
    if cached is not None and cached[0] == key:
        # Mark as recently used for the LRU policy.
        _sha256_cache.move_to_end(path)
        return cached[1]
    with open(path, "rb") as f:
        sha = _h_hashlib.sha256(f.read()).hexdigest()
    _sha256_cache[path] = (key, sha)
    _sha256_cache.move_to_end(path)
    while len(_sha256_cache) > _SHA256_CACHE_MAX:
        _sha256_cache.popitem(last=False)
    return sha


@router.get("/confs", dependencies=[Depends(require_player_or_admin)])
def list_confs():
    """List every station config file in confs/ along with its size and
    SHA-256 hash. Players use this to decide what's changed since their
    last sync without downloading every file every time.

    Excludes main_config.json (player has its own) and any non-.json
    files. Available on all boxes — read-only listing of master state.
    """
    confs_dir = _confs_dir()
    files = []
    if not os.path.isdir(confs_dir):
        return {"files": [], "count": 0}
    for name in sorted(os.listdir(confs_dir)):
        if not _is_safe_confs_filename(name):
            continue
        full = os.path.join(confs_dir, name)
        try:
            st = os.stat(full)
            sha = _sha256_cached(full, st.st_size, st.st_mtime_ns)
        except OSError:
            continue
        files.append({
            "name": name,
            "size_bytes": st.st_size,
            "sha256": sha,
            "mtime": st.st_mtime,
        })
    return {"files": files, "count": len(files)}


# -----------------------------------------------------------------------
# Runtime assets (signoff.mp4, standby.png, off_air_pattern.mp4, brb.png,
# guide_images/*). Players need these to play sign-off transitions, render
# guide logos, etc. Listed + downloaded by the player's MasterSync
# alongside confs/ and the DB.
#
# Master-only concept on disk; we expose listing + per-file GET so a
# fresh player install can replicate them without an NFS mount.
# -----------------------------------------------------------------------

# Subset of top-level filenames in runtime/ that ARE replicable to
# players. Anything not in this set is implicitly excluded — keeps us
# from accidentally exposing the DB, the WAL, the PPV cache, backups,
# or HLS streams that don't apply to other players.
_RUNTIME_REPLICABLE_FILES = {
    "signoff.mp4",
    "standby.png",
    "brb.png",
    "off_air_pattern.mp4",
    "off_air.mp4",
}

# Subdirectories under runtime/ whose contents should ALL be replicated
# (any file inside, recursively): the user's own guide pictures and
# the guide's music. guide_images/ was logo_images/ until release
# review 2026-11-28; the master moves the old folder's contents at
# start (krevon/guide_bootstrap.py) and no longer lists it.
_RUNTIME_REPLICABLE_DIRS = {"guide_images", "guide_audio",
                            # Each channel's Station ID / Goodnight /
                            # Off-air / Stand-by (krevon/screens.py),
                            # release review 2026-11-28.
                            "screens"}

# The folder before the rename, and the five pictures Krevon shipped
# in it. A player deletes only these five from its own old copy —
# see _tidy_old_guide_pictures.
_OLD_RUNTIME_IMAGES_DIR = "logo_images"
_OLD_SHIPPED_PICTURES = ("city4.png", "gold4.png", "groove4.png",
                         "mountains4.png", "timeless4.png")

def _runtime_dir() -> str:
    return "runtime"

def _is_safe_runtime_path(rel_path: str) -> bool:
    """Reject path traversal + filenames that aren't on the allowlist.
    Accepts top-level filenames from _RUNTIME_REPLICABLE_FILES OR any
    file under one of _RUNTIME_REPLICABLE_DIRS."""
    # Only "/" separates folders here, and no part may be empty, hidden or
    # "..": Windows also takes "\\" and "C:" as path syntax, and
    # "screens/..\\sessions.json" got past a check that split on "/" only,
    # handing anyone on the network the sign-in sessions, password hashes
    # and secrets of a Windows server or TV (release review 2026-12-04).
    if not rel_path or any(c in rel_path for c in ("\\", ":", "\x00")):
        return False
    parts = rel_path.split("/")
    if any(not p or p.startswith(".") for p in parts):
        return False
    if rel_path in _RUNTIME_REPLICABLE_FILES:
        return True
    head = rel_path.split("/", 1)[0]
    return head in _RUNTIME_REPLICABLE_DIRS

@router.get("/runtime-assets")
def list_runtime_assets():
    """List replicable runtime files (top-level signoff/standby/brb/off_air
    + everything under guide_images/ and guide_audio/) with size + sha256 + mtime so the
    player's MasterSync can decide what to fetch.

    Same response shape as /system/confs so the player's per-category
    sync code reuses without branching.
    """
    base = _runtime_dir()
    out = []
    if not os.path.isdir(base):
        return {"files": [], "count": 0}

    candidates: list[str] = []
    for name in sorted(os.listdir(base)):
        full = os.path.join(base, name)
        if os.path.isfile(full) and name in _RUNTIME_REPLICABLE_FILES:
            candidates.append(name)
        elif os.path.isdir(full) and name in _RUNTIME_REPLICABLE_DIRS:
            for child in sorted(os.listdir(full)):
                child_full = os.path.join(full, child)
                if os.path.isfile(child_full) and not child.startswith("."):
                    candidates.append(f"{name}/{child}")

    for rel in candidates:
        full = os.path.join(base, rel)
        try:
            st = os.stat(full)
            sha = _sha256_cached(full, st.st_size, st.st_mtime_ns)
        except OSError:
            continue
        out.append({
            "name": rel,
            "size_bytes": st.st_size,
            "sha256": sha,
            "mtime": st.st_mtime,
        })
    return {"files": out, "count": len(out)}


@router.get("/runtime-assets/{filename:path}")
def get_runtime_asset(filename: str):
    """Stream a single replicable runtime file. Path-traversal validated
    via the same allowlist the listing uses — anything not on the
    safe-list 404s, even if it exists on disk."""
    if not _is_safe_runtime_path(filename):
        raise HTTPException(status_code=400, detail="invalid runtime path")
    base = os.path.realpath(_runtime_dir())
    full = os.path.realpath(os.path.join(base, filename))
    if os.path.commonpath([base, full]) != base:
        raise HTTPException(status_code=400, detail="invalid runtime path")
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail=f"not found: {filename}")
    return FileResponse(full, filename=os.path.basename(filename))


@router.get("/confs/{filename}", dependencies=[Depends(require_player_or_admin)])
def get_conf(filename: str):
    """Return the raw content of a single station config file.

    Path-traversal validated. Refuses to serve main_config.json.
    Available on all boxes (a player serving its own confs to another
    player would be weird but harmless).
    """
    if not _is_safe_confs_filename(filename):
        raise HTTPException(status_code=400, detail="invalid filename")
    full = os.path.join(_confs_dir(), filename)
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail=f"not found: {filename}")
    return FileResponse(full, media_type="application/json", filename=filename)


@router.get("/guide-config")
def get_guide_config():
    """The on-TV guide's look: colours, text sizes, messages, images.

    Open on purpose. The guide page runs in every TV's webview with no
    credential, and these are display settings, not secrets. It used to
    read /system/confs/guide.json — which is behind pairing since
    2026-11-28, so the guide fell back to its default (small) text on
    every TV the moment that landed. Serves this box's own guide.json
    (a player's is its synced copy, so the guide keeps its look when
    the master is unreachable).
    """
    full = os.path.join(_confs_dir(), "guide.json")
    if not os.path.isfile(full):
        raise HTTPException(status_code=404, detail="no guide config")
    return FileResponse(full, media_type="application/json")


# -----------------------------------------------------------------------
# DB dump — stream a fresh consistent snapshot of the master DB
#
# Uses sqlite3.Connection.backup() to write a clean copy to a temp file,
# then streams the temp file as the HTTP response. The BackgroundTask
# unlinks the temp file after the response is fully sent.
#
# Why not stream the live .db file directly? Same reason we use the
# backup API on the player side: the live file may be mid-write and a
# raw stream could capture a torn page. Backup API gives us a guaranteed
# consistent snapshot, then streaming a static file is safe.
# -----------------------------------------------------------------------


@router.get("/db/dump", dependencies=[Depends(require_player_or_admin)])
def dump_database(request: Request):
    """Stream a fresh consistent snapshot of the master DB to the caller.

    Rate-limited (reuses the checkpoint endpoint's 1/sec cap to avoid
    a malicious client triggering snapshot floods). Cleans up the temp
    file via BackgroundTask after response is sent.
    """
    client_ip = (request.client.host if request.client else "") or "unknown"
    _CHECKPOINT_LIMIT.check(client_ip)

    # Track this caller as a known player for post-restore auto-resync.
    # /system/db/dump is the canonical "I'm a player syncing from you"
    # request — every player hits it on every sync. See
    # krevon/player_registry.py for why we use IP rather than a real
    # identifier (no player-side change required, false positives are
    # benign).
    try:
        from krevon import player_registry
        player_registry.record_seen(client_ip)
    except Exception as e:
        # Registry is best-effort; never let a tracking failure break
        # the actual sync request.
        _log.warning("player_registry.record_seen failed: %s", e)

    db_path = _configured_db_path()
    if not os.path.exists(db_path):
        raise HTTPException(status_code=404, detail="database file does not exist")

    # A paired TV gets the SAME prepared snapshot the delta sync describes
    # (krevon/db_delta.py), not a private raw copy. A raw copy differs
    # from the next delta snapshot in every re-stamped bookkeeping column,
    # so the sync after any full download fetched about a third of the
    # file again (measured 2026-11-28: 256 MB of 698); starting from the
    # shared snapshot the next delta is the few pages that really changed.
    # It also saves copying the database once per TV. The cache owns the
    # file — nothing to delete here. An admin's manual download still
    # gets the raw copy below.
    try:
        from krevon import db_delta, player_pairing
        if player_pairing.player_from_request(request) is not None:
            snap = db_delta.snapshots.current(db_path)
            return FileResponse(
                str(snap["path"]),
                media_type="application/x-sqlite3",
                filename="krevon_fluid.db",
            )
    except Exception as e:  # noqa: BLE001
        _log.info("db dump: shared snapshot not used (%s) — sending a "
                  "one-off copy", e)

    # Create a temp file outside any volume mount so we don't pollute
    # runtime/. NamedTemporaryFile with delete=False because we need
    # the file to survive past this scope — BackgroundTask cleans it up.
    fd, tmp_path = _h_tempfile.mkstemp(suffix=".db", prefix="krevon-dump-")
    os.close(fd)

    try:
        src_conn = connect_db(db_path)
        try:
            dst_conn = connect_db(tmp_path)
            try:
                # Backup API copies pages safely while master may still
                # be reading/writing. Result: a consistent snapshot.
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
    except Exception:
        # If anything went wrong building the snapshot, clean up the
        # half-written temp file before propagating.
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise

    # Stream the snapshot. Background task unlinks it after the response
    # is fully sent (or on connection drop).
    # Wrap the FileResponse construction in try/except: if it raises (rare
    # — bad path, OOM during response build), the temp file leaks because
    # the BackgroundTask never runs. Without this guard, repeated
    # failures slowly fill /tmp with krevon-dump-*.db.
    try:
        return FileResponse(
            tmp_path,
            media_type="application/x-sqlite3",
            filename="krevon_fluid.db",
            background=BackgroundTask(_safe_unlink, tmp_path),
        )
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def _download_db_by_delta(master_url: str, dst: str, tmp: str) -> Optional[dict]:
    """Player side of the delta sync. Writes the master's current snapshot
    to ``tmp`` using blocks of the local ``dst`` where they are unchanged.
    Returns a small stats dict on success, or None to make the caller do a
    full download (no local database yet, an older master, most of the file
    changed, or anything going wrong). Never raises."""
    from krevon import db_delta, sync_progress
    try:
        if not os.path.isfile(dst):
            return None
        import time as _time
        t0 = _time.monotonic()
        sync_progress.report("snapshot")
        r = _sync_requests.get(f"{master_url}/system/db/manifest", timeout=180)
        if r.status_code == 401:
            # Not paired yet: the full download would be refused too (or,
            # through a Cloudflare Access tunnel, answered with Access's own
            # 403 page — 2026-11-30). The caller reports "pairing".
            return {"unpaired": True}
        if r.status_code != 200:
            return None            # 404: an older master without delta sync
        manifest = r.json()
        # Fold this box's own write-ahead log into its database file first,
        # as far as readers allow: blocks still sitting in the log would
        # just look "changed" and be fetched again (harmless, but wasteful).
        try:
            _c = _sync_sqlite.connect(dst, timeout=5)
            try:
                _c.execute("PRAGMA wal_checkpoint(PASSIVE)")
            finally:
                _c.close()
        except Exception:  # noqa: BLE001
            pass
        t1 = _time.monotonic()

        def fetch(indexes):
            resp = _sync_requests.post(
                f"{master_url}/system/db/blocks",
                json={"id": manifest["id"], "blocks": indexes},
                stream=True, timeout=120)
            if resp.status_code != 200:
                raise ValueError(f"block request returned HTTP {resp.status_code}")
            yield from resp.iter_content(chunk_size=1024 * 1024)

        # Only the changed pages, written straight into the live database
        # (krevon/db_pages.py, 2026-11-30): about 1 MB of disk writes per
        # sync instead of ~2 GB. None when this TV or the server can't: the
        # copy below, as before.
        from krevon import db_pages
        paged = db_pages.sync(dst, manifest, fetch, progress=sync_progress.report)
        if paged is not None:
            paged["seconds"]["snapshot_wait"] = round(t1 - t0, 1)
            return paged

        sync_progress.report("compare")
        total_blocks = len(db_delta._manifest_digests(manifest))
        need = db_delta.blocks_needed(dst, manifest)
        t2 = _time.monotonic()
        if total_blocks and len(need) / total_blocks > db_delta.FULL_DOWNLOAD_ABOVE:
            return None

        fetched = db_delta.assemble(
            dst, tmp, manifest, fetch, need=need,
            progress=lambda done, total: sync_progress.report("download", done, total))
        t3 = _time.monotonic()
        # Where the time went, so "sync is slow" can be answered from the
        # log: waiting for the master to prepare its snapshot (it copies
        # and hashes its database the first time any TV asks, then shares
        # that for ten minutes), comparing with the local file, and
        # fetching + assembling + checksumming.
        stats = {"fetched_bytes": fetched, "total_bytes": int(manifest["size"]),
                 "blocks_fetched": len(need), "blocks_total": total_blocks,
                 "seconds": {"snapshot_wait": round(t1 - t0, 1),
                             "compare": round(t2 - t1, 1),
                             "fetch_assemble": round(t3 - t2, 1)}}
        _log.info("database synced by delta: fetched %.1f MB of %.1f MB "
                  "(%d of %d blocks changed; %.0fs waiting for the server's "
                  "snapshot, %.0fs comparing, %.0fs fetching)", fetched / 1e6,
                  stats["total_bytes"] / 1e6, len(need), total_blocks,
                  t1 - t0, t2 - t1, t3 - t2)
        return stats
    except Exception as e:  # noqa: BLE001
        _log.info("delta sync not used (%s) — doing a full download", e)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None


@router.get("/db/manifest", dependencies=[Depends(require_player_or_admin)])
def db_manifest(request: Request, hash: str = "blake2b8"):
    """Delta sync, step 1: describe the current snapshot (size, checksum,
    per-block hashes) so a player can work out which blocks it lacks. The
    snapshot is shared by players that sync within a few minutes of each
    other. ``?hash=sha256t8`` selects the block hash the Mac player can
    compute (default blake2b8). See krevon/db_delta.py."""
    from krevon import db_delta
    client_ip = (request.client.host if request.client else "") or "unknown"
    # No per-second limiter here (unlike /db/dump): a new snapshot is taken
    # at most once per cache lifetime however often this is asked, and a
    # player that then needs the full download must not be refused it for
    # having just asked for the manifest.
    try:
        from krevon import player_registry
        player_registry.record_seen(client_ip)
    except Exception as e:  # noqa: BLE001
        _log.info("player_registry.record_seen failed: %s", e)
    db_path = _configured_db_path()
    if not os.path.exists(db_path):
        raise HTTPException(status_code=404, detail="database file does not exist")
    if hash not in db_delta.HASHES:
        raise HTTPException(status_code=400, detail=(
            f"unknown block hash; use one of {sorted(db_delta.HASHES)}"))
    snap = db_delta.snapshots.current(db_path)
    return db_delta.snapshots.manifest_for(snap, hash)


class _DbBlocksBody(BaseModel):
    id: str = Field(max_length=64)
    blocks: List[int] = Field(max_length=2_000_000)


@router.post("/db/blocks", dependencies=[Depends(require_player_or_admin)])
def db_blocks(body: _DbBlocksBody):
    """Delta sync, step 2: the requested blocks of that snapshot, in the
    order asked, as one stream. 410 once the snapshot has been dropped —
    the player then does a full download."""
    from krevon import db_delta
    # get() also forgets a snapshot whose file has vanished, so that case
    # is a clean 410 here rather than a 200 with an empty body.
    snap = db_delta.snapshots.get(body.id)
    if snap is None:
        raise HTTPException(status_code=410, detail="snapshot expired")
    manifest = snap["manifest"]
    size, bs = int(manifest["size"]), int(manifest["block_size"])
    count = (size + bs - 1) // bs
    if any(i < 0 or i >= count for i in body.blocks):
        raise HTTPException(status_code=400, detail="block index out of range")
    return StreamingResponse(
        db_delta.read_blocks(str(snap["path"]), list(body.blocks), bs, size),
        media_type="application/octet-stream")


def _safe_unlink(path: str) -> None:
    """Used as BackgroundTask cleanup; never raises so a unlink failure
    can't 500 the previously-streamed response."""
    try:
        os.remove(path)
    except OSError as e:
        _log.warning("db dump cleanup: failed to remove %s: %s", path, e)


# -----------------------------------------------------------------------
# Genres — confs/genres.json read/write
#
# Maps genre names → list of show tags + optional color. Used by:
#   - liquid_schedule slot resolver (master-side schedule generation)
#     to expand a genre tag into a randomly-picked show
#   - Players' guide channels for color rendering
#   - Krevon Studio for the genres admin UI
#
# GET is open to all roles (read-only). PUT requires master since it
# mutates shared state.
# -----------------------------------------------------------------------


@router.get("/genres")
def get_genres():
    """Return the current genres.json contents as a JSON object.
    Empty object if no genres are configured. Always reflects the
    in-memory cache, which is reloaded on every successful PUT."""
    from krevon.genres import GenreCatalog
    return {name: spec.to_dict() for name, spec in GenreCatalog.all().items()}


@router.put("/genres", dependencies=[Depends(require_admin)])
async def put_genres(request: Request):
    """Replace the contents of confs/genres.json with the request body.
    Body must be a JSON object matching the genres schema:
      { "<genre>": { "shows": [...], "color": "#RRGGBB" }, ... }
    Per-entry validation is permissive (bad entries logged + dropped);
    the saved file matches what the in-memory cache holds. Returns
    the resulting cache snapshot so the caller can confirm what
    actually landed.
    """
    from krevon.server.api.role_guard import require_master
    require_master()

    try:
        payload = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"invalid JSON body: {e}")

    from krevon.genres import GenreCatalog
    # Edits to the automatic genres (sitcoms, drama, scifi…) become the
    # show's genre override — otherwise the daily classification run
    # would quietly undo them.
    from krevon.genre_classify import catalog_edits_to_overrides, set_override
    picks = catalog_edits_to_overrides(payload) if isinstance(payload, dict) else {}
    try:
        result = GenreCatalog.replace_all(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if picks:
        for show, buckets in picks.items():
            set_override(show, buckets)
        result = {name: spec.to_dict() for name, spec in GenreCatalog.all().items()}
    return result


@router.get("/busy")
def system_busy() -> dict:
    """Deploy-safety interlock: is the master mid-work that a container
    rebuild would kill? Aggregates the in-memory rebuild/generate task
    maps, running transcode + ingest jobs, and an in-flight chapter
    pass. A deploy wrapper (or operator) polls this before
    `docker compose up -d --build`; the per-subsystem detail says WHAT
    to wait for. Read-only and unauthenticated by design — it leaks
    only busy booleans/counts (same posture as /system/clients).
    (2026-06-10 review: deploys were killing running jobs blind.)"""
    detail: dict = {}
    busy = False

    try:
        from krevon.server.api.build import (
            rebuild_tasks, rebuild_tasks_lock,
            generate_range_tasks, generate_range_tasks_lock,
        )
        with rebuild_tasks_lock:
            active = [t for t, v in rebuild_tasks.items()
                      if (v.get("status") or "") not in
                      ("done", "error", "failed")]
        with generate_range_tasks_lock:
            active_gen = [t for t, v in generate_range_tasks.items()
                          if (v.get("status") or "") not in
                          ("done", "error", "failed")]
        detail["rebuild_tasks_active"] = len(active)
        detail["generate_tasks_active"] = len(active_gen)
        busy = busy or bool(active) or bool(active_gen)
    except Exception:
        detail["rebuild_tasks_active"] = None

    try:
        from krevon.db_util import connect_db
        from krevon.library_io import LibraryIO
        with connect_db(LibraryIO().db_path) as cx:
            n_tc = cx.execute(
                "SELECT COUNT(*) FROM transcode_jobs "
                "WHERE state='running'").fetchone()[0]
            n_ing = cx.execute(
                "SELECT COUNT(*) FROM ingest_jobs "
                "WHERE state IN ('running','queued')").fetchone()[0]
        detail["transcode_running"] = n_tc
        detail["ingest_active"] = n_ing
        busy = busy or bool(n_tc) or bool(n_ing)
    except Exception:
        detail["transcode_running"] = None

    try:
        from krevon import chapter_progress
        snap = chapter_progress.get().snapshot()
        running = (snap.get("state") == "running")
        detail["chapter_pass_running"] = running
        busy = busy or running
    except Exception:
        detail["chapter_pass_running"] = None

    return {"busy": busy, "detail": detail}
