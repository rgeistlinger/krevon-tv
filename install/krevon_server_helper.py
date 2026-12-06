"""What ./krevon-server needs to do INSIDE the server's container.

The script on the host pipes this file into the container's Python
(``docker exec -i <container> python3 - <command>``), so the copy that
runs is always the one beside the script, whatever version of Krevon the
image holds. That matters during an update that is being undone: the
image is the previous version's, the helper is still the one that
started the update.

So this file stands alone: standard library only, and from Krevon itself
only the two things that have to be Krevon's own — taking a backup
(``krevon.backup_manager.create_backup``, SQLite's online backup, the
same call the Backups page makes) and the schema number this code
understands (``krevon.db_schema.SCHEMA_VERSION``).

Commands, each printing ``key=value`` lines the script reads:

  info      what the container can see: versions, the database's schema
            number, the newest backup, the media folder, whether the
            data folders are writable, the clock. Changes nothing.
  probe     ask the running server for /system/health and /version.
  backup    take a database snapshot now.
  restore   put back the database from before an update. Only with the
            server stopped; the newer database is moved aside, never
            deleted. Does nothing when this code can open the database
            as it is.

Paths are relative to the working directory, /app in the container —
the same assumption the server makes.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.request

RUNTIME = "runtime"
CONFS = "confs"
LOGOS = "logos"
MEDIA = "media"
MAIN_CONFIG = os.path.join(CONFS, "main_config.json")
DEFAULT_DB = os.path.join(RUNTIME, "krevon_fluid.db")
BACKUP_DIR = os.path.join(RUNTIME, "backups")
VERSION_MARKER = os.path.join(RUNTIME, "last_version.json")

BACKUP_PREFIX = "krevon_fluid_"
BACKUP_EXT = ".db"
STAMP = "%Y%m%d_%H%M%S"

# The same lists the scanner uses (docs/first-channel.md, "File types
# the scanner picks up"); here only to say "this folder has media in it".
MEDIA_EXTENSIONS = frozenset((
    ".mp4", ".m4v", ".mkv", ".mov", ".avi", ".webm", ".wmv", ".flv",
    ".3gp", ".mpg", ".mpeg", ".ts",
    ".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac",
))
SKIPPED_FOLDERS = frozenset(("@eaDir", "@Recycle", ".Trash", "lost+found",
                             "$RECYCLE.BIN", "#recycle"))


def _out(key, value):
    """One ``key=value`` line. Newlines never reach the script."""
    text = "" if value is None else str(value)
    print("%s=%s" % (key, text.replace("\r", " ").replace("\n", " ")))


# ---------------------------------------------------------------------------
# Reading, never changing
# ---------------------------------------------------------------------------

def main_config(path=MAIN_CONFIG):
    """The parsed main_config.json, {} when there is none, None when it
    is there but can't be read as a JSON object."""
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def db_path(config=None):
    config = main_config() if config is None else config
    value = (config or {}).get("db_path")
    return value if isinstance(value, str) and value.strip() else DEFAULT_DB


def served_port(config=None):
    config = main_config() if config is None else config
    try:
        port = int((config or {}).get("server_port"))
    except (TypeError, ValueError):
        return 7979
    return port if 0 < port < 65536 else 7979


def schema_of(path, at_rest=False):
    """The schema number stamped in a database file (SQLite's
    user_version; 0 = never stamped), or None when there is no file or it
    can't be read. Read-only. ``at_rest`` is for a file nothing is
    writing — a snapshot — and leaves no -wal/-shm files beside it."""
    if not path or not os.path.isfile(path):
        return None
    uri = "file:%s?mode=ro" % urllib.request.pathname2url(os.path.abspath(path))
    if at_rest:
        uri += "&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30.0)
        try:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None


def code_schema():
    """The schema number this image's code understands, None for a
    Krevon from before databases were stamped."""
    try:
        from krevon import db_schema
        return int(db_schema.SCHEMA_VERSION)
    except Exception:  # noqa: BLE001 — an old or broken image still gets a report
        return None


def code_version():
    try:
        from krevon import __version__
        return str(__version__)
    except Exception:  # noqa: BLE001
        return None


def backup_time(name):
    """When a snapshot was taken, from its file name
    (krevon_fluid_<date>_<time>[_<label>].db), or None."""
    if not (name.startswith(BACKUP_PREFIX) and name.endswith(BACKUP_EXT)):
        return None
    stamp = name[len(BACKUP_PREFIX):-len(BACKUP_EXT)][:15]
    try:
        return _dt.datetime.strptime(stamp, STAMP)
    except ValueError:
        return None


def backups(backup_dir=BACKUP_DIR):
    """Snapshot files, newest first, as (name, time)."""
    found = []
    try:
        names = os.listdir(backup_dir)
    except OSError:
        return found
    for name in names:
        when = backup_time(name)
        if when is not None:
            found.append((name, when))
    found.sort(key=lambda item: item[0], reverse=True)
    return found


def count_media(root=MEDIA, cap=5000):
    """(how many media files, whether the count stopped at the cap, the
    top-level folder names). Reads names only."""
    count = 0
    top = []
    try:
        top = sorted(
            entry.name for entry in os.scandir(root)
            if entry.is_dir() and entry.name not in SKIPPED_FOLDERS
            and not entry.name.startswith("."))
    except OSError:
        return 0, False, []
    for folder, subfolders, files in os.walk(root):
        subfolders[:] = [d for d in subfolders
                         if d not in SKIPPED_FOLDERS and not d.startswith(".")]
        for name in files:
            if os.path.splitext(name)[1].lower() in MEDIA_EXTENSIONS:
                count += 1
                if count >= cap:
                    return count, True, top
    return count, False, top


def _get(url, timeout=10.0):
    """(status, parsed JSON or None). Status None = nothing answered."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read()
    except Exception:  # noqa: BLE001 — refused, timed out, reset: all "no answer"
        return None, None
    try:
        return status, json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return status, None


def cmd_probe(args):
    port = served_port()
    base = "http://127.0.0.1:%d" % port
    status, body = _get(base + "/system/health", timeout=args.timeout)
    _out("port", port)
    _out("health", status if status is not None else "none")
    # A database from a newer Krevon: the server stays up only to say so
    # (krevon/db_schema.py, serve_refusal) and answers 503 everywhere.
    refused = (status == 503 and isinstance(body, dict)
               and body.get("error") == "database_newer_than_server")
    _out("refused", 1 if refused else 0)
    status, body = _get(base + "/version", timeout=args.timeout)
    if status == 200 and isinstance(body, dict):
        _out("server_version", body.get("version"))
        _out("server_build", body.get("build"))
    if args.quick:
        # Asked every two seconds while the script waits for a start:
        # two lines in the server's log per round are enough.
        return 0
    status, body = _get(base + "/system/busy", timeout=args.timeout)
    if status == 200 and isinstance(body, dict):
        _out("busy", 1 if body.get("busy") else 0)
        detail = body.get("detail") if isinstance(body.get("detail"), dict) else {}
        _out("busy_detail", ", ".join(
            "%s=%s" % (k, v) for k, v in sorted(detail.items()) if v))
    status, body = _get(base + "/system/setup/status", timeout=args.timeout)
    if status == 200 and isinstance(body, dict):
        _out("setup_required", 1 if body.get("setup_required") else 0)
    return 0


def nightly_backup_hour(config):
    """The hour the server takes its nightly backup (backup_auto_hour,
    default 3), or None when the nightly backup is switched off."""
    try:
        hour = int((config or {}).get("backup_auto_hour", 3))
    except (TypeError, ValueError):
        hour = 3
    return hour if 0 <= hour <= 23 else None


def backup_due(hour, now=None, started=None):
    """Should a nightly backup exist by now? The server takes one when it
    starts after that day's hour, and every night at the hour. So none is
    due yet only while the server has been running since a time after the
    last such hour and that hour has not come round again: a server set up
    at 00:10 has its first backup at 03:00, not before (2026-11-29: the
    install test, run just after midnight, was told a backup was missing)."""
    if hour is None:
        return False
    now = now or _dt.datetime.now()
    if started is None:
        try:
            started = _dt.datetime.fromtimestamp(os.stat("/proc/1").st_mtime)
        except OSError:
            return True
    last_hour = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if last_hour > now:
        last_hour -= _dt.timedelta(days=1)
    return started <= last_hour or now.hour >= hour


def cmd_info(args):
    config = main_config()
    _out("uid", os.getuid())
    _out("gid", os.getgid())
    _out("version", code_version())
    _out("code_schema", code_schema())
    _out("build", os.environ.get("KREVON_BUILD") or "unknown")
    _out("config_readable", 0 if config is None else 1)
    _out("configured", 1 if (config or {}).get("setup_complete") else 0)
    _out("port", served_port(config))

    path = db_path(config)
    _out("db_path", path)
    _out("db_exists", 1 if os.path.isfile(path) else 0)
    found = schema_of(path)
    _out("db_schema", "" if found is None else found)
    try:
        _out("db_bytes", os.path.getsize(path))
    except OSError:
        _out("db_bytes", "")
    understood = code_schema()
    _out("db_refused", 1 if (found is not None and understood is not None
                             and found > understood) else 0)

    snapshots = backups()
    _out("backups", len(snapshots))
    if snapshots:
        _out("last_backup", snapshots[0][0])
        _out("last_backup_time", snapshots[0][1].isoformat(sep=" "))
    hour = nightly_backup_hour(config)
    _out("backup_hour", "" if hour is None else hour)
    _out("backup_due", 1 if backup_due(hour) else 0)

    _out("media_exists", 1 if os.path.isdir(MEDIA) else 0)
    _out("media_readable", 1 if os.access(MEDIA, os.R_OK | os.X_OK) else 0)
    if not args.no_media:
        count, capped, top = count_media(MEDIA, cap=args.media_cap)
        _out("media_files", count)
        _out("media_capped", 1 if capped else 0)
        _out("media_folders", ", ".join(top[:12]))

    # os.access answers for the user the server runs as and creates
    # nothing: this command must not change the folders it reports on.
    for label, folder in (("confs", CONFS), ("runtime", RUNTIME), ("logos", LOGOS)):
        _out("write_" + label, 1 if os.access(folder, os.W_OK | os.X_OK) else 0)

    _out("tz", os.environ.get("TZ") or "")
    _out("utc_offset", time.strftime("%z"))
    return 0


# ---------------------------------------------------------------------------
# Backup: the server's own
# ---------------------------------------------------------------------------

def cmd_backup(args):
    config = main_config() or {}
    path = db_path(config)
    if not os.path.isfile(path):
        _out("error", "no database yet (%s): nothing to back up" % path)
        return 3
    try:
        keep = max(0, int(config.get("backup_retention_count", 5)))
    except (TypeError, ValueError):
        keep = 5
    try:
        from krevon.backup_manager import create_backup
        entry = create_backup(label=args.label or None, pinned=args.pinned,
                              is_auto=args.auto, db_path=path,
                              retention_count=keep)
    except Exception as e:  # noqa: BLE001 — the script reports it
        _out("error", "%s: %s" % (type(e).__name__, e))
        return 1
    _out("backup", entry.filename)
    _out("bytes", entry.size_bytes)
    _out("backups", len(backups()))
    return 0


# ---------------------------------------------------------------------------
# Restore: back to the database from before an update
# ---------------------------------------------------------------------------

def usable_snapshots(understood, backup_dir=BACKUP_DIR):
    """Snapshots this code can open, newest first, as (name, time,
    schema number). Anything the newer version saved after it changed the
    database carries the newer number and is left out."""
    usable = []
    for name, when in backups(backup_dir):
        found = schema_of(os.path.join(backup_dir, name), at_rest=True)
        if found is not None and found <= understood:
            usable.append((name, when, found))
    return usable


def choose_snapshot(understood, started, backup_dir=BACKUP_DIR, allow_older=False):
    """The snapshot to go back to, or None.

    The newest one this code can open — but only one taken since the
    update began (``started``, a datetime in the server's local time, a
    minute of slack for clocks): that is the database as the old version
    left it, either the snapshot the script took before it changed
    anything or the "preUpgrade" one the new version took at its first
    start. An older one (last night's) would silently throw a day away,
    so it is only used when the caller says so."""
    usable = usable_snapshots(understood, backup_dir)
    if not usable:
        return None
    if allow_older or started is None:
        return usable[0]
    earliest = started - _dt.timedelta(seconds=60)
    recent = [item for item in usable if item[1] >= earliest]
    return recent[0] if recent else None


def restore(*, understood, started, old_version=None, allow_older=False,
            database=None, backup_dir=BACKUP_DIR, marker=VERSION_MARKER,
            now=None):
    """Put the pre-update database back when this code can't open the
    one that is there. Returns a dict describing what was done.

    Only ever called with the server stopped: files are moved, and a
    process with the database open would keep writing to the moved one.

    Nothing is deleted. The newer database, with its -wal and -shm, goes
    into runtime/newer-database-<time>/ so that installing the newer
    version again and moving it back loses nothing."""
    database = database or db_path()
    found = schema_of(database)
    result = {"db_schema": found, "code_schema": understood}
    if found is None or understood is None or found <= understood:
        result["action"] = "not-needed"
        return result

    chosen = choose_snapshot(understood, started, backup_dir, allow_older)
    if chosen is None:
        older = usable_snapshots(understood, backup_dir)
        result["action"] = "no-snapshot"
        if older:
            result["older_snapshot"] = older[0][0]
        return result
    name, when, stamp = chosen
    source = os.path.join(backup_dir, name)

    now = now or _dt.datetime.now()
    aside = os.path.join(os.path.dirname(database) or ".",
                         "newer-database-" + now.strftime(STAMP))
    os.makedirs(aside, exist_ok=False)
    # Copy first, into a temporary name beside the database: if the disk
    # is full the old database has not been touched yet.
    incoming = database + ".restoring"
    shutil.copyfile(source, incoming)
    with open(incoming, "rb") as f:
        os.fsync(f.fileno())
    if schema_of(incoming, at_rest=True) != stamp:
        os.remove(incoming)
        os.rmdir(aside)
        raise RuntimeError("the copy of %s does not read back correctly" % name)
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(database + suffix):
            os.replace(database + suffix,
                       os.path.join(aside, os.path.basename(database) + suffix))
    os.replace(incoming, database)

    # The version marker says the NEWER version ran last. Left like that,
    # the old version would start by taking a "preUpgrade" snapshot of
    # the database it has just been given back.
    if old_version:
        try:
            if os.path.exists(marker):
                shutil.copyfile(marker, os.path.join(aside, os.path.basename(marker)))
            tmp = marker + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": old_version}, f)
            os.replace(tmp, marker)
        except OSError as e:
            result["marker_error"] = str(e)

    result.update(action="restored", snapshot=name,
                  snapshot_time=when.isoformat(sep=" "),
                  snapshot_schema=stamp, aside=aside)
    return result


def cmd_restore(args):
    understood = code_schema()
    started = None
    if args.started:
        # The script passes seconds since 1970; snapshot names carry the
        # server's local time, and so does fromtimestamp() in here.
        started = _dt.datetime.fromtimestamp(float(args.started))
    try:
        result = restore(understood=understood, started=started,
                         old_version=args.old_version or code_version(),
                         allow_older=args.allow_older)
    except Exception as e:  # noqa: BLE001
        _out("error", "%s: %s" % (type(e).__name__, e))
        return 1
    for key in sorted(result):
        _out(key, result[key])
    return 0 if result["action"] in ("not-needed", "restored") else 4


def build_parser():
    parser = argparse.ArgumentParser(prog="krevon_server_helper")
    commands = parser.add_subparsers(dest="command", required=True)

    info = commands.add_parser("info")
    info.add_argument("--no-media", action="store_true")
    info.add_argument("--media-cap", type=int, default=5000)
    info.set_defaults(run=cmd_info)

    probe = commands.add_parser("probe")
    probe.add_argument("--timeout", type=float, default=10.0)
    probe.add_argument("--quick", action="store_true")
    probe.set_defaults(run=cmd_probe)

    backup = commands.add_parser("backup")
    backup.add_argument("--label", default="")
    backup.add_argument("--auto", action="store_true")
    backup.add_argument("--pinned", action="store_true")
    backup.set_defaults(run=cmd_backup)

    undo = commands.add_parser("restore")
    undo.add_argument("--started", default="")
    undo.add_argument("--old-version", default="")
    undo.add_argument("--allow-older", action="store_true")
    undo.set_defaults(run=cmd_restore)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
