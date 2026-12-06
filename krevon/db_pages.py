"""A delta sync writes only the pages that changed into the TV's database
(2026-11-30).

The delta sync (krevon/db_delta.py) downloads only the blocks that changed
— about 0.4 MB of a 698 MB database in an hour on a real library. But it
then wrote the whole database twice more: the downloaded blocks and the
unchanged ones into a new 698 MB file, and that file into the live
database with SQLite's backup (every page through the write-ahead log,
then again into the file): about 2 GB of disk writes per TV per hour to
apply 0.4 MB (owner, 2026-11-30: "yes take it on").

Here the changed pages go straight into the live database, in one
transaction, through SQLite's own page layer (the sqlite_dbpage table):
the TV keeps playing and reading throughout and sees the old guide or the
new one, never a mix. That is the method SQLite's own sqlite3_rsync uses.

Python's SQLite on Linux Mint, Windows and macOS is built without
sqlite_dbpage, so this uses the sqlean.py package (its own SQLite, built
with it; install/requirements.txt). Without it, or if anything here fails,
the sync falls back to the full copy (db_delta.assemble + backup) — slower,
never wrong.

Why the result is right: before anything is written, the database as it
would be after the change — this TV's pages with the downloaded ones in
place — must match the server's SHA-256 of its snapshot exactly. That is
checked inside the same write transaction that then writes the pages, so
nothing can change in between. The server checks its snapshot's
integrity once when it takes it (manifest "integrity"); a TV used to run
the same check on every sync over the whole downloaded file.

Two copies of SQLite must never have the same database open in one
process (on Linux, closing a file in one drops the other's locks — the
"multiple copies of SQLite" corruption in sqlite.org/howtocorrupt.html).
The API server has the database open with Python's own SQLite, so the
page work runs in a small process of its own (``run``).
"""
from __future__ import annotations

import hashlib
import importlib.util
import logging
import multiprocessing
import os
import time
from typing import Dict, Iterable, List, Optional

_log = logging.getLogger("Krevon.db_pages")

PATCH_SUFFIX = ".pages"         # the downloaded pages, next to the database
_MIN_SQLITE = (3, 47)           # INSERT into sqlite_dbpage (grow / shrink)
FIRST_SYNC_BELOW = 0.5          # a database under half the snapshot's size:
                                # a new TV's, nothing to reuse

_DIGESTS = {
    "blake2b8": lambda b: hashlib.blake2b(b, digest_size=8).digest(),
    "sha256t8": lambda b: hashlib.sha256(b).digest()[:8],
}


def installed() -> bool:
    """Whether sqlean.py is there (checked without loading it: it is only
    ever loaded in the page process)."""
    try:
        return importlib.util.find_spec("sqlean") is not None
    except (ImportError, ValueError):
        return False


# ---------------------------------------------------------------------------
# In the page process
# ---------------------------------------------------------------------------

def _open(path: str):
    import sqlean
    version = tuple(int(x) for x in sqlean.sqlite_version.split(".")[:2])
    if version < _MIN_SQLITE:
        raise RuntimeError(f"sqlean's SQLite {sqlean.sqlite_version} is too old")
    if not os.path.isfile(path):
        raise RuntimeError(f"{path} does not exist")
    conn = sqlean.connect(path, timeout=30, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _local_pages(conn) -> Iterable[bytes]:
    """The database's pages as SQLite sees them (the write-ahead log
    included), in order."""
    expect = 1
    for pgno, data in conn.execute("SELECT pgno, data FROM sqlite_dbpage"):
        if pgno != expect:
            raise RuntimeError(f"page {pgno} came where page {expect} was expected")
        expect += 1
        yield data


def compare(db_path: str, digests: bytes, algo: str, block_size: int) -> Dict[str, object]:
    """Which of the snapshot's pages this database does not already have
    (0-based, as db_delta numbers blocks). ``digests``: the manifest's
    per-block digests, concatenated."""
    digest_of = _DIGESTS[algo]
    n = len(digests) // 8
    conn = _open(db_path)
    try:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        if page_size != block_size:
            return {"error": f"page size {page_size}, the server's is {block_size}"}
        need: List[int] = []
        have = 0
        conn.execute("BEGIN")
        try:
            for i, page in enumerate(_local_pages(conn)):
                have = i + 1
                if i < n and digest_of(page) != digests[i * 8:(i + 1) * 8]:
                    need.append(i)
        except Exception as e:  # noqa: BLE001
            # Say whether this database itself is damaged (a new Windows
            # TV's first sync, 2026-11-30, said only "malformed").
            return {"error": f"{type(e).__name__}: {e} (this database's "
                             f"quick_check: {_quick_check(db_path)})"}
        finally:
            try:
                conn.execute("COMMIT")
            except Exception:  # noqa: BLE001
                pass
        need.extend(range(have, n))
        return {"need": need, "local_pages": have}
    finally:
        conn.close()


def _quick_check(db_path: str) -> str:
    try:
        conn = _open(db_path)
        try:
            rows = conn.execute("PRAGMA quick_check(3)").fetchall()
            return "; ".join(str(r[0]) for r in rows) or "no answer"
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        return f"could not run ({e})"


def _patch_pages(patch_path: str, need: List[int], block_size: int) -> Iterable[bytes]:
    with open(patch_path, "rb") as f:
        for _ in need:
            page = f.read(block_size)
            if len(page) != block_size:
                raise RuntimeError("the downloaded pages file is short")
            yield page


def apply(db_path: str, patch_path: str, need: List[int], size: int,
          sha256: str, digests: bytes, algo: str, block_size: int) -> Dict[str, object]:
    """Write the downloaded pages into the live database, in one
    transaction, if — and only if — the result is the server's snapshot."""
    t0 = time.monotonic()
    digest_of = _DIGESTS[algo]
    if size % block_size:
        return {"error": "the snapshot is not a whole number of pages"}
    n = size // block_size
    if len(digests) != n * 8:
        return {"error": "the manifest's page list does not match its size"}
    wanted = set(need)
    conn = _open(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")        # no other writer from here on
        committed = False
        try:
            # 1. The database as it would be, checked against the server's
            #    checksum before anything is written.
            sha = hashlib.sha256()
            local = iter(_local_pages(conn))
            patch = iter(_patch_pages(patch_path, need, block_size))
            have = 0
            header = None
            for i in range(n):
                mine = next(local, None)
                if mine is not None:
                    have += 1
                    if i == 0:
                        header = mine[:100]
                if i in wanted:
                    page = next(patch)
                elif mine is None:
                    return {"error": f"page {i + 1} is neither here nor downloaded"}
                else:
                    page = mine
                if digest_of(page) != digests[i * 8:(i + 1) * 8]:
                    return {"error": f"page {i + 1} changed since the comparison"}
                sha.update(page)
            for _ in local:
                have += 1
            if sha.hexdigest() != sha256:
                return {"error": "the result would not match the server's checksum"}
            if header is None:
                return {"error": "this database has no first page"}

            # 2. Write the pages. Bytes 18-19 of the first page say whether
            #    the file uses a write-ahead log; they stay as this
            #    database has them (the TV's readers have it open that way).
            for i, page in zip(need, _patch_pages(patch_path, need, block_size)):
                if i == 0 and page[18:20] != header[18:20]:
                    page = page[:18] + header[18:20] + page[20:]
                conn.execute("INSERT INTO sqlite_dbpage(pgno, data) VALUES (?, ?)",
                             (i + 1, page))
            if have > n:
                # A NULL page as the last write before COMMIT cuts the file
                # there (SQLite 3.47+).
                conn.execute("INSERT INTO sqlite_dbpage(pgno, data) VALUES (?, NULL)",
                             (n + 1,))
            conn.execute("COMMIT")
            committed = True
        finally:
            if not committed:
                try:
                    conn.execute("ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
        # Fold the few changed pages into the file now (readers allowing).
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        except Exception:  # noqa: BLE001
            pass
        return {"written_pages": len(need), "pages": n, "was_pages": have,
                "seconds": round(time.monotonic() - t0, 1)}
    finally:
        conn.close()


_JOBS = {"compare": compare, "apply": apply}


def _child(conn, name: str, args: tuple) -> None:
    try:
        result = _JOBS[name](*args)
    except BaseException as e:  # noqa: BLE001 — reported to the parent
        result = {"error": f"{type(e).__name__}: {e}"}
    try:
        conn.send(result)
    finally:
        conn.close()


def _run_frozen(name: str, args: tuple, timeout: float) -> Dict[str, object]:
    """The packaged Windows player: a process of the same program, as its
    API server is (freeze_support in krevon_player_qt.py runs the job)."""
    ctx = multiprocessing.get_context("spawn")
    receive, send = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_child, args=(send, name, args),
                       name=f"krevon-db-pages-{name}")
    proc.start()
    send.close()
    try:
        if not receive.poll(timeout):
            proc.kill()
            return {"error": f"the page process took longer than {timeout:.0f} s"}
        return receive.recv()
    except (EOFError, OSError) as e:
        return {"error": f"the page process stopped (exit {proc.exitcode}): {e}"}
    finally:
        receive.close()
        proc.join(10)


def _run_python(name: str, args: tuple, timeout: float) -> Dict[str, object]:
    """From source (the Linux player): ``python -m krevon.db_pages``, a
    small process that loads nothing of the player (a multiprocessing
    spawn would load the player's main file, Qt's web engine and all)."""
    import pickle
    import subprocess
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        done = subprocess.run([sys.executable, "-m", "krevon.db_pages"],
                              input=pickle.dumps((name, args)), capture_output=True,
                              env=env, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return {"error": f"the page process took longer than {timeout:.0f} s"}
    try:
        return pickle.loads(done.stdout)
    except Exception:  # noqa: BLE001
        why = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        return {"error": f"the page process stopped (exit {done.returncode}): "
                         f"{why[-1] if why else 'no answer'}"}


def run(name: str, *args, timeout: float = 600.0) -> Dict[str, object]:
    """Run ``compare`` or ``apply`` in a process of its own (see the
    module docstring) and return its answer; {"error": ...} on any
    failure, never raises."""
    import sys
    try:
        if getattr(sys, "frozen", False):
            return _run_frozen(name, args, timeout)
        return _run_python(name, args, timeout)
    except Exception as e:  # noqa: BLE001
        return {"error": f"the page process could not run: {e}"}


def sync(db_path: str, manifest: Dict[str, object],
         fetch, progress=None) -> Optional[Dict[str, object]]:
    """The whole delta sync by pages. Returns stats when the live database
    now IS the snapshot; None when this way was not possible (the caller
    then does the full copy), after logging why. ``fetch(indexes)`` yields
    the bytes of those blocks, in order; ``progress(stage, done, total)``.
    Never raises."""
    import base64
    say = progress or (lambda *a: None)
    if not installed():
        return None
    if str(manifest.get("integrity") or "") != "ok":
        # An older server that does not check its snapshot: the TV's full
        # check of the downloaded copy is still needed.
        return None
    db_path = os.path.abspath(db_path)      # the page process may start elsewhere
    patch_path = db_path + PATCH_SUFFIX
    try:
        algo = str(manifest.get("hash") or "blake2b8")
        bs = int(manifest["block_size"])
        size = int(manifest["size"])
        digests = base64.b64decode(str(manifest["hashes"]))
        if algo not in _DIGESTS or int(manifest.get("digest_size") or 8) != 8:
            return None
        # A TV's first sync (its database is the small one it starts with):
        # nothing here to reuse — the whole download is the way.
        try:
            if os.path.getsize(db_path) < size * FIRST_SYNC_BELOW:
                return None
        except OSError:
            return None
        t0 = time.monotonic()
        say("compare", None, None)
        found = run("compare", db_path, digests, algo, bs)
        if "error" in found:
            _log.info("page sync not used (comparing): %s", found["error"])
            return None
        need: List[int] = list(found["need"])        # type: ignore[arg-type]
        t1 = time.monotonic()
        from krevon import db_delta
        if len(need) > (size // bs) * db_delta.FULL_DOWNLOAD_ABOVE:
            _log.info("page sync not used: %d of %d pages changed — downloading "
                      "the whole database", len(need), size // bs)
            return None

        # The changed pages, checked one by one as they arrive.
        digest_of = _DIGESTS[algo]
        total = len(need) * bs
        fetched = 0
        with open(patch_path, "wb") as out:
            if need:
                pending = bytearray()
                k = 0
                for chunk in fetch(need):
                    pending.extend(chunk)
                    while len(pending) >= bs and k < len(need):
                        page = bytes(pending[:bs])
                        del pending[:bs]
                        i = need[k]
                        if digest_of(page) != digests[i * 8:(i + 1) * 8]:
                            raise ValueError(f"downloaded page {i + 1} is not what the manifest says")
                        out.write(page)
                        fetched += bs
                        k += 1
                        say("download", fetched, total)
                if k != len(need) or pending:
                    raise ValueError("the server sent a different number of pages")
        t2 = time.monotonic()

        say("apply", None, None)
        done = run("apply", db_path, patch_path, need, size,
                   str(manifest["sha256"]), digests, algo, bs)
        if "error" in done:
            _log.info("page sync not used (writing): %s", done["error"])
            return None
        t3 = time.monotonic()
        stats = {"fetched_bytes": fetched, "total_bytes": size,
                 "blocks_fetched": len(need), "blocks_total": size // bs,
                 "written_in_place": True,
                 "seconds": {"compare": round(t1 - t0, 1),
                             "fetch": round(t2 - t1, 1),
                             "write": round(t3 - t2, 1)}}
        _log.info("database synced by delta, in place: %d of %d pages changed "
                  "(%.1f MB fetched; %.0fs comparing, %.0fs fetching, %.0fs writing)",
                  len(need), size // bs, fetched / 1e6, t1 - t0, t2 - t1, t3 - t2)
        return stats
    except Exception as e:  # noqa: BLE001
        _log.info("page sync not used (%s)", e)
        return None
    finally:
        try:
            os.remove(patch_path)
        except OSError:
            pass


if __name__ == "__main__":
    # The page process (_run_python): the job and its arguments come in
    # on stdin, the answer goes out on stdout, both pickled.
    import pickle
    import sys
    _name, _args = pickle.loads(sys.stdin.buffer.read())
    try:
        _result = _JOBS[_name](*_args)
    except BaseException as _e:  # noqa: BLE001
        _result = {"error": f"{type(_e).__name__}: {_e}"}
    sys.stdout.buffer.write(pickle.dumps(_result))
    sys.stdout.buffer.flush()
