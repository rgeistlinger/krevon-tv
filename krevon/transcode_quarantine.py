"""Transcode quarantine — manage the swap-in's quarantined originals.

When ``transcode_swap.swap_in_transcoded`` swaps a re-encoded file
into the library, the original is moved to
``<media_root>/.transcode_quarantine/YYYY-MM-DD/<basename>`` rather
than hard-deleted. This module provides:

  * ``scan(dry_run=True)`` — enumerate quarantined files with their
    sizes + ages. Used by both the admin UI's preview and the
    auto-sweep handler.

  * ``delete(*, names=None, older_than_days=None, dry_run=False)`` —
    delete one or more quarantined files. ``names`` is a list of
    quarantine-relative paths (``YYYY-MM-DD/foo.avi``); rejects any
    path that doesn't resolve cleanly underneath the quarantine root.
    ``older_than_days`` deletes everything whose quarantine date is
    >= N days old.

  * ``register_housekeeping_tasks`` — wires ``transcode_quarantine_sweep``
    into the housekeeping framework so files age out at 30 days
    without operator action. Called from headless_server.py's
    bootstrap, alongside the existing orphan-sequence registration.
"""

from __future__ import annotations

import datetime
import logging
import os
from typing import Any, Dict, List, Optional

_log = logging.getLogger("Krevon.transcode_quarantine")

# The media folder (/app/media in the Docker image); the swap module
# puts a file's quarantine beside it (media_path.media_folder_of).
_MEDIA_ROOT = None
_QUARANTINE_DIR_NAME = ".transcode_quarantine"
DEFAULT_RETENTION_DAYS = 30


def quarantine_root() -> str:
    from krevon.media_path import media_dir
    return os.path.join(_MEDIA_ROOT or media_dir(), _QUARANTINE_DIR_NAME)


def _key(folder: str) -> str:
    import hashlib
    return hashlib.sha1(os.path.realpath(folder).encode("utf-8")).hexdigest()[:8]


def quarantine_roots() -> List[tuple]:
    """[(prefix, quarantine folder)]: the media folder's, prefix "", then
    one for each library folder outside it ("@<key>/"). A swap puts a
    file's original beside its own library folder (media_folder_of), and
    on the Mac and Windows server apps a category can live anywhere
    (2026-12-01: only the media folder's was listed or swept there)."""
    first = quarantine_root()
    out = [("", first)]
    if _MEDIA_ROOT:
        return out
    try:
        from krevon.media_path import trash_folders
        folders = trash_folders()
    except Exception:  # noqa: BLE001
        folders = []
    seen = {os.path.realpath(first)}
    for folder in folders:
        q = os.path.join(folder, _QUARANTINE_DIR_NAME)
        if os.path.realpath(q) in seen:
            continue
        seen.add(os.path.realpath(q))
        out.append((f"@{_key(folder)}/", q))
    return out


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------


def scan(dry_run: bool = True) -> Dict[str, Any]:
    """Return the current state of the quarantine. dry_run is just an
    interface-compat parameter (mirrors the orphan-sweep shape) —
    scan is always read-only.

    Returns:
        {
            "total_files": int,
            "total_bytes": int,
            "oldest_age_days": int,        # 0 if empty
            "newest_age_days": int,        # 0 if empty
            "by_day": {
                "YYYY-MM-DD": {
                    "count": int,
                    "bytes": int,
                    "age_days": int,
                    "files": [
                        {"name": str, "rel": str, "size": int, "mtime_iso": str}
                    ],
                },
                ...
            },
        }
    """
    out: Dict[str, Any] = {
        "total_files": 0,
        "total_bytes": 0,
        "oldest_age_days": 0,
        "newest_age_days": 0,
        "by_day": {},
    }
    ages: List[int] = []
    for prefix, root in quarantine_roots():
        if os.path.isdir(root):
            _scan_one(root, prefix, out, ages)
    out["by_day"] = dict(sorted(out["by_day"].items()))
    if ages:
        out["oldest_age_days"] = max(ages)
        out["newest_age_days"] = min(ages)
    return out


def _scan_one(root: str, prefix: str, out: Dict[str, Any], ages: List[int]) -> None:
    today = datetime.date.today()
    for date_dir in sorted(os.listdir(root)):
        date_path = os.path.join(root, date_dir)
        if not os.path.isdir(date_path):
            continue
        # date_dir is YYYY-MM-DD. Compute age in days; skip dirs whose
        # name isn't parseable (operator placed a random folder there).
        try:
            d = datetime.date.fromisoformat(date_dir)
        except ValueError:
            continue
        age = (today - d).days
        ages.append(age)

        files: List[Dict[str, Any]] = []
        day_bytes = 0
        for name in sorted(os.listdir(date_path)):
            fp = os.path.join(date_path, name)
            if not os.path.isfile(fp):
                continue
            try:
                st = os.stat(fp)
            except OSError:
                continue
            files.append({
                "name": name,
                "rel": f"{prefix}{date_dir}/{name}",
                "folder": os.path.dirname(root),
                "size": int(st.st_size),
                "mtime_iso": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            })
            day_bytes += int(st.st_size)
        if not files:
            continue
        day = out["by_day"].setdefault(date_dir, {
            "count": 0, "bytes": 0, "age_days": age, "files": []})
        day["count"] += len(files)
        day["bytes"] += day_bytes
        day["files"] += files
        out["total_files"] += len(files)
        out["total_bytes"] += day_bytes


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


class QuarantinePathInvalid(Exception):
    pass


def _resolve_safe(rel: str) -> str:
    """Resolve `<quarantine_root>/<rel>` and verify the result really
    lives under the quarantine root. Defends against path-traversal
    payloads (``../etc/passwd``) — even though the endpoint is
    capability-gated, the file deletes are irreversible so we
    double-check at the function layer."""
    root, inside = None, rel
    for prefix, folder in quarantine_roots():
        if prefix and rel.startswith(prefix):
            root, inside = os.path.realpath(folder), rel[len(prefix):]
            break
    if root is None:
        if rel.startswith("@"):
            raise QuarantinePathInvalid(f"no such quarantine folder: {rel!r}")
        root = os.path.realpath(quarantine_root())
    target = os.path.realpath(os.path.join(root, inside))
    if not (target == root or target.startswith(root + os.sep)):
        raise QuarantinePathInvalid(f"path escapes quarantine root: {rel!r}")
    return target


def delete(
    *,
    names: Optional[List[str]] = None,
    older_than_days: Optional[int] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Delete quarantined files.

    Exactly one of ``names`` or ``older_than_days`` must be provided.
    ``names`` are quarantine-relative paths (``YYYY-MM-DD/foo.avi``).
    ``older_than_days`` deletes every file whose date-dir is N or more
    days old.

    Returns:
        {
            "deleted_count": int,
            "deleted_bytes": int,
            "deleted": [{"rel": str, "size": int}, ...],
            "skipped": [{"rel": str, "reason": str}, ...],
            "dry_run": bool,
        }
    """
    if (names is None) == (older_than_days is None):
        raise ValueError("specify exactly one of names= or older_than_days=")

    targets: List[str] = []
    if names is not None:
        targets = list(names)
    else:
        state = scan()
        cutoff = int(older_than_days) if older_than_days is not None else DEFAULT_RETENTION_DAYS
        for date_dir, info in state["by_day"].items():
            if info["age_days"] >= cutoff:
                for f in info["files"]:
                    targets.append(f["rel"])

    out: Dict[str, Any] = {
        "deleted_count": 0,
        "deleted_bytes": 0,
        "deleted": [],
        "skipped": [],
        "dry_run": bool(dry_run),
    }

    for rel in targets:
        try:
            target = _resolve_safe(rel)
        except QuarantinePathInvalid as e:
            out["skipped"].append({"rel": rel, "reason": f"path rejected: {e}"})
            continue
        if not os.path.isfile(target):
            out["skipped"].append({"rel": rel, "reason": "not found"})
            continue
        try:
            size = os.path.getsize(target)
        except OSError:
            size = 0
        if dry_run:
            out["deleted"].append({"rel": rel, "size": size})
            out["deleted_count"] += 1
            out["deleted_bytes"] += size
            continue
        try:
            os.remove(target)
        except OSError as e:
            out["skipped"].append({"rel": rel, "reason": f"unlink failed: {e}"})
            continue
        out["deleted"].append({"rel": rel, "size": size})
        out["deleted_count"] += 1
        out["deleted_bytes"] += size

    if not dry_run:
        # Clean up any now-empty date directories so the tree stays
        # tidy and `scan()` doesn't show empty days.
        for _prefix, root in quarantine_roots():
            if not os.path.isdir(root):
                continue
            for date_dir in os.listdir(root):
                date_path = os.path.join(root, date_dir)
                try:
                    if os.path.isdir(date_path) and not os.listdir(date_path):
                        os.rmdir(date_path)
                except OSError:
                    pass

    return out


# ---------------------------------------------------------------------------
# Housekeeping framework registration
# ---------------------------------------------------------------------------


def _sweep_handler() -> Dict[str, Any]:
    """Daily-cron entry point. Deletes anything older than the default
    retention. Returns a compact summary the agent records as
    last_run_log."""
    result = delete(older_than_days=DEFAULT_RETENTION_DAYS, dry_run=False)
    return {
        "retention_days": DEFAULT_RETENTION_DAYS,
        "deleted_count": result["deleted_count"],
        "deleted_bytes": result["deleted_bytes"],
        "skipped_count": len(result["skipped"]),
    }


def register_housekeeping_tasks() -> None:
    """Register transcode_quarantine_sweep with the housekeeping
    framework and persist its default schedule. Called from
    headless_server.py's bootstrap, alongside the existing
    sequence-housekeeping registration. Idempotent.
    """
    from krevon import housekeeping_io, housekeeping_registry
    housekeeping_registry.register(
        "transcode_quarantine_sweep", _sweep_handler,
    )
    housekeeping_io.upsert_task(
        "transcode_quarantine_sweep",
        schedule_kind="daily_at",
        schedule_value="03:15",
        enabled=True,
    )
