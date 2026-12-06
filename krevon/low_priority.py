"""Background work (ffmpeg renders, transcodes, OCR) runs below the
server's own priority so the TVs are always served first.

On Linux and the Mac that is the `nice` program in front of the command.
Windows has no nice (a stray copy from Git for Windows could not start
ffmpeg, rc 127, in the native Windows run, 2026-11-30): there the
process is started with a below-normal priority class instead.

    subprocess.run(nice_prefix(15) + ["ffmpeg", ...], **popen_priority())
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from typing import Dict, List


def nice_prefix(level: int = 15) -> List[str]:
    """["nice", "-n", "<level>"] where nice is there to use, else []."""
    if not level or sys.platform == "win32" or not shutil.which("nice"):
        return []
    return ["nice", "-n", str(max(-20, min(19, int(level))))]


def popen_priority(level: int = 15) -> Dict[str, int]:
    """subprocess keyword arguments that lower the priority on Windows
    (where nice_prefix gives nothing); {} elsewhere."""
    if sys.platform == "win32" and level and level > 0:
        return {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS}
    return {}
