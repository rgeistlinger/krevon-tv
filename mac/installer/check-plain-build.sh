#!/bin/bash
# check-plain-build.sh — is this build the plain app, with no local
# add-ons compiled in?
#
#   installer/check-plain-build.sh <KrevonPlayer.app | file.pkg | file.zip>
#
# Exit 0: plain — safe to publish. Exit 1: it carries add-ons (a
# personal build) — never publish it. Exit 2: could not tell.
#
# Run this on anything before it goes where other people download it.
# It does not trust the file's name: it looks inside the app for the two
# things only a build with add-ons has — the KrevonBuildFlavor mark that
# build-pkg.sh writes into Info.plist, and the class that lists the
# add-ons (KrevonLocalAddOns, see Player/KrevonPlayer/AddOns.swift).

set -euo pipefail

TARGET="${1:?usage: check-plain-build.sh <KrevonPlayer.app | .pkg | .zip>}"
[ -e "$TARGET" ] || { echo "ERROR: $TARGET not found" >&2; exit 2; }

WORK=""
cleanup() { [ -n "$WORK" ] && rm -rf "$WORK"; return 0; }
trap cleanup EXIT

case "$TARGET" in
*.app|*.app/)
    APP="${TARGET%/}"
    ;;
*.zip)
    WORK="$(mktemp -d)"
    ditto -x -k "$TARGET" "$WORK"
    APP="$(find "$WORK" -maxdepth 3 -name 'KrevonPlayer.app' -type d | head -1)"
    ;;
*.pkg)
    WORK="$(mktemp -d)"
    pkgutil --expand-full "$TARGET" "$WORK/pkg" >/dev/null
    APP="$(find "$WORK/pkg" -name 'KrevonPlayer.app' -type d | head -1)"
    ;;
*)
    echo "ERROR: expected a .app, .pkg or .zip" >&2; exit 2
    ;;
esac

BIN="${APP:-}/Contents/MacOS/KrevonPlayer"
PLIST="${APP:-}/Contents/Info.plist"
[ -n "${APP:-}" ] && [ -f "$BIN" ] && [ -f "$PLIST" ] || {
    echo "ERROR: no KrevonPlayer.app inside $TARGET" >&2; exit 2; }

FLAVOR="$(plutil -extract KrevonBuildFlavor raw -o - "$PLIST" 2>/dev/null || true)"
# The app's own code: the executable, and in a Debug build the
# KrevonPlayer.debug.dylib beside it. otool lists the classes each one
# defines (this works on a stripped binary too). grep reads to the end
# (no -q): stopping early would break the pipe and, with pipefail, read
# as "not found".
HAS_ADDONS=no
for code in "$APP"/Contents/MacOS/*; do
    [ -f "$code" ] || continue
    if otool -ov "$code" 2>/dev/null | grep -E '^[[:space:]]*name[[:space:]]+0x[0-9a-f]+[[:space:]]+KrevonLocalAddOns$' >/dev/null; then
        HAS_ADDONS=yes
    fi
done

if [ "$HAS_ADDONS" = yes ] || { [ -n "$FLAVOR" ] && [ "$FLAVOR" != plain ]; }; then
    echo "PERSONAL build — do NOT publish: $TARGET"
    echo "  add-ons compiled in: $HAS_ADDONS   KrevonBuildFlavor: ${FLAVOR:-(not set)}"
    exit 1
fi
echo "plain build (no add-ons): $TARGET"
