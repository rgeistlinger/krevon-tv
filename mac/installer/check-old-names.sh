#!/bin/bash
# check-old-names.sh — fail if any tracked file names the project Krevon
# was forked from, outside the one credit sentence the licence requires
# (README.md). Run from anywhere:
#
#   ./installer/check-old-names.sh
#
# Exit 0 = clean; exit 1 = lists each offending file:line.
set -euo pipefail
cd "$(dirname "$0")/.."

# Built from pieces so this script does not match itself.
PATTERN="f""s42|field ?station|f""stv"
CREDIT_LINE="Krevon started out as a fork of Shane Mason's open-source"

hits="$(git grep -n -I -i -E "$PATTERN" -- . ':!installer/check-old-names.sh' \
  | grep -v -E "^README\.md:" || true)"
readme_hits="$(git grep -n -I -i -E "$PATTERN" -- README.md \
  | grep -v -F "$CREDIT_LINE" || true)"
names="$(git ls-files | grep -i -E "$PATTERN" || true)"

if [ -n "$hits$readme_hits$names" ]; then
  echo "Old project name found outside the thank-you:" >&2
  [ -n "$hits" ] && echo "$hits" >&2
  [ -n "$readme_hits" ] && echo "$readme_hits" >&2
  [ -n "$names" ] && echo "file names:" >&2 && echo "$names" >&2
  exit 1
fi

# The owner's own server address stays out of every file and build
# (decision 2026-11-28). Built from pieces, like the pattern above.
HOME_ADDR="home""\\.krevon""\\.tv"
home_hits="$(git grep -n -I -i -E "$HOME_ADDR" -- . || true)"
if [ -n "$home_hits" ]; then
  echo "The owner's own server address found:" >&2
  echo "$home_hits" >&2
  exit 1
fi
echo "No old project names outside the thank-you, and no home address."
