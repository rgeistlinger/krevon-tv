"""Talking to an mpv the server started (the Live TV broadcaster's), over
its --input-ipc-server: a Unix socket on Linux and the Mac, a named pipe
on Windows, which has no Unix sockets for mpv (2026-11-30, the Windows
server app). One JSON command per line; the reply is the line with an
"error" key (event lines carry "event" instead)."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
from typing import Optional

_PIPE_DIR = "\\\\.\\pipe\\"
_MAX_UNIX_PATH = 100


def ipc_path(folder: str, name: str = "mpv.sock") -> str:
    """Where mpv listens: <folder>/<name>, or on Windows a pipe named
    after the folder (pipes live in their own namespace)."""
    stem = os.path.splitext(name)[0]
    if os.name == "nt":
        tag = hashlib.sha1(os.path.abspath(folder).lower().encode("utf-8")).hexdigest()[:12]
        return f"{_PIPE_DIR}krevon-{stem}-{tag}"
    path = os.path.join(folder, name)
    if len(os.fsencode(path)) <= _MAX_UNIX_PATH:
        return path
    # A Unix socket's path is limited to ~104 bytes on the Mac (108 on
    # Linux): the Mac server app's data folder is deep in ~/Library, so a
    # long one gets a short name in the temp folder instead.
    import tempfile
    tag = hashlib.sha1(os.path.abspath(folder).encode("utf-8")).hexdigest()[:12]
    return os.path.join(tempfile.gettempdir(), f"krevon-{stem}-{tag}.sock")


def clear(path: str) -> None:
    """Remove a socket an earlier mpv left behind (mpv doesn't remove its
    own), so ready() waits for the new one. A Windows pipe goes with its
    mpv."""
    if os.name == "nt" and path.startswith(_PIPE_DIR):
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def ready(path: str) -> bool:
    """Is mpv listening at `path` yet?"""
    if os.name == "nt" and path.startswith(_PIPE_DIR):
        try:
            return path[len(_PIPE_DIR):] in os.listdir(_PIPE_DIR)
        except OSError:
            return False
    return os.path.exists(path)


def _reply(lines) -> Optional[dict]:
    for line_b in lines:
        try:
            obj = json.loads(line_b.decode("utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(obj, dict) and "error" in obj:
            return obj
    return None


def request(path: str, payload: dict, timeout: float = 2.0) -> Optional[dict]:
    """Send one command and return mpv's reply, or None when there is no
    reply in time (or no mpv)."""
    line = (json.dumps(payload) + "\n").encode("utf-8")
    if os.name == "nt" and path.startswith(_PIPE_DIR):
        return _request_pipe(path, line, timeout)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall(line)
        buf = b""
        deadline = time.time() + timeout
        while time.time() < deadline:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line_b, _, buf = buf.partition(b"\n")
                got = _reply([line_b])
                if got is not None:
                    return got
        return None
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            sock.close()
        except Exception:  # noqa: BLE001
            pass


def _request_pipe(path: str, line: bytes, timeout: float) -> Optional[dict]:
    """The same over a Windows named pipe. A pipe read has no timeout of
    its own, so the reading happens in a thread that is waited for."""
    try:
        pipe = open(path, "r+b", buffering=0)
    except OSError:
        return None
    result: dict = {}

    def _read():
        buf = b""
        try:
            while "reply" not in result:
                chunk = pipe.read(4096)
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    line_b, _, buf = buf.partition(b"\n")
                    got = _reply([line_b])
                    if got is not None:
                        result["reply"] = got
                        return
        except Exception:  # noqa: BLE001
            return

    try:
        pipe.write(line)
        reader = threading.Thread(target=_read, daemon=True)
        reader.start()
        reader.join(timeout)
        return result.get("reply")
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            pipe.close()
        except Exception:  # noqa: BLE001
            pass
