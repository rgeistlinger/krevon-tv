"""Files Krevon ships in runtime/ (the off-air pattern, the sign-off
clip, standby and BRB cards, the guide's jazz, the IGDB names). The
Docker image finds them in its runtime folder, which is the checkout's;
the Mac and Windows server apps run in a data folder of their own, so
the ones missing there are copied from the code at startup (2026-11-30).
A file the owner replaced is left alone."""
from __future__ import annotations

import logging
import os
import shutil

_log = logging.getLogger("Krevon.shipped_runtime")


def seed() -> int:
    """Copy the shipped runtime files the data folder doesn't have yet.
    Returns how many were copied (0 when code and data are one folder)."""
    from krevon.media_path import code_dir, data_dir
    src_root = os.path.join(code_dir(), "runtime")
    dst_root = os.path.join(data_dir(), "runtime")
    if not os.path.isdir(src_root) or \
            os.path.normcase(os.path.realpath(src_root)) == \
            os.path.normcase(os.path.realpath(dst_root)):
        return 0
    copied = 0
    for folder, _dirs, files in os.walk(src_root):
        rel = os.path.relpath(folder, src_root)
        for name in files:
            if name.startswith(".") or name.endswith((".pyc", ".log")):
                continue
            dst = os.path.normpath(os.path.join(dst_root, rel, name))
            if os.path.exists(dst):
                continue
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(os.path.join(folder, name), dst)
                copied += 1
            except OSError as e:
                _log.info("could not copy %s into the data folder: %s", name, e)
    if copied:
        _log.info("copied %d shipped file(s) into %s", copied, dst_root)
    return copied
