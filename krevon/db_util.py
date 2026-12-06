"""Shared SQLite connection helper for Krevon.

Every Krevon module that opens a SQLite connection should route through
``connect_db`` instead of calling ``sqlite3.connect`` directly. This
gives us one place to set PRAGMAs that apply to every connection and
makes behavioral changes (WAL mode, busy timeouts, foreign keys, etc.)
a single-file edit.

Current PRAGMA configuration:

- ``journal_mode=WAL`` - Write-Ahead Logging. Replaces the default
  DELETE rollback journal. Readers never block writers and writers
  never block readers, which matters whenever the catalog is being
  rebuilt while the player is reading it. The change is persistent:
  once set on a database file, it sticks across reopens.
- ``synchronous=NORMAL`` - Pairs with WAL. Gives a large write
  throughput win while remaining crash-safe for application-level
  commits. (FULL is only meaningfully safer against a power-loss
  during a checkpoint, which on this appliance is a risk we accept.)
- ``foreign_keys=ON`` - SQLite disables foreign key enforcement by
  default for historical reasons. Turning it on is essentially free
  and catches a category of bugs early.

The returned object is a ``sqlite3.Connection`` (a small subclass,
``KrevonConnection``) and works with the ``with connect_db(...) as
conn:`` pattern used across the codebase, with one difference from a
stock connection: **the connection closes when its ``with`` block
ends.** A stock connection only commits or rolls back there and stays
open until it is garbage-collected, which on a long-running server
meant lingering file handles, read snapshots pinning the write-ahead
log, and "database is locked" surprises.

What that means for callers:

- ``with connect_db(p) as conn: ...`` - commit on success, rollback on
  an exception (exactly as before), then close. Do not use ``conn``,
  or a cursor made from it, after the block: fetch what you need
  inside it (``.fetchall()``), don't return ``conn.execute(...)``.
- A ``with conn:`` nested inside that block is still just a
  transaction scope - only the outermost block closes.
- ``conn = connect_db(p)`` with no ``with`` stays open until you call
  ``conn.close()`` - unchanged. But entering such a connection with
  ``with conn:`` closes it at the end of that block too; for a
  transaction on a long-lived connection call ``conn.commit()`` /
  ``conn.rollback()`` instead.

tests/test_db_connection_closes.py holds the behaviour tests and a
source-level guard that fails on a use-after-with.
"""

import sqlite3
import weakref


class KrevonConnection(sqlite3.Connection):
    """A connection that closes when its outermost ``with`` block ends."""

    # How many ``with`` blocks this connection is currently inside, and
    # the cursors made inside them. Class-level defaults so no __init__
    # override is needed.
    _with_depth = 0
    _block_cursors = None

    def __enter__(self):
        self._with_depth += 1
        return super().__enter__()

    def __exit__(self, exc_type, exc_value, traceback):
        self._with_depth -= 1
        try:
            # The stock behaviour: commit, or roll back on an exception.
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            # Also when the commit itself failed: an open connection
            # holding a half-finished transaction is the worst leak.
            if self._with_depth <= 0:
                self._with_depth = 0
                self._close_block_cursors()
                self.close()

    # close() alone is not enough. SQLite keeps a "closed" connection
    # alive - files open, read snapshot held - for as long as one of
    # its statements is still mid-result, and a cursor that read only
    # the first rows of a query and is still referenced (a local
    # variable of a function that carries on) is exactly that. So the
    # cursors made inside the block are closed with it. Remembered by
    # weak reference: the usual throwaway cursor of
    # ``conn.execute(...).fetchall()`` is gone again at once.
    def _in_block(self, cursor):
        if self._with_depth:
            if self._block_cursors is None:
                self._block_cursors = weakref.WeakSet()
            self._block_cursors.add(cursor)
        return cursor

    def _close_block_cursors(self):
        cursors, self._block_cursors = self._block_cursors, None
        for cursor in list(cursors or ()):
            try:
                cursor.close()
            except sqlite3.Error:
                pass

    def cursor(self, *args, **kwargs):
        return self._in_block(super().cursor(*args, **kwargs))

    def execute(self, *args):
        return self._in_block(super().execute(*args))

    def executemany(self, *args):
        return self._in_block(super().executemany(*args))

    def executescript(self, *args):
        return self._in_block(super().executescript(*args))


def connect_db(db_path: str) -> sqlite3.Connection:
    """Open a SQLite connection with Krevon's standard PRAGMAs applied.

    Used as ``with connect_db(path) as conn:`` the connection commits
    (or rolls back) and closes when the block ends - see the module
    docstring.

    Any exception from ``sqlite3.connect`` or the PRAGMA calls is
    allowed to propagate - callers are expected to handle DB errors
    as they already do.
    """
    # 30-second busy timeout (default sqlite3 module timeout is 5s
    # per-connection, set via the `timeout=` constructor kwarg). Bumped
    # to 30s 2026-05-10 after Phase 6a §11 fallback dispatch widened
    # the lock-contention window: each fallback fire opens transient
    # secondary connections (catalog plan-build + library_entries.id
    # lookup) on top of the V2 generator's main writer transaction.
    # Each sub-connection is short-lived and reads-only in WAL mode so
    # they shouldn't contend, but with hundreds of fallback fires per
    # regen the tail latency adds up. 30s gives enough headroom that
    # transient contention waits rather than failing with 'database is
    # locked'. (Observed once on 2026-05-10 mid-regen with the default
    # 5s timeout — safer to over-provision.)
    connection = sqlite3.connect(db_path, timeout=30.0,
                                 factory=KrevonConnection)
    # journal_mode is persistent on the DB file so strictly only needs
    # to be set once ever, but issuing it on every connect is cheap
    # (~microseconds) and keeps the helper stateless.
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    # Belt-and-suspenders: PRAGMA busy_timeout in addition to the
    # constructor's `timeout=`. Same effect (instructs SQLite to wait
    # rather than raise on lock contention), but the PRAGMA gates
    # statements that go through the underlying VDBE without bumping
    # against the Python-level timeout wrapper. 30000ms = 30s.
    connection.execute("PRAGMA busy_timeout = 30000")
    # Cap the on-disk WAL high-water mark. By default SQLite leaves the
    # -wal file at its largest-ever size after a checkpoint (only a
    # TRUNCATE checkpoint shrinks it). journal_size_limit makes ordinary
    # PASSIVE/FULL checkpoints truncate the file back down to this many
    # bytes, so a one-off large write (e.g. a player's full-DB sync swap)
    # can't leave a permanently bloated WAL behind. 64MB comfortably fits
    # normal transactions while bounding worst case. Belt-and-suspenders
    # with the explicit wal_checkpoint(TRUNCATE) in the sync swap path.
    connection.execute("PRAGMA journal_size_limit = 67108864")
    # Freed space in a page is zeroed, not left holding old rows. The
    # Docker image's SQLite (Debian's) is built with this on; python.org's,
    # which the Mac and Windows server apps run, is not. Without it the
    # snapshot TVs sync from differs in pages whose rows did not change,
    # and every sync fetches more of the file (krevon/db_delta.py,
    # 2026-11-30).
    connection.execute("PRAGMA secure_delete = ON")
    return connection


# Phase 1.5 of KREVON_GLOBAL_TAGS rollout (2026-05-09):
# SQLite-native uuid4 generator used by AFTER INSERT triggers that
# auto-stamp `uuid` on rows where NEW.uuid IS NULL. Lives here in
# db_util.py (a tiny module with no application imports) so IO
# modules using it don't form import cycles or pull heavy deps into
# unrelated callers (e.g. ``from liquid_io import _make_uuid_trigger_sql``
# would otherwise pull the whole schedule builder in via liquid_blocks →
# media_processor during smoke tests).
#
# Format matches RFC 4122 v4 (random) — 8-4-4-4-12 hex with version
# nibble '4' and variant nibble in {8,9,a,b}.
SQLITE_UUID4_EXPR = (
    "lower(hex(randomblob(4))) || '-' || "
    "lower(hex(randomblob(2))) || '-4' || "
    "substr(lower(hex(randomblob(2))), 2) || '-' || "
    "substr('89ab', 1 + (abs(random()) % 4), 1) || "
    "substr(lower(hex(randomblob(2))), 2) || '-' || "
    "lower(hex(randomblob(6)))"
)


def make_uuid_trigger_sql(table: str) -> str:
    """Build the AFTER INSERT trigger that stamps uuid on NULL rows."""
    return (
        f"CREATE TRIGGER IF NOT EXISTS {table}_uuid_default "
        f"AFTER INSERT ON {table} "
        f"WHEN NEW.uuid IS NULL "
        f"BEGIN "
        f"  UPDATE {table} SET uuid = ({SQLITE_UUID4_EXPR}) "
        f"  WHERE id = NEW.id; "
        f"END"
    )
