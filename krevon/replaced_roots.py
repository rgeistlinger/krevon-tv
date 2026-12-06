"""Library folders the owner moved away from, so the next scan may let
go of what was in them.

A scan that would drop a big slice of the library at once refuses to
(LibraryScanner._prune_too_big): that is far more often an unplugged
disk or a share that didn't mount than real deletions. But it also
refused when the owner pointed a category at another folder in Library
Admin, and every entry of the old folder then stayed in the library for
good, pointing at files the server no longer looks at (2026-12-01: the
Windows server moved from the Synology to a local copy). Saving the
library folders writes down each folder that was replaced; a scan lets
go of entries in those old folders as it does of any deleted file, and
the guard counts only the rest.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Dict, Iterable, List

_log = logging.getLogger("Krevon.replaced_roots")

FILE = os.path.join("runtime", "replaced_library_roots.json")


def _load() -> List[dict]:
    try:
        with open(FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return [d for d in data if isinstance(d, dict) and d.get("path")]
    except (OSError, ValueError, TypeError):
        return []


def _save(items: List[dict]) -> None:
    try:
        os.makedirs(os.path.dirname(FILE), exist_ok=True)
        tmp = FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(items, fh, indent=1)
        os.replace(tmp, FILE)
    except OSError as e:
        _log.info("could not write %s: %s", FILE, e)


def _link_target(path: str):
    """Where a symbolic link or junction points, read from the link
    itself (works while the target is out of reach), or None."""
    try:
        t = os.readlink(path)
    except (OSError, ValueError, NotImplementedError):
        return None
    if t.startswith("\\\\?\\UNC\\"):
        t = "\\\\" + t[len("\\\\?\\UNC\\"):]
    elif t.startswith("\\\\?\\"):
        t = t[len("\\\\?\\"):]
    elif t.startswith("UNC\\"):
        t = "\\\\" + t[len("UNC\\"):]
    if not os.path.isabs(t):
        t = os.path.join(os.path.dirname(path), t)
    return os.path.normpath(t)


def _places(path: str) -> List[str]:
    """A folder as its files' realpaths may name it: as written, through
    realpath, and through the links it is (realpath doesn't follow a
    Windows link whose target is out of reach — 2026-12-01, folders
    linked to a Synology share while away from home)."""
    out = [path]
    try:
        out.append(os.path.realpath(path))
    except (OSError, ValueError):
        pass
    cur = path
    for _ in range(8):
        nxt = _link_target(cur)
        if not nxt or nxt in out:
            break
        out.append(nxt)
        cur = nxt
    return [p for i, p in enumerate(out) if p and p not in out[:i]]


def record(old: Dict[str, str], new: Dict[str, str]) -> List[str]:
    """Write down each category folder `old` had that `new` changes or
    drops. Returns the categories recorded."""
    items = _load()
    done = []
    for cat, path in (old or {}).items():
        if not isinstance(path, str) or not path.strip():
            continue
        if (new or {}).get(cat) == path:
            continue
        try:
            real = os.path.realpath(path)
        except (OSError, ValueError):
            real = path
        items = [i for i in items if not (i.get("category") == cat
                                          and i.get("path") == path)]
        items.append({"category": cat, "path": path, "real": real,
                      "at": time.time()})
        done.append(cat)
    if done:
        _save(items)
        _log.info("library folders replaced: %s", ", ".join(done))
    return done


_seen: tuple = (None, [])     # (file stamp, [places of each replaced folder])


def _replaced_places() -> List[str]:
    """Every place a replaced folder's files may be named under, worked
    out once per version of the file (a scan asks for every orphan)."""
    global _seen
    try:
        st = os.stat(FILE)
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    if _seen[0] != stamp:
        places: List[str] = []
        for i in _load():
            for p in _places(i["path"]) + [i.get("real") or ""]:
                if p and p not in places:
                    places.append(p)
        _seen = (stamp, places)
    return _seen[1]


def covers(realpath: str) -> bool:
    """Is this file in a folder the owner replaced, and in none of the
    current library folders?"""
    places = _replaced_places()
    if not places:
        return False
    from krevon.media_path import _root_pairs, _under
    if not any(_under(realpath, r) is not None for r in places):
        return False
    for _base, root, real in _root_pairs():
        if _under(realpath, root) is not None or _under(realpath, real) is not None:
            return False
    return True


def forget(categories: Iterable[str]) -> None:
    """A scan of these categories has let go of their old folders."""
    cats = set(categories or ())
    items = _load()
    left = [i for i in items if i.get("category") not in cats]
    if len(left) != len(items):
        _save(left)
