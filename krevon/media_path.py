"""Cross-host media path resolution.

The universal library stores file paths as ``media/<root_basename>/<sub>``
(e.g. ``media/TV Shows/Golden_Girls/Season 1/file.mkv``) where
``<root_basename>`` is the basename of the master's library_root for
that category. Inside the master Docker container the equivalent
absolute path is ``/app/media/<root_basename>/...``.

Player boxes mount the same media at a different absolute path
(typically ``/mnt/synology/...`` on Linux NUCs, or
``~/Media/...`` on the Mac). Their own ``library_roots`` config
points at THEIR local mounts. This helper bridges the two by
basename-matching the path's category dir against the player's
library_roots and swapping the prefix.

Used at every disk-touching call site on the player side
(station_player.play_file, etc.). Master and standalone roles
return paths unchanged because their absolute mount IS what the
``media/`` prefix resolves to (and they typically already pass
absolute realpaths anyway).
"""
from __future__ import annotations

import logging
import os
from typing import Optional

_log = logging.getLogger("Krevon.media_path")

# Cache: player's basename → local-root mapping. Refreshed lazily;
# cheap to recompute since it's just reading server_conf.
_basename_index: Optional[dict] = None

# Track basenames we've already logged a "no library_roots entry" miss
# for, so a misconfigured category (or stale config not yet synced)
# logs once per process rather than on every lookup. Cleared whenever
# _basename_index is rebuilt — see _index().
_missed_basenames: set = set()


def _build_basename_index() -> dict:
    """{basename(library_roots[k]): library_roots[k]} for the current
    server's library_roots. Empty if none configured."""
    try:
        from krevon.station_manager import StationManager
        roots = (StationManager().server_conf or {}).get("library_roots") or {}
    except Exception:
        roots = {}
    out = {}
    for _key, root in roots.items():
        if not isinstance(root, str) or not root:
            continue
        root = _strip_sep(root)
        out[os.path.basename(root)] = root
    # media/Coming_Up/... must resolve to the Coming Up render dir even on
    # an install whose main_config.json still names it "Bumpers" (folder
    # basename "Bumpers"). Once the key + folder are "Coming_Up" this is a
    # no-op (the basename already matches).
    try:
        from krevon.coming_up_bumper import COMING_UP_PATH_PREFIX, root_from
        _cu_root = root_from(roots)
        if _cu_root and COMING_UP_PATH_PREFIX not in out:
            out[COMING_UP_PATH_PREFIX] = _strip_sep(_cu_root)
    except Exception:
        pass
    return out


def _refresh_index() -> dict:
    """Recompute the index now. Call after server_conf changes (e.g.
    a config reload) so the next resolve sees the new mapping."""
    global _basename_index
    _basename_index = _build_basename_index()
    # Clear the once-per-basename miss memo so an admin who just added
    # a missing library_roots entry sees their fix reflected without
    # restarting the player.
    _missed_basenames.clear()
    return _basename_index


def _index() -> dict:
    global _basename_index
    if _basename_index is None:
        _basename_index = _build_basename_index()
    return _basename_index


def inside_library(local: str) -> bool:
    """Is `local` (after symlinks) inside one of this server's library
    roots (incl. the Coming Up render dir)? /media/stream served ANY
    readable file to a holder of the media secret — runtime/secrets.json
    included (wide review 2026-10-01)."""
    try:
        real = os.path.realpath(local)
    except (OSError, ValueError):
        return False
    return any(_under(real, os.path.realpath(root)) is not None
               for root in _index().values())


def _http_mode_resolve(path: str) -> Optional[str]:
    """Master-Direct Media Streaming resolver.

    If this box has a ``master_url`` set (i.e. it's a player, not the
    master itself), return an HTTP URL pointing at master's
    ``/media/stream/<path>`` endpoint. mpv handles the URL natively;
    the auth header is set on the mpv config so every fetch carries it.

    Returns None if no master_url is configured — caller falls back to
    local-path resolution, used by master itself when looking up its
    own library.

    The path passed to master MUST keep its ``media/<root_basename>/...``
    prefix so master's own ``resolve_library_path`` knows which
    library_root to look up.

    NFS-mode was retired 2026-04-29 — this is now the only resolution
    path on player boxes.
    """
    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
    except Exception:
        return None

    master_url = (conf.get("master_url") or "").strip().rstrip("/")
    if not master_url:
        return None

    # Normalize to the canonical "media/..." form first. We don't
    # require the file to exist locally because in HTTP mode it
    # typically doesn't — the file lives on master.
    candidate = path
    if candidate.startswith("/app/"):
        candidate = candidate[len("/app/"):]

    if not candidate.startswith("media/"):
        # Not a library path we know how to forward. Let the caller
        # fall back to the legacy resolver.
        return None

    # URL-encode each path segment individually so spaces, brackets,
    # accented chars in show/album/movie names survive HTTP transport.
    from urllib.parse import quote
    segments = [
        quote(seg, safe="")
        for seg in candidate.split("/")
        if seg
    ]
    return f"{master_url}/media/stream/" + "/".join(segments)


def _origin(url: str) -> str:
    """'http://host:port' of an http(s) URL, lower-cased with the default
    port spelled out; '' for anything else."""
    from urllib.parse import urlsplit
    try:
        sp = urlsplit(url.strip())
        if sp.scheme.lower() not in ("http", "https") or not sp.hostname:
            return ""
        port = sp.port or (443 if sp.scheme.lower() == "https" else 80)
        return f"{sp.scheme.lower()}://{sp.hostname.lower()}:{port}"
    except (ValueError, AttributeError):
        return ""


def is_master_url(url) -> bool:
    """True only for an http(s) URL on this TV's own server (master_url).
    The household's media key goes to that origin and nowhere else
    (release review 2026-12-04: a caller-supplied address made a TV send
    the key to an outside host)."""
    if not isinstance(url, str) or not url:
        return False
    try:
        from krevon.station_manager import StationManager
        master = ((StationManager().server_conf or {}).get("master_url") or "").strip()
    except Exception:
        return False
    mo = _origin(master)
    return bool(mo) and _origin(url) == mo


def resolve_library_path(path: str) -> str:
    """Translate a stored library path to a path/URL playable on this box.

    Two resolution paths:
      - **Player** (master_url set): return an
        ``http(s)://master/media/stream/...`` URL that mpv (and the
        emulator pre-fetch) hit directly.
      - **Master** (master_url unset): translate
        ``media/<root_basename>/<sub>`` to master's own
        ``library_roots[<key>]`` filesystem path.

    Inputs handled:
      - ``media/<root_basename>/<sub>``  (the canonical library form)
      - ``/app/media/<root_basename>/<sub>``  (master container realpath
        leaking through; stripped to its ``media/...`` form first)
      - anything else: returned unchanged

    Returns the original `path` if no translation rule matches —
    callers handle missing-file by their own logic. Never raises.
    """
    if not path or not isinstance(path, str):
        return path

    # Player short-circuit: master_url set → resolve to HTTP URL.
    # Bypasses the local-exists check (the file lives on master).
    http_url = _http_mode_resolve(path)
    if http_url:
        return http_url

    # Already a usable absolute path on this host? Done.
    if os.path.isabs(path) and os.path.exists(path):
        return path

    # Strip a master-container "/app/" prefix so the rest looks like
    # the canonical "media/..." form.
    candidate = path
    if candidate.startswith("/app/"):
        candidate = candidate[len("/app/"):]

    if not candidate.startswith("media/"):
        return path

    # candidate == "media/<root_basename>/<sub>"
    rel = candidate[len("media/"):]
    parts = rel.split("/", 1)
    if len(parts) < 2:
        return path
    root_base, sub = parts

    idx = _index()
    local_root = idx.get(root_base)
    if not local_root:
        # Nothing to map against; leave path alone so the existing
        # "file doesn't exist" log surfaces and the player can decide.
        # First-miss-only debug log so a fresh-deployed library category
        # that wasn't synced into library_roots is easy to diagnose
        # without flooding the log on every subsequent lookup.
        if root_base not in _missed_basenames:
            _missed_basenames.add(root_base)
            _log.debug(
                "media_path: no library_roots entry for '%s' "
                "(first miss; further misses suppressed). path=%s known=%s",
                root_base, path, sorted(idx.keys()),
            )
        return path

    return os.path.join(local_root, sub)


# ---------------------------------------------------------------------------
# Where things are on this machine. The Docker image runs from /app with
# the media folders mounted under /app/media; the Mac and Windows server
# apps run from their own folder and the owner's media folders are
# wherever they are (2026-11-30: the native servers stored library paths
# relative to the working folder — "../Media/Bumps/x.mp4" — which no TV
# can play). Stored paths stay "media/<root folder name>/<rest>" with "/"
# on every OS: that is what TVs ask the master for.
# ---------------------------------------------------------------------------

def _strip_sep(p: str) -> str:
    """`p` without a trailing separator (a drive or filesystem root keeps
    its own)."""
    s = p.rstrip("/\\")
    if not s or (len(s) == 2 and s[1] == ":"):
        return p
    return s


def _under(path: str, root: str) -> Optional[str]:
    """`path` relative to `root`, "/"-separated ("" for root itself), or
    None when it is not inside. Case-insensitive where the OS is
    (Windows)."""
    if not path or not root:
        return None
    p = os.path.normcase(os.path.normpath(path))
    r = os.path.normcase(os.path.normpath(root))
    if p == r:
        return ""
    prefix = r if r.endswith(os.sep) else r + os.sep
    if not p.startswith(prefix):
        return None
    # Slice the un-normcased path so the stored path keeps the folder's
    # own letter case.
    rest = os.path.normpath(path)[len(prefix):]
    return rest.replace(os.sep, "/")


def data_dir() -> str:
    """The folder the server runs in, where confs/ and runtime/ are: /app
    in the Docker image; the server app's own data folder on the Mac and
    Windows (the code is read-only in the app)."""
    return os.getcwd()


def code_dir() -> str:
    """The folder the code and the files shipped with it are in (the
    portal's pages, the station schema and templates): /app in the Docker
    image, inside the server app on the Mac and Windows."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def media_dir() -> str:
    """The folder the media folders sit in: /app/media in the Docker image
    (the mounts), KREVON_MEDIA_ROOT when the server app sets one."""
    return os.environ.get("KREVON_MEDIA_ROOT") or os.path.join(data_dir(), "media")


def _media_component_root(path: str) -> Optional[str]:
    """The nearest folder named "media" above `path` (how /app/media was
    found before there were library_roots to go by), or None."""
    parts = os.path.normpath(path).split(os.sep)
    if "media" not in parts[:-1]:
        return None
    idx = len(parts) - 2 - parts[-2::-1].index("media")
    return os.sep.join(parts[: idx + 1]) or os.sep


_pairs_for: Optional[dict] = None
_pairs: list = []


def _root_pairs() -> list:
    """[(folder name, root, root through its symlinks)] for library_roots,
    worked out once per index (the scheduler asks for thousands of paths
    a pass)."""
    global _pairs_for, _pairs
    idx = _index()
    if _pairs_for is not idx:
        out = []
        for base, root in idx.items():
            try:
                real = os.path.realpath(root)
            except (OSError, ValueError):
                real = root
            out.append((base, root, real))
        _pairs, _pairs_for = out, idx
    return _pairs


def _candidates(path: str):
    """`path` as given (absolute), then through its symlinks — a library
    root may itself be a link, and the stored form follows the root. The
    second is only worked out if the first matched nothing."""
    first = os.path.abspath(path)
    yield first
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return
    if real != first:
        yield real


def to_library_path(path: str) -> str:
    """The stored form of a file on this server: media/<library folder
    name>/<rest>, "/"-separated, wherever the folder is and whatever the
    OS. Files outside every library folder keep the form they had before
    (relative to the folder named "media" above them); anything else is
    its absolute path."""
    if not path or not isinstance(path, str):
        return path
    if not os.path.isabs(path):
        # Already a stored form ("media/TV Shows/...", "runtime/...").
        return path.replace("\\", "/")
    pairs = _root_pairs()
    mdir = media_dir()
    for cand in _candidates(path):
        for base, root, real in pairs:
            rest = _under(cand, root)
            if rest is None and real != root:
                rest = _under(cand, real)
            if rest is not None:
                return "media/" + base + ("/" + rest if rest else "")
        rest = _under(cand, mdir)
        if rest is not None:
            return "media" + ("/" + rest if rest else "")
        mroot = _media_component_root(cand)
        if mroot:
            rest = _under(cand, mroot)
            if rest is not None:
                return "media" + ("/" + rest if rest else "")
    rest = _under(os.path.abspath(path), data_dir())
    if rest:
        return rest
    return os.path.abspath(path)


def file_key(path: str) -> str:
    """One spelling per file, to match paths that name the same file:
    the real path (links and a mapped drive resolved), case-folded where
    the file system ignores case (Windows). The library stores episodes
    by real path; a path built from library_roots is not one when the
    folder is a link, a mapped drive or differs in case (release review
    2026-12-04: Reset then Add Time lost "same slot, same episode")."""
    return os.path.normcase(os.path.realpath(path))


def local_path(path: str) -> str:
    """Where a stored path is on THIS machine's disk — the master's own
    files, never a URL (resolve_library_path is the TVs' way). Library
    paths go through library_roots; other relative paths ("runtime/...")
    are under the data folder; absolute paths are returned as they
    are, except an /app/... path from the Docker image on a server that
    is not one."""
    if not path or not isinstance(path, str):
        return path
    candidate = path
    if candidate.startswith("/app/") and (os.name == "nt" or not os.path.exists(candidate)):
        candidate = candidate[len("/app/"):]
    if os.path.isabs(candidate):
        return candidate
    candidate = candidate.replace("\\", "/")
    if candidate.startswith("media/"):
        parts = candidate[len("media/"):].split("/", 1)
        if len(parts) == 2:
            root = _index().get(parts[0])
            if root:
                return os.path.normpath(os.path.join(root, parts[1]))
        return os.path.normpath(os.path.join(media_dir(), candidate[len("media/"):]))
    return os.path.normpath(os.path.join(data_dir(), candidate))


def trash_folders() -> list:
    """Every folder that keeps its own .Trash: the media folder, and each
    library folder outside it (the Mac and Windows server apps let a
    category live anywhere). Folders inside another one are left out, so
    a walk over these sees each file once. Only folders that exist."""
    out: list = []
    for folder in [media_dir()] + [root for _b, root, _r in _root_pairs()]:
        try:
            folder = os.path.realpath(folder)
        except (OSError, ValueError):
            continue
        if not os.path.isdir(folder):
            continue
        if any(_under(folder, have) is not None for have in out):
            continue
        out = [have for have in out if _under(have, folder) is None]
        out.append(folder)
    return out


def media_folder_of(path: str) -> str:
    """The folder a file's .Trash and .transcode_quarantine live in: the
    media folder when the file is in it (/app/media in the Docker image),
    otherwise the library folder that holds it, otherwise the nearest
    folder named "media" above it, otherwise the media folder."""
    mdir = media_dir()
    for cand in _candidates(path):
        if _under(cand, mdir) is not None:
            return mdir
        for _base, root, real in _root_pairs():
            for r in (root, real):
                if _under(cand, r) is not None:
                    return r
        mroot = _media_component_root(cand)
        if mroot:
            return mroot
    return mdir
