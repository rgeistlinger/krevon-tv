"""Episode descriptions with doubled quotation marks, made right.

TMDB returns some episode overviews with every quotation mark doubled:
'he finally gets a ""well done, son"" from his father'. It is in TMDB's
own data (seen 2026-11-29: 300 library rows and 4,670 catalog rows, all
with metadata_source tmdb), so every path that stores an overview stores
it that way, and the Guide, the info banner and the library pages show it.

Episode overviews are written in a dozen places (enrichment, pins,
renumbering, .nfo reads, content verification, the catalog refresh), so
the fix sits in the database instead of in each of them: a trigger on each
table puts single quotes back whenever an overview is inserted or changed,
and ensure_table() mends the rows that are already stored. Two quotes in a
row never occur in an English description, so nothing right is changed.

The UPDATE inside a trigger does not fire it again (SQLite runs triggers
recursively only with PRAGMA recursive_triggers, which Krevon never sets).
"""
from __future__ import annotations

TABLES = ("library_entries", "catalog_entries")
COLUMN = "episode_overview"


def _triggers(table: str):
    fix = (f"BEGIN UPDATE {table} SET {COLUMN} = replace(NEW.{COLUMN}, '\"\"', '\"') "
           f"WHERE rowid = NEW.rowid; END")
    when = f"WHEN instr(NEW.{COLUMN}, '\"\"') > 0 "
    return (
        f"CREATE TRIGGER IF NOT EXISTS {table}_overview_quotes_insert "
        f"AFTER INSERT ON {table} {when}{fix}",
        f"CREATE TRIGGER IF NOT EXISTS {table}_overview_quotes_update "
        f"AFTER UPDATE OF {COLUMN} ON {table} {when}{fix}",
    )


def _has_column(conn, table: str) -> bool:
    return any(row[1] == COLUMN for row in conn.execute(f"PRAGMA table_info({table})"))


def ensure_table(conn) -> int:
    """Create the triggers and mend the stored overviews. Returns how many
    rows were mended (0 on every start after the first). A table that does
    not exist yet, or has no overview column, is left alone."""
    mended = 0
    for table in TABLES:
        if not _has_column(conn, table):
            continue
        for sql in _triggers(table):
            conn.execute(sql)
        mended += conn.execute(
            f"UPDATE {table} SET {COLUMN} = replace({COLUMN}, '\"\"', '\"') "
            f"WHERE instr({COLUMN}, '\"\"') > 0").rowcount
    return mended
