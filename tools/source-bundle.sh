#!/usr/bin/env bash
# source-bundle.sh — the source of everything inside a Krevon server image.
#
#   tools/source-bundle.sh <image> <output-folder> [krevon-source.tar.gz]
#
# The image holds GPL and LGPL software (FFmpeg, mpv, x264, glibc and
# many more). Whoever hands the image to someone else has to be able to
# hand over the source of exactly those versions too — without counting
# on Debian or the Python package index still having them years later.
# So the source is collected once, when the release is made, and kept
# with it (release review 2026-11-28).
#
# What it collects into <output-folder>:
#   krevon/     Krevon's own source (the tar.gz given as third argument;
#               tools/release-server.sh passes the commit it built)
#   debian/     the Debian source package of every package installed in
#               the image, at the installed version
#   python/     the source distribution of every Python package installed
#   cpython/    the source of the Python interpreter
#   licences/   every licence text in the image
#   COMPONENTS.tsv   every component: kind, name, version, licence, files
#   README.txt       what is here — and what could NOT be established
#
# How: in throw-away containers made from the image itself, so that the
# package lists are the image's own and nothing is installed on this
# machine. The containers download from Debian's archive (and, for
# versions the archive has replaced since, from snapshot.debian.org),
# from the Python package index and from python.org. Nothing is built.
#
# Safe to run again: files already fetched and intact are kept.
#
# KREVON_BUNDLE_CONTAINER names the containers (default
# krevon-source-bundle).
set -euo pipefail

IMAGE="${1:?usage: source-bundle.sh <image> <output-folder> [krevon-source.tar.gz]}"
OUT="${2:?usage: source-bundle.sh <image> <output-folder> [krevon-source.tar.gz]}"
KREVON_SOURCE="${3:-}"
NAME="${KREVON_BUNDLE_CONTAINER:-krevon-source-bundle}"
HERE="$(cd "$(dirname "$0")" && pwd)"

mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"
mkdir -p "$OUT/debian" "$OUT/python" "$OUT/licences" "$OUT/krevon"
START="$(date +%s)"

echo "==> Source bundle for $IMAGE in $OUT"

# --- Debian --------------------------------------------------------------
# As root inside the container (apt needs it); the files are handed to
# the user running this script before the container ends.
echo "==> [1/4] Debian source packages (the long step: a few GB)"
docker run --rm -i --name "$NAME-debian" --user 0:0 \
    -e HOST_OWNER="$(id -u):$(id -g)" -v "$OUT:/out" --entrypoint sh "$IMAGE" -s <<'IN_CONTAINER'
set -u
trap 'chown -R "$HOST_OWNER" /out' EXIT
cd /out/debian
# The image's own package sources, asked for source instead of binaries.
for f in /etc/apt/sources.list.d/*.sources; do
    sed 's/^Types: deb$/Types: deb-src/' "$f" > "/etc/apt/sources.list.d/src-$(basename "$f")"
done
apt-get update -qq </dev/null 2>/out/debian-fetch.log || { echo "apt-get update failed: see debian-fetch.log"; exit 1; }
dpkg-query -W -f '${source:Package}=${source:Version}\n' | sort -u > /out/debian-packages.txt
dpkg-query -W -f '${Package}\t${Version}\t${source:Package}\t${source:Version}\n' | sort > /out/debian-installed.tsv
total="$(wc -l < /out/debian-packages.txt)"
: > /out/debian-retry.txt
n=0
while read -r spec; do
    n=$((n + 1))
    name="${spec%%=*}"
    # Already here from an earlier run?
    if ls "/out/debian/${name}_"*.dsc >/dev/null 2>&1 && grep -qxF "$spec" /out/debian-fetched.txt 2>/dev/null; then
        continue
    fi
    if apt-get source --download-only -qq "$spec" </dev/null >>/out/debian-fetch.log 2>&1; then
        echo "$spec" >> /out/debian-fetched.txt
        printf '  debian  %3d/%s  %s\n' "$n" "$total" "$spec"
    else
        echo "$spec" >> /out/debian-retry.txt
        printf '  debian  %3d/%s  %s  (not in the live archive any more)\n' "$n" "$total" "$spec"
    fi
done < /out/debian-packages.txt
IN_CONTAINER

# Versions the live archive has replaced: Debian's snapshot service
# keeps every version ever published.
: > "$OUT/debian-missing.txt"
if [ -s "$OUT/debian-retry.txt" ]; then
    echo "==> [1/4] $(wc -l < "$OUT/debian-retry.txt" | tr -d ' ') older version(s) from snapshot.debian.org"
    docker run --rm -i --name "$NAME-snapshot" --user "$(id -u):$(id -g)" -v "$OUT:/out" \
        --entrypoint python3 "$IMAGE" - debian-snapshot /out /out/debian-retry.txt < "$HERE/source_bundle_collect.py"
fi

# --- Python --------------------------------------------------------------
echo "==> [2/4] Python source distributions"
docker run --rm -i --name "$NAME-python" --user "$(id -u):$(id -g)" -v "$OUT:/out" \
    --entrypoint python3 "$IMAGE" - python /out < "$HERE/source_bundle_collect.py"

# --- Licence texts -------------------------------------------------------
echo "==> [3/4] Licence texts"
docker run --rm -i --name "$NAME-licences" --network none --user "$(id -u):$(id -g)" -v "$OUT:/out" \
    --entrypoint sh "$IMAGE" -s <<'IN_CONTAINER'
set -e
cd /
find usr/share/doc -name copyright | sort | tar -czf /out/licences/debian-copyright.tar.gz -T -
find usr/local/lib -path '*-info/*' \( -iname 'LICEN[CS]E*' -o -iname 'COPYING*' -o -iname 'NOTICE*' \
     -o -iname 'AUTHORS*' -o -ipath '*/licenses/*' \) -type f | sort \
    | tar -czf /out/licences/python-licences.tar.gz -T -
for f in LICENSE NOTICE THIRD_PARTY_NOTICES.md SOURCE.md; do
    [ -f "/app/$f" ] && cp "/app/$f" /out/licences/
done
# One line per Debian package: its name, version and the licences its
# copyright file names (the machine-readable "License:" fields).
while IFS="$(printf '\t')" read -r pkg ver src srcver; do
    lic="$(sed -n 's/^License:[[:space:]]*//p' "/usr/share/doc/$pkg/copyright" 2>/dev/null | sort -u | tr '\n' ';' | cut -c 1-200)"
    printf 'debian\t%s\t%s\t%s\tdebian/%s_*\t\n' "$pkg" "$ver" "${lic:-see licences/debian-copyright.tar.gz}" "$src"
done < /out/debian-installed.tsv > /out/debian-components.tsv
IN_CONTAINER

# --- Krevon itself -------------------------------------------------------
if [ -n "$KREVON_SOURCE" ]; then
    cp "$KREVON_SOURCE" "$OUT/krevon/"
elif git -C "$HERE/.." rev-parse --git-dir >/dev/null 2>&1; then
    git -C "$HERE/.." archive --format=tar.gz --prefix=krevon/ -o "$OUT/krevon/krevon-$(git -C "$HERE/.." rev-parse --short HEAD).tar.gz" HEAD
fi
KREVON_FILE="$(ls "$OUT/krevon" | head -n 1)"

# --- The list and the README --------------------------------------------
echo "==> [4/4] Component list and README"
{
    printf 'kind\tname\tversion\tlicence\tfiles\tnote\n'
    printf 'krevon\tKrevon server\t%s\tMPL-2.0\tkrevon/%s\t\n' "$(docker image inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$IMAGE" | sed -n 's/^KREVON_BUILD=//p')" "$KREVON_FILE"
    printf 'cpython\tCPython\t%s\tPSF-2.0\tcpython/%s\t\n' "$(ls "$OUT/cpython" 2>/dev/null | sed -n 's/^Python-\(.*\)\.tar\.xz$/\1/p' | head -n 1)" "$(ls "$OUT/cpython" 2>/dev/null | head -n 1)"
    cat "$OUT/debian-components.tsv" "$OUT/python-components.tsv"
} > "$OUT/COMPONENTS.tsv"

DEB_TOTAL="$(wc -l < "$OUT/debian-packages.txt" | tr -d ' ')"
DEB_MISSING="$(wc -l < "$OUT/debian-missing.txt" | tr -d ' ')"
PY_TOTAL="$(wc -l < "$OUT/python-components.tsv" | tr -d ' ')"
PY_MISSING="$(grep -vc '^CPython' "$OUT/python-missing.tsv" || true)"
PY_NOSOURCE="$(grep -c 'NO SOURCE' "$OUT/python-components.tsv" || true)"
{
    cat <<EOF
Source bundle for the Krevon server image $IMAGE
Build: $(docker image inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$IMAGE" | sed -n 's/^KREVON_BUILD=//p')
Collected: $(date -u +%Y-%m-%dT%H:%M:%SZ)

This is the source code of what is inside that image, at the versions
that are inside it. See SOURCE.md in licences/ for what this is for.

  krevon/      Krevon's own source at the commit the image was built from
  debian/      Debian source packages: $((DEB_TOTAL - DEB_MISSING)) of $DEB_TOTAL
               (.dsc + .orig tarball + Debian's changes, as Debian publishes them)
  python/      Python source distributions: $((PY_TOTAL - PY_MISSING)) of $PY_TOTAL packages have a file here
  cpython/     the Python interpreter's source
  licences/    licence texts: Krevon's, every Debian package's copyright
               file, every Python package's licence files
  COMPONENTS.tsv   every component with version, licence and file

WHAT IS NOT HERE, OR NOT ESTABLISHED
====================================
EOF
    if [ "$DEB_MISSING" != 0 ]; then
        echo
        echo "Debian source packages that could not be fetched (neither from the live"
        echo "archive nor from snapshot.debian.org):"
        sed 's/^/  /' "$OUT/debian-missing.txt"
    else
        echo
        echo "Debian: nothing missing. Every installed package's source package is in debian/."
    fi
    echo
    if [ -s "$OUT/python-missing.tsv" ]; then
        echo "Python packages (and the interpreter) with no file in this bundle:"
        awk -F'\t' '{printf "  %s %s: %s  (%s)\n", $1, $2, $3, $4}' "$OUT/python-missing.tsv"
    else
        echo "Python: every installed package has a file in python/."
    fi
    if [ "$PY_NOSOURCE" != 0 ]; then
        echo
        echo "Python packages that publish NO source distribution (the wheel is kept in"
        echo "python/NOT-SOURCE/ instead; get the source from the project itself):"
        grep 'NO SOURCE' "$OUT/python-components.tsv" | awk -F'\t' '{printf "  %s %s\n", $2, $3}'
    fi
    echo
    cat <<'EOF'
Libraries and programs that Python wheels carry INSIDE them
-----------------------------------------------------------
Some Python packages are installed as ready-built "wheels" that contain
compiled copies of other projects' libraries. For these, python/ holds
the source of the PACKAGE (its own code and its build recipe). It does
NOT hold the source of the embedded libraries, and their exact versions
could not be established automatically: a wheel does not record them.
The file names below (they carry each library's version number) and the
package's build recipe are the starting point. The Debian source
packages in debian/ are the same projects but not necessarily the same
versions.

EOF
    if [ -s "$OUT/embedded-native.tsv" ]; then
        awk -F'\t' '{printf "  %s %s embeds:\n", $1, $2; n = split($3, a, " "); for (i = 1; i <= n; i++) printf "      %s\n", a[i]}' "$OUT/embedded-native.tsv"
    else
        echo "  (none found)"
    fi
    cat <<'EOF'

Known cases (THIRD_PARTY_NOTICES.md says what each is licensed under):
  opencv-python   FFmpeg (LGPL build), Qt 5, OpenSSL, libvpx, libaom and
                  more. The package's source distribution contains the
                  Docker recipes that name the versions it was built
                  from. Their source tarballs are NOT in this bundle.
  numpy, pillow   OpenBLAS, libgfortran/libquadmath (GCC runtime), image
                  libraries. Versions as in the file names. Their source
                  tarballs are NOT in this bundle.

If you need the source of one of these at the exact embedded version and
cannot get it from the project, ask through Krevon's project page.
EOF
} > "$OUT/README.txt"

rm -f "$OUT/debian-retry.txt" "$OUT/debian-components.tsv"
echo "==> Done in $(( $(date +%s) - START )) s: $(du -sh "$OUT" | awk '{print $1}') in $OUT"
echo "    Debian: $((DEB_TOTAL - DEB_MISSING))/$DEB_TOTAL source packages; Python: $((PY_TOTAL - PY_MISSING))/$PY_TOTAL packages"
if [ "$DEB_MISSING" != 0 ] || [ -s "$OUT/python-missing.tsv" ]; then
    echo "    INCOMPLETE: see \"WHAT IS NOT HERE\" in $OUT/README.txt"
    exit 3
fi
