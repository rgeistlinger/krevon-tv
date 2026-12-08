"""Text that was UTF-8 but was read as Windows-1252 somewhere along the way
("mojibake"): an en dash shows as "â€“", "é" as "Ã©", "’" as "â€™".

Some of TMDB's own episode overviews are stored that way (2026-12-06: TMDB
serves "involved â€“ who is" for T. J. Hooker S3E11, byte for byte), and the
Guide and the TVs showed it as it came. `fix_mojibake` turns such runs back
into the characters they were and leaves everything else alone; it is
applied to every TMDB answer as it arrives or is read from the cache, and
`repair_stored_overviews` fixes what was stored before, once, on the master.
"""
from __future__ import annotations

import logging
import re
from typing import Any

_log = logging.getLogger("Krevon.text_repair")

# A UTF-8 lead byte read as Windows-1252 (Â..ô), then one to three
# continuation bytes read the same way: 0x80-0xBF land on these
# characters in Windows-1252 (the 0x80-0x9F block is the odd one out).
_CONT = "\u0080-¿€‚ƒ„…†‡ˆ‰Š‹ŒŽ" \
        "‘’“”•–—˜™š›œžŸ"
_RUN = re.compile(f"[Â-ô][{_CONT}]{{1,3}}")

def _PLAUSIBLE(cp: int) -> bool:
    return (0xA0 <= cp <= 0x24F or 0x2000 <= cp <= 0x206F or 0x20A0 <= cp <= 0x214F
            or 0x2190 <= cp <= 0x21FF or 0x2600 <= cp <= 0x26FF)


# Cheap test before the regex: every mojibake run starts with one of these.
_LEADS = set(chr(c) for c in range(0xC2, 0xF5))


def _cp1252_bytes(run: str) -> bytes:
    """The bytes a Windows-1252 reading turned into `run`. Its five unused
    bytes (0x81, 0x8D, 0x8F, 0x90, 0x9D) come through as the control
    characters of the same number, as most decoders leave them."""
    out = bytearray()
    for ch in run:
        try:
            out += ch.encode("cp1252")
        except UnicodeEncodeError:
            if ord(ch) in (0x81, 0x8D, 0x8F, 0x90, 0x9D):
                out.append(ord(ch))
            else:
                raise
    return bytes(out)


def fix_mojibake(text: str) -> str:
    """The text with each Windows-1252-read UTF-8 run decoded back. A run
    that isn't valid UTF-8 once re-encoded (real "Ã©" in French, say) is
    left as it is."""
    if not text or not any(ch in _LEADS for ch in text):
        return text

    def back(m: re.Match) -> str:
        run = m.group(0)
        try:
            fixed = _cp1252_bytes(run).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return run
        # Only what such text turns out to be: accented letters, typographic
        # punctuation, symbols. "ß–" is valid UTF-8 too once re-encoded (an
        # N'Ko letter), and must stay "ß–".
        if all(_PLAUSIBLE(ord(ch)) for ch in fixed):
            return fixed
        return run

    return _RUN.sub(back, text)


def repair(data: Any) -> Any:
    """`fix_mojibake` on every string in a JSON-like value (a TMDB answer)."""
    if isinstance(data, str):
        return fix_mojibake(data)
    if isinstance(data, list):
        return [repair(v) for v in data]
    if isinstance(data, dict):
        return {k: repair(v) for k, v in data.items()}
    return data


# The columns that hold TMDB's episode text (the only ones found affected).
_COLUMNS = (("catalog_entries", "episode_overview"), ("catalog_entries", "episode_title"),
            ("library_entries", "episode_overview"), ("library_entries", "episode_title"))


def repair_stored_overviews(db_path: str) -> int:
    """Fix the episode text stored before `repair` was applied on the way
    in. Only rows that look affected are read; a second run finds none.
    Returns how many values changed. Master only: a TV's database is a copy
    of the master's and gets the fixed rows with its next sync."""
    from krevon.db_util import connect_db
    changed = 0
    with connect_db(db_path) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, column in _COLUMNS:
            if table not in tables:
                continue
            cols = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                continue
            rows = db.execute(
                f"SELECT rowid, {column} FROM {table} WHERE {column} GLOB '*[Â-ô]*'"
            ).fetchall()
            for rowid, value in rows:
                fixed = fix_mojibake(value or "")
                if fixed != value:
                    db.execute(f"UPDATE {table} SET {column} = ? WHERE rowid = ?", (fixed, rowid))
                    changed += 1
        db.commit()
    if changed:
        _log.info("repaired garbled characters in %d stored episode titles and overviews", changed)
    return changed
