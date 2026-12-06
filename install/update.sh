#!/bin/bash
# Update this Linux player to the latest code (or to a given tag/branch).
#
#   ./install/update.sh            # latest on the branch you are on
#   ./install/update.sh v1.2.0     # a specific release tag
#
# Does what a manual "git pull" does not: brings the Python packages in
# line with the pinned list, and puts the previous version back if the
# packages fail to install. Your settings (confs/, runtime/) are untouched.
# So is your krevon.service: the only systemd file this writes is Krevon's
# own drop-in beside it (the hang watchdog — see install/service_units.sh).
set -euo pipefail

cd "$(dirname "$0")/.."
TARGET="${1:-}"

# Loaded now, before the code changes underneath this script: the drop-in
# can then be brought in line with whichever version ends up checked out
# (an older tag has no such file, and must not keep the drop-in either).
. install/service_units.sh

sync_watchdog_dropin() {
    local ok=0
    krevon_sync_watchdog_dropin "$PWD" || ok=1
    case "$KREVON_DROPIN_CHANGED" in
        installed) echo "Hang watchdog settings updated ($KREVON_WATCHDOG_DROPIN)." ;;
        removed)   echo "Hang watchdog settings removed (this version does not have them)." ;;
    esac
    if [ "$KREVON_PLAYER_RESTARTED" -eq 1 ]; then
        echo "The player was restarted to load them."
    fi
    return $ok
}

if [ ! -d .git ]; then
    echo "This folder is not a git checkout — reinstall from the repository to update." >&2
    exit 1
fi
if [ ! -x env/bin/pip ]; then
    echo "No Python environment found (env/). Run ./install.sh first." >&2
    exit 1
fi
# The shipped defaults under runtime/ (the be-right-back frame, sign-off,
# off-air loop, stand-by picture) are also what a TV receives from its
# server on every sync, so a TV's copies usually differ from the checked-in
# ones. They are not the owner's changes: put the checked-in versions back
# before updating — the next sync brings the server's again (release review
# 2026-11-28: a TV that had synced the new black filler could not update).
git checkout --quiet -- runtime/ 2>/dev/null || true

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "Local changes to tracked files would be overwritten:" >&2
    git status --short --untracked-files=no >&2
    echo "Undo or commit them, then run this again." >&2
    exit 1
fi

BEFORE="$(git rev-parse HEAD)"
BRANCH="$(git symbolic-ref -q --short HEAD || true)"
echo "Current version: $(git describe --tags --always 2>/dev/null || git rev-parse --short HEAD)"

git fetch --tags --quiet
if [ -n "$TARGET" ]; then
    # A commit on this checkout's branch (a TV following its server's
    # build, krevon/player_update.py): move the branch forward to it, so
    # the checkout stays on its branch. Anything else (a release tag):
    # check it out, as before.
    if git rev-parse --abbrev-ref --symbolic-full-name '@{u}' >/dev/null 2>&1 \
        && git merge-base --is-ancestor HEAD "$TARGET" 2>/dev/null \
        && git merge-base --is-ancestor "$TARGET" '@{u}' 2>/dev/null; then
        git merge --ff-only --quiet "$TARGET"
    else
        git checkout --quiet "$TARGET"
    fi
else
    git pull --ff-only --quiet
fi
AFTER="$(git rev-parse HEAD)"

if [ "$BEFORE" = "$AFTER" ]; then
    echo "Already up to date."
    # Still check the drop-in: the first update to the version that
    # introduced it was run by the previous copy of this script, which
    # did not know to. Running the update once more lands here.
    sync_watchdog_dropin || exit 1
    exit 0
fi

echo "Updating Python packages…"
if ! env/bin/pip install --quiet -r install/requirements.txt; then
    echo "Package install failed — putting the previous version back." >&2
    # Back on the branch, at the old commit (a plain checkout of it left
    # the TV detached, and every later update failed to pull), with the
    # old version's packages: pip may have upgraded some before it failed
    # (release review 2026-12-04).
    if [ -n "$BRANCH" ]; then
        git checkout --quiet "$BRANCH" && git reset --hard --quiet "$BEFORE"
    else
        git checkout --quiet "$BEFORE"
    fi
    env/bin/pip install --quiet -r install/requirements.txt \
        || echo "The previous version's packages did not all go back; run ./install.sh." >&2
    exit 1
fi

echo "Now at: $(git describe --tags --always 2>/dev/null || git rev-parse --short HEAD)"

DROPIN_OK=0
sync_watchdog_dropin || DROPIN_OK=1

if [ "$KREVON_PLAYER_RESTARTED" -eq 1 ]; then
    # Already stopped and started again, on the new code.
    echo "Done."
elif systemctl --user is-enabled krevon.service >/dev/null 2>&1; then
    echo "Restarting the player…"
    systemctl --user restart krevon.service
    echo "Done."
else
    echo "Done. Restart the player to use the new version."
fi

if [ "$DROPIN_OK" -ne 0 ]; then
    echo "The code is updated, but the hang watchdog settings are not (see the messages above)." >&2
    exit 1
fi
