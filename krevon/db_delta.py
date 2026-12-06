"""Sync the database by downloading only the blocks that changed.

A player used to download the master's whole database every sync (hundreds
of MB every hour) to pick up a few kilobytes of real change. Now:

  1. The master takes a snapshot and publishes a MANIFEST: the snapshot's
     size, a SHA-256 of the whole file and a short hash of every 64 KiB
     block.
  2. The player hashes the database file it already has, block by block.
     Every block whose hash matches the manifest is copied locally; only
     the rest are fetched.
  3. The assembled file must match the manifest's SHA-256 exactly — so it
     is byte-for-byte the master's snapshot, however it was put together.
     If anything is off (a block fetch fails, the snapshot expired, the
     checksum differs) the player falls back to the full download.

Nothing here knows about tables or SQL: it is "rsync for one file", which
is why it cannot produce a wrong database — only a slower sync.

This module is the shared mechanics (hashing, planning, assembling) plus
the master's small snapshot cache. The HTTP routes are in
krevon/server/api/system_health.py.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
import sqlite3
import tempfile
import threading
import time
from typing import Callable, Dict, Iterable, Iterator, List, Optional

_log = logging.getLogger("Krevon.db_delta")

BLOCK_SIZE = 4096               # SQLite's page size: one changed row costs one
                                # page, not a 64 KiB neighbourhood (measured:
                                # 29 MB instead of 135 MB on a real library)
DIGEST_SIZE = 8                 # blake2b bytes per block; the whole-file
                                # SHA-256 is what guarantees correctness
SNAPSHOT_TTL_SECONDS = 600      # players syncing close together share one
MAX_SNAPSHOTS = 2
SNAPSHOT_PREFIX = "krevon-sync-"
# Left-over snapshot files are only swept once they are this old: anything
# newer may belong to ANOTHER server process that shares the temp folder
# (a second instance, or a test run — on 2026-11-28 the test suite, run
# inside the live server's container, swept the live server's snapshot
# every time and its TVs fell back to full downloads).
STALE_SNAPSHOT_SECONDS = 6 * 3600
# Above this share of changed blocks a delta saves little: just download.
FULL_DOWNLOAD_ABOVE = 0.85


# Per-block hash algorithms a manifest can use. "blake2b8" (default, what
# the Linux player asks for) is fastest in Python; "sha256t8" — the first 8
# bytes of SHA-256 — exists because the Mac player's standard crypto
# library has SHA-256 but no BLAKE2. Either only SELECTS blocks; the
# whole-file SHA-256 is what proves the result.
HASHES = {
    "blake2b8": lambda block: hashlib.blake2b(block, digest_size=DIGEST_SIZE).digest(),
    "sha256t8": lambda block: hashlib.sha256(block).digest()[:DIGEST_SIZE],
}
DEFAULT_HASH = "blake2b8"


def _block_digest(block: bytes, algo: str = DEFAULT_HASH) -> bytes:
    return HASHES[algo](block)


def hash_file(path: str, block_size: int = BLOCK_SIZE, algo: str = DEFAULT_HASH):
    """→ (size, sha256 hex, concatenated per-block digests)."""
    digest_of = HASHES[algo]
    sha = hashlib.sha256()
    digests = bytearray()
    size = 0
    with open(path, "rb") as f:
        while True:
            block = f.read(block_size)
            if not block:
                break
            size += len(block)
            sha.update(block)
            digests += digest_of(block)
    return size, sha.hexdigest(), bytes(digests)


def build_manifest(path: str, snapshot_id: str, block_size: int = BLOCK_SIZE,
                   algo: str = DEFAULT_HASH) -> Dict[str, object]:
    size, sha, digests = hash_file(path, block_size, algo)
    return {
        "id": snapshot_id,
        "size": size,
        "block_size": block_size,
        "digest_size": DIGEST_SIZE,
        "hash": algo,
        "sha256": sha,
        "hashes": base64.b64encode(digests).decode("ascii"),
    }


def _manifest_digests(manifest: Dict[str, object]) -> List[bytes]:
    raw = base64.b64decode(str(manifest["hashes"]))
    n = int(manifest.get("digest_size") or DIGEST_SIZE)
    if n != DIGEST_SIZE or len(raw) % n:
        raise ValueError("manifest hash list is malformed")
    return [raw[i:i + n] for i in range(0, len(raw), n)]


def blocks_needed(local_path: str, manifest: Dict[str, object]) -> List[int]:
    """Indexes of the snapshot's blocks the local file doesn't already
    have at the same position. A missing local file needs them all."""
    want = _manifest_digests(manifest)
    bs = int(manifest["block_size"])
    digest_of = HASHES[str(manifest.get("hash") or DEFAULT_HASH)]
    need: List[int] = []
    try:
        f = open(local_path, "rb")
    except OSError:
        return list(range(len(want)))
    with f:
        for i, digest in enumerate(want):
            block = f.read(bs)
            if not block or digest_of(block) != digest:
                need.append(i)
    return need


def assemble(local_path: str, dest_path: str, manifest: Dict[str, object],
             fetch: Callable[[List[int]], Iterable[bytes]],
             need: Optional[List[int]] = None,
             progress: Optional[Callable[[int, int], None]] = None) -> int:
    """Write the snapshot to ``dest_path`` from local blocks plus fetched
    ones, and verify it. ``fetch(indexes)`` yields the bytes of those
    blocks, in order, as one stream (any chunking). Returns the number of
    bytes fetched. Raises ValueError if the result is not the snapshot.
    ``need``: the blocks_needed() answer when the caller already has it
    (comparing reads the whole local file once more otherwise).
    ``progress(bytes_written, size)`` is called as the file is written."""
    want = _manifest_digests(manifest)
    bs = int(manifest["block_size"])
    size = int(manifest["size"])
    if need is None:
        need = blocks_needed(local_path, manifest)
    needed = set(need)
    digest_of = HASHES[str(manifest.get("hash") or DEFAULT_HASH)]

    stream: Iterator[bytes] = iter(fetch(need)) if need else iter(())
    pending = bytearray()

    def take(n: int) -> bytes:
        while len(pending) < n:
            try:
                pending.extend(next(stream))
            except StopIteration:
                break
        out = bytes(pending[:n])
        del pending[:n]
        return out

    fetched = 0
    sha = hashlib.sha256()
    local = open(local_path, "rb") if os.path.exists(local_path) else None
    try:
        with open(dest_path, "wb") as out:
            for i, digest in enumerate(want):
                length = min(bs, size - i * bs)
                if i in needed:
                    block = take(length)
                    fetched += len(block)
                else:
                    local.seek(i * bs)          # type: ignore[union-attr]
                    block = local.read(length)  # type: ignore[union-attr]
                if len(block) != length or digest_of(block) != digest:
                    raise ValueError(f"block {i} is not what the manifest says")
                sha.update(block)
                out.write(block)
                if progress is not None and i % 4096 == 0:
                    progress(i * bs, size)
    finally:
        if local is not None:
            local.close()
    if sha.hexdigest() != manifest["sha256"]:
        raise ValueError("assembled file does not match the snapshot checksum")
    return fetched


def read_blocks(path: str, indexes: List[int], block_size: int,
                size: int) -> Iterator[bytes]:
    """Master side: the requested blocks of a snapshot, in order."""
    count = (size + block_size - 1) // block_size
    with open(path, "rb") as f:
        for i in indexes:
            if not 0 <= i < count:
                raise ValueError(f"no block {i}")
            f.seek(i * block_size)
            yield f.read(min(block_size, size - i * block_size))


# ---------------------------------------------------------------------------
# Master: make unchanged rows produce unchanged bytes
# ---------------------------------------------------------------------------
# Two columns are re-stamped on rows that did not otherwise change: the
# library scanner refreshes library_entries.last_seen_at on every file each
# hourly scan, and catalog rows get a new updated_at whenever a catalog is
# rebuilt. Measured on a real library, that dirtied half the file's blocks
# in six hours while ~190 rows had really changed. Players never read
# either column (the scanner and catalog builds run on the master only), so
# the snapshot players sync from carries a constant there instead. The
# master's own database is not touched.
#
# The same goes for the other "when did the master last do X to this row"
# stamps below — metadata fetch times, verification fetch times, rotation
# play times — all written and read by master-only jobs.
#
# Each value is replaced by a constant cut to the SAME LENGTH as the value
# it replaces, so the row is overwritten in place and the page layout — and
# therefore every unchanged block — stays byte-identical between snapshots.
# NULLs stay NULL. last_seen_at gets a FAR-FUTURE constant on purpose:
# "older than this scan started" is how orphans are found, and a replica
# must never look like it is full of orphans.
_PAST = "2000-01-01 00:00:00.000000+00:00"
_FUTURE = "9999-12-31 00:00:00.000000+00:00"
BOOKKEEPING_COLUMNS = (
    ("library_entries", "last_seen_at", _FUTURE),
    ("catalog_entries", "updated_at", _PAST),
    ("catalog_entries", "metadata_fetched_at", _PAST),
    ("content_verify_seasons", "fetched_at", _PAST),
    ("station_rotation", "last_played_at", _PAST),
)


def normalize_bookkeeping(path: str) -> None:
    """Replace the re-stamped bookkeeping timestamps in a SNAPSHOT file
    (never the live database) with constants. Missing tables/columns are
    skipped; any error leaves a still-valid snapshot (a bigger delta)."""
    conn = sqlite3.connect(path)
    try:
        # Overwritten cells must leave zeros behind, not the old stamps,
        # or unchanged rows still give different bytes. Debian's SQLite
        # (the Docker image) has this on by default; python.org's (the
        # Mac and Windows server apps) does not (2026-11-30).
        conn.execute("PRAGMA secure_delete = ON")
        for table, column, constant in BOOKKEEPING_COLUMNS:
            try:
                conn.execute(
                    f'UPDATE "{table}" SET "{column}" = substr(?, 1, length("{column}")) '
                    f'WHERE typeof("{column}") = \'text\' '
                    f'AND length("{column}") BETWEEN 1 AND ? '
                    f'AND "{column}" IS NOT substr(?, 1, length("{column}"))',
                    (constant, len(constant), constant))
            except sqlite3.Error as e:
                _log.info("snapshot: %s.%s left as is (%s)", table, column, e)
        conn.commit()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except OSError:
            pass


def check_snapshot(path: str) -> str:
    """"ok", or what is wrong with a snapshot file: SQLite's integrity
    check, and the schedule table must be there (an empty database passes
    the check). Put in the manifest as "integrity": a TV that writes the
    changed pages into its own database (krevon/db_pages.py) relies on it
    instead of checking the whole file itself on every sync. Never
    raises."""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            result = (row[0] if row else "unknown") or "unknown"
            if result == "ok" and not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'liquid_blocks'").fetchone():
                result = "no schedule table"
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        result = f"could not be checked: {e}"
    if result == "no schedule table":
        _log.info("sync snapshot has no schedule table yet")
    elif result != "ok":
        _log.warning("sync snapshot is not sound (%s): TVs will check their own copy", result)
    return result


# ---------------------------------------------------------------------------
# Master: a small cache of recent snapshots
# ---------------------------------------------------------------------------

class SnapshotCache:
    """Snapshots are files in the system temp dir (never in runtime/). One
    is reused for SNAPSHOT_TTL_SECONDS so TVs that sync close together —
    they all sync hourly — share it and its manifest."""

    def __init__(self, ttl: float = SNAPSHOT_TTL_SECONDS, keep: int = MAX_SNAPSHOTS,
                 now: Callable[[], float] = time.time,
                 prepare: Optional[Callable[[str], None]] = None):
        self._ttl, self._keep, self._now = ttl, keep, now
        self._prepare = prepare          # run on each new snapshot file
        self._lock = threading.Lock()
        self._snaps: List[Dict[str, object]] = []    # newest last
        self._swept = False
        # Snapshots made at or before this time are not handed out again
        # (expire()); files already being downloaded stay until _prune.
        self._not_before = float("-inf")

    def _sweep_stale(self) -> None:
        """Remove snapshot files left by an earlier run of the server (a
        snapshot is as big as the database; a stopped server can't delete
        its own). Once per process, before the first snapshot is taken,
        and only files old enough that no running server can be using
        them (STALE_SNAPSHOT_SECONDS)."""
        if self._swept:
            return
        self._swept = True
        mine = {str(s["path"]) for s in self._snaps}
        tmp = tempfile.gettempdir()
        try:
            names = os.listdir(tmp)
        except OSError:
            return
        for name in names:
            if name.startswith(SNAPSHOT_PREFIX):
                full = os.path.join(tmp, name)
                if full not in mine and not any(full == m + sfx for m in mine for sfx in ("-wal", "-shm")):
                    try:
                        if time.time() - os.path.getmtime(full) < STALE_SNAPSHOT_SECONDS:
                            continue
                        os.remove(full)
                    except OSError:
                        pass

    def _drop(self, snap: Dict[str, object]) -> None:
        # With its -wal and -shm: checking a snapshot opens it, and SQLite
        # leaves those two beside it. Only the .db went, so a Windows server
        # left a pair in %TEMP% for every snapshot it made (2026-12-03).
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(str(snap["path"]) + suffix)
            except OSError:
                pass

    def _prune(self) -> None:
        now = self._now()
        live = []
        for s in self._snaps:
            if not os.path.isfile(str(s["path"])):
                # Deleted under us (a temp-folder cleaner, another
                # process): forget it, so the next TV gets a new snapshot
                # instead of a manifest for a file that is gone.
                _log.info("snapshot %s: its file is gone — dropped", s["id"])
                continue
            if now - float(s["made"]) > self._ttl * 2:   # grace for a download in flight
                self._drop(s)
            else:
                live.append(s)
        while len(live) > self._keep:
            self._drop(live.pop(0))
        self._snaps = live

    def current(self, db_path: str) -> Dict[str, object]:
        """A snapshot no older than the TTL (taking one if needed)."""
        with self._lock:
            self._sweep_stale()
            self._prune()
            now = self._now()
            if (self._snaps and now - float(self._snaps[-1]["made"]) <= self._ttl
                    and float(self._snaps[-1]["made"]) > self._not_before):
                return self._snaps[-1]
            snap_id = secrets.token_urlsafe(12)
            fd, path = tempfile.mkstemp(suffix=".db", prefix=SNAPSHOT_PREFIX)
            os.close(fd)
            try:
                src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                try:
                    dst = sqlite3.connect(path)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()
                if self._prepare is not None:
                    self._prepare(path)
                integrity = check_snapshot(path)
                manifest = build_manifest(path, snap_id)
                manifest["integrity"] = integrity
            except Exception:
                try:
                    os.remove(path)
                except OSError:
                    pass
                raise
            snap = {"id": snap_id, "path": path, "made": now, "manifest": manifest,
                    "manifests": {DEFAULT_HASH: manifest}, "integrity": integrity}
            self._snaps.append(snap)
            self._prune()
            return snap

    def manifest_for(self, snap: Dict[str, object], algo: str) -> Dict[str, object]:
        """The snapshot's manifest in the requested block-hash algorithm
        (built on first request, then kept with the snapshot)."""
        if algo not in HASHES:
            raise ValueError(f"unknown block hash {algo!r}")
        with self._lock:
            cache = snap.setdefault("manifests", {})   # type: ignore[assignment]
            if algo not in cache:                      # type: ignore[operator]
                built = build_manifest(str(snap["path"]), str(snap["id"]), algo=algo)
                if "integrity" in snap:
                    built["integrity"] = snap["integrity"]
                cache[algo] = built                    # type: ignore[index]
            return cache[algo]                         # type: ignore[index]

    def expire(self) -> None:
        """The database just changed in a way the TVs must see (a schedule
        change): the next TV to ask gets a new snapshot, not the one taken
        before the change. A TV's own hourly sync a minute before a rebuild
        made a snapshot that the "schedule changed" sync then handed out
        again, so the change reached the TV only at its next hourly sync
        (2026-12-02, Test TV on the Intel test server: a programme added
        for 10:30 arrived at 10:38). A download already under way keeps
        its snapshot."""
        with self._lock:
            self._not_before = self._now()

    def get(self, snapshot_id: str) -> Optional[Dict[str, object]]:
        with self._lock:
            self._prune()
            for s in self._snaps:
                if s["id"] == snapshot_id:
                    return s
        return None

    def clear(self) -> None:
        with self._lock:
            for s in self._snaps:
                self._drop(s)
            self._snaps = []


snapshots = SnapshotCache(prepare=normalize_bookkeeping)

import atexit as _atexit  # noqa: E402
_atexit.register(snapshots.clear)      # a clean stop leaves nothing behind
