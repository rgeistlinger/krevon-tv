#!/bin/bash
# release-server-app.sh — the Mac server app's release files (2026-12-02).
#
#   Server/release-server-app.sh <version> <build> [--arch arm64|x86_64]
#
# For each architecture (both unless --arch says one): build-app.sh, then
# notarize and staple the app, wrap it in an installer package (pkg/: the
# distribution, the pre/postinstall scripts, the welcome and closing
# pages), and sign, notarize and staple the package. The Python, tools,
# Pango and Tesseract for that architecture must be built already
# (build-python.sh, build-tools.sh, build-pango.sh, build-tesseract.sh with
# KREVON_ARCH): this script only assembles and ships.
#
# Output, in build/release/<version>/:
#   Krevon-Server-<version>-mac-apple-silicon.pkg
#   Krevon-Server-<version>-mac-intel.pkg
#   SHA256SUMS
# An installer package, not a disk image (2026-12-02): an app the
# Installer puts in Applications opens without macOS's "downloaded from
# the Internet" question, never runs from a translocated copy, and an
# update quits the running server and starts the new one (pkg/scripts).
# These go on the download page next to the Windows installer
# (Krevon-Server-Setup-<version>.exe, made by windows/server/build.ps1 in
# the server's repository). Nothing is uploaded here.
#
# Notarization uses the notarytool keychain profile installer/notary-profile.sh
# names (NOTARY_PROFILE, or installer/notary-profile.local); the app is signed
# with SIGN_IDENTITY (Developer ID Application), the package with
# INSTALLER_IDENTITY (Developer ID Installer).
#
# Beside the packages: Krevon-Server-<version>-mac-source.tar, the source of
# everything the apps carry beyond Krevon's own code (FFmpeg built with x264,
# so GPL; mpv, Pango, Tesseract, their libraries, CPython): every tarball the
# build scripts fetched, with their SHA256SUMS and the build scripts, from
# KREVON_SERVER_SOURCES (default ../mac-server-sources).
set -euo pipefail

VERSION="${1:-}"; BUILD="${2:-}"
[ -n "$VERSION" ] && [ -n "$BUILD" ] || {
    echo "usage: release-server-app.sh <version> <build> [--arch arm64|x86_64]" >&2; exit 2; }
shift 2
ARCHES=(arm64 x86_64)
while [ $# -gt 0 ]; do
    case "$1" in
        --arch) ARCHES=("$2"); shift ;;
        *) echo "release-server-app.sh: unknown option $1" >&2; exit 2 ;;
    esac
    shift
done

HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../installer/notary-profile.sh"
PROFILE="$NOTARY_PROFILE"
SIGN_IDENTITY="${SIGN_IDENTITY:-Developer ID Application}"
INSTALLER_IDENTITY="${INSTALLER_IDENTITY:-Developer ID Installer}"
OUT="$HERE/build/release/$VERSION"
mkdir -p "$OUT"

notarize() {   # notarize <file>  (zip for an app, the dmg itself)
    local out
    out="$(xcrun notarytool submit "$1" --keychain-profile "$PROFILE" --wait 2>&1)"
    echo "$out" | grep -q "status: Accepted" || {
        echo "$out" >&2; echo "ERROR: notarization of $(basename "$1") was not accepted" >&2; exit 1; }
}

staple() {     # staple <path> — the ticket can take a moment to reach the CDN
    for _ in 1 2 3 4 5 6; do
        xcrun stapler staple "$1" > /dev/null 2>&1 && return 0
        sleep 10
    done
    echo "ERROR: could not staple $1" >&2; exit 1
}

for arch in "${ARCHES[@]}"; do
    case "$arch" in
        arm64) label="apple-silicon" ;;
        x86_64) label="intel" ;;
        *) echo "unknown architecture $arch" >&2; exit 2 ;;
    esac
    echo "==> [$arch] app"
    "$HERE/build-app.sh" --arch "$arch" --version "$VERSION" --build "$BUILD" \
        > "$HERE/build/app-$arch.log" 2>&1 || {
        tail -20 "$HERE/build/app-$arch.log" >&2; exit 1; }
    app="$HERE/build/$arch/Krevon Server.app"

    echo "==> [$arch] notarize the app"
    zip="$HERE/build/$arch/notarize.zip"
    rm -f "$zip"
    ditto -c -k --keepParent "$app" "$zip"
    notarize "$zip"
    staple "$app"
    rm -f "$zip"

    echo "==> [$arch] installer package"
    work="$(mktemp -d)"
    mkdir -p "$work/root/Applications"
    ditto "$app" "$work/root/Applications/Krevon Server.app"
    # Not relocatable: the Installer would otherwise "upgrade" a copy it
    # finds anywhere else (a build folder, a copy in Downloads) instead of
    # putting the app in Applications.
    pkgbuild --analyze --root "$work/root" "$work/component.plist" > /dev/null
    plutil -replace 0.BundleIsRelocatable -bool NO "$work/component.plist"
    plutil -replace 0.BundleOverwriteAction -string upgrade "$work/component.plist"
    pkgbuild --quiet --root "$work/root" --component-plist "$work/component.plist" \
        --identifier tv.krevon.server.pkg --version "$VERSION.$BUILD" \
        --scripts "$HERE/pkg/scripts" --install-location / \
        "$work/KrevonServerComponent.pkg"
    sed -e "s/@ARCH@/$arch/g" -e "s/@VERSION@/$VERSION/g" -e "s/@BUILD@/$BUILD/g" \
        "$HERE/pkg/distribution.xml" > "$work/distribution.xml"
    if grep -n "@[A-Z]*@" "$work/distribution.xml"; then
        echo "ERROR: distribution.xml has a placeholder left" >&2; exit 1
    fi
    pkg="$OUT/Krevon-Server-$VERSION-mac-$label.pkg"
    rm -f "$pkg"
    productbuild --quiet --distribution "$work/distribution.xml" \
        --package-path "$work" --resources "$HERE/pkg/resources" \
        --sign "$INSTALLER_IDENTITY" --timestamp "$pkg"
    rm -rf "$work"
    notarize "$pkg"
    staple "$pkg"
    spctl -a -t install "$pkg" 2>/dev/null || {
        echo "ERROR: Gatekeeper does not accept $pkg" >&2; exit 1; }
    echo "    $(basename "$pkg")  $(du -h "$pkg" | cut -f1)"
done

SOURCES="${KREVON_SERVER_SOURCES:-$HERE/../../mac-server-sources}"
[ -d "$SOURCES" ] || { echo "ERROR: no sources at $SOURCES (KREVON_SERVER_SOURCES)" >&2; exit 1; }
src_tar="$OUT/Krevon-Server-$VERSION-mac-source.tar"
rm -f "$src_tar"
tar -cf "$src_tar" -C "$SOURCES" -s ",^\./,Krevon-Server-$VERSION-mac-source/," .
echo "    $(basename "$src_tar")  $(du -h "$src_tar" | cut -f1)"
( cd "$OUT" && shasum -a 256 Krevon-Server-*.pkg Krevon-Server-*-source.tar > SHA256SUMS )
echo "==> release files in $OUT"
ls -l "$OUT"
