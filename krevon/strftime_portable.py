"""strftime with the no-leading-zero flag ("%-d", "%-I", ...) on every
system. glibc and macOS understand "%-d"; Windows raises "Invalid format
string" (found running the server natively on Windows, 2026-11-30)."""
from __future__ import annotations

import re

_NO_PAD = re.compile(r"%-([dHIjmMSy])")


def strftime(dt, fmt: str) -> str:
    """dt.strftime(fmt), where "%-X" is the "%X" field without its
    leading zeros ("%-I" of 09:05 is "9", "%-M" of it is "5")."""
    def one(m: re.Match) -> str:
        return dt.strftime("%" + m.group(1)).lstrip("0") or "0"
    return dt.strftime(_NO_PAD.sub(lambda m: one(m).replace("%", "%%"), fmt))
