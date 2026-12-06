#!/bin/bash
# local-addons.sh — put add-on sources into, or take them out of, the
# folder a local build compiles them from.
#
# The app can carry channel add-ons that are not part of this repository
# (Player/KrevonPlayer/AddOns.swift). Their Swift files are compiled from
# Player/KrevonPlayer/LocalAddOns/, which git ignores; a clean checkout
# has no such folder and builds the plain app.
#
#   installer/local-addons.sh stage [FOLDER]   copy the add-on sources in
#   installer/local-addons.sh clear            take out what "stage" put in
#   installer/local-addons.sh status           list what is there
#                                              (exit 0: nothing, 1: something)
#
# FOLDER holds add-ons: every *.swift in FOLDER/mac/ and FOLDER/*/mac/ is
# copied (flat — two files may not share a name). Default: the folder
# $KREVON_LOCAL_ADDONS names, else ../krevon-private-addons beside this
# repository. Only Swift files are copied: anything else in the target's
# folder would be bundled into the app as a resource.
#
# "clear" removes exactly the files "stage" copied (it keeps a list), so
# a file you put there by hand is never deleted — and "status" still
# reports it.

set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$REPO/Player/KrevonPlayer/LocalAddOns"
# The list of what "stage" copied. Kept outside the target's folder
# (installer/build/ is ignored by git) so it can never end up in the app.
LIST="$REPO/installer/build/local-addons.staged"

default_source() {
    if [ -n "${KREVON_LOCAL_ADDONS:-}" ]; then
        echo "$KREVON_LOCAL_ADDONS"
    else
        echo "$REPO/../krevon-private-addons"
    fi
}

present() {   # every file in DEST
    [ -d "$DEST" ] || return 0
    find "$DEST" -type f ! -name '.DS_Store' | sort
}

clear_staged() {
    if [ -f "$LIST" ]; then
        while IFS= read -r name; do
            [ -n "$name" ] && rm -f "$DEST/$name"
        done < "$LIST"
        rm -f "$LIST"
    fi
    [ -d "$DEST" ] || return 0
    rm -f "$DEST/.DS_Store"
    rmdir "$DEST" 2>/dev/null || true
}

case "${1:-}" in
stage)
    SRC="${2:-$(default_source)}"
    [ -d "$SRC" ] || { echo "ERROR: no add-ons folder at $SRC" >&2; exit 1; }
    SRC="$(cd "$SRC" && pwd)"
    clear_staged
    FILES=()
    while IFS= read -r f; do FILES+=("$f"); done < <(
        { find "$SRC/mac" -maxdepth 1 -type f -name '*.swift' 2>/dev/null
          find "$SRC" -mindepth 3 -maxdepth 3 -type f -path '*/mac/*.swift' 2>/dev/null
        } | sort)
    [ "${#FILES[@]}" -gt 0 ] || { echo "ERROR: no Swift files in $SRC/mac or $SRC/*/mac" >&2; exit 1; }
    mkdir -p "$DEST" "$(dirname "$LIST")"
    : > "$LIST"
    for f in "${FILES[@]}"; do
        name="$(basename "$f")"
        if [ -e "$DEST/$name" ]; then
            echo "ERROR: $name is already in $DEST (two add-on files with one name, or one put there by hand)" >&2
            clear_staged
            exit 1
        fi
        cp "$f" "$DEST/$name"
        echo "$name" >> "$LIST"
        echo "  staged $name"
    done
    echo "==> ${#FILES[@]} add-on source file(s) in Player/KrevonPlayer/LocalAddOns/"
    ;;
clear)
    clear_staged
    LEFT="$(present)"
    if [ -n "$LEFT" ]; then
        echo "NOTE: left in place (not put there by 'stage'):"
        echo "$LEFT" | sed 's/^/  /'
    else
        echo "==> Player/KrevonPlayer/LocalAddOns/ is empty"
    fi
    ;;
status)
    FOUND="$(present)"
    if [ -z "$FOUND" ]; then
        echo "no local add-ons (plain build)"
        exit 0
    fi
    echo "local add-ons present:"
    echo "$FOUND" | sed 's/^/  /'
    exit 1
    ;;
*)
    echo "usage: local-addons.sh stage [FOLDER] | clear | status" >&2
    exit 2
    ;;
esac
