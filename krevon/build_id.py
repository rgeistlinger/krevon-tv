"""Which build of the code is running: one answer for /version, the
backups' "build" stamp and the Linux TV's settings.

In order: KREVON_BUILD (the Docker image sets it), the .krevon-commit the
Mac and Windows server apps' builds write into the code, the
krevon/windows_build.json the Windows player's build writes, and only then
git, and only when the code is a git checkout (a Linux TV, a developer's
tree).

Never git otherwise (2026-12-02): on a Mac without the developer tools
/usr/bin/git is a stand-in that pops up "install the command line
developer tools" on the user's screen, and the Mac server app's start-up
backup ran it, so every fresh install asked a user to install Apple's
developer tools.
"""
from __future__ import annotations

import json
import os
import subprocess
from typing import Optional


def _code_dir() -> str:
    from krevon.media_path import code_dir
    return code_dir()


def is_git_checkout(folder: Optional[str] = None) -> bool:
    """True when `folder` (the code's folder) is a git checkout: a .git
    folder, or a .git file for a worktree."""
    return os.path.exists(os.path.join(folder or _code_dir(), ".git"))


def _from_files(folder: str) -> Optional[str]:
    try:
        with open(os.path.join(folder, ".krevon-commit"), encoding="utf-8") as fh:
            commit = fh.read().strip()
        if commit:
            return commit
    except OSError:
        pass
    try:
        with open(os.path.join(folder, "krevon", "windows_build.json"),
                  encoding="utf-8") as fh:
            data = json.load(fh)
        # The Windows player says its build number, as the Mac player does
        # (2026-12-06): the commit it was built from is the private tree's,
        # which means nothing outside it. The commit only if there is no
        # number (a hand-made build).
        number = int(data.get("number") or 0)
        if number > 0:
            return str(number)
        commit = str(data.get("build") or "").strip()
        if commit:
            return commit
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def _from_git(folder: str) -> Optional[str]:
    if not is_git_checkout(folder):
        return None
    try:
        result = subprocess.run(
            ["git", "-C", folder, "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0:
        return result.stdout.strip() or None
    return None


def current_build(use_env: bool = True) -> Optional[str]:
    """The commit this code was built from, or None when nothing says."""
    if use_env:
        env_build = os.environ.get("KREVON_BUILD")
        if env_build:
            return env_build
    folder = _code_dir()
    return _from_files(folder) or _from_git(folder)
