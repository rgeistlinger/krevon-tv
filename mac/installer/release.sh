#!/bin/bash
# release.sh — cut a Sparkle-distributable Krevon Player release.
#
#   ./installer/release.sh 1.0.32                  release + deploy to your master
#   ./installer/release.sh 1.0.32 --release-only   release folder only, no deploy
#
# Each build is made twice, Apple silicon and Intel (build-pkg.sh,
# KREVON_ARCH; 2026-12-02: two downloads, no longer one universal app):
#   KrevonPlayer-<v>-arm64.zip/.pkg   offered on <master>/updates/appcast.xml,
#                                     the feed the Apple silicon build and
#                                     every universal build before it read;
#                                     its item needs arm64 (an Intel Mac on
#                                     an old universal build skips it)
#   KrevonPlayer-<v>-intel.zip/.pkg   offered on <master>/updates/appcast-intel.xml,
#                                     the feed the Intel build reads
#
# Two kinds of build from one run (build-pkg.sh, KREVON_FLAVOR):
#   plain     the app as this repository builds it — the one to publish.
#             Always built. It becomes the release folder for Krevon's
#             release site and is never deployed anywhere by this script.
#   personal  the same version with local add-ons compiled in. Made only
#             when an add-ons folder is found ($KREVON_LOCAL_ADDONS, else
#             ../krevon-private-addons). It goes to YOUR master's update
#             feed, as KrevonPlayer-<v>-<arch>-personal.zip/.pkg, and
#             nowhere else.
# With no add-ons folder — or with KREVON_PLAIN_ONLY=1 — there is one
# build, the plain one, and your master's feed gets it too.
# Only what installer/check-plain-build.sh passes may be published.
#
# Pipeline:
#   1. build-pkg.sh (plain) → signed KrevonPlayer-<v>.pkg; notarytool +
#      stapler on the .pkg; zip + notarize + staple the .app (the
#      Sparkle update), into installer/build/plain/
#   2. sign_update on the plain .zip (EdDSA; private key from the
#      Keychain, generated once via sparkle-bin/generate_keys; public
#      key is SUPublicEDKey in KrevonPlayer-Info.plist), then
#      make-mac-release.sh → installer/build/release/krevon-mac-<v>/,
#      the folder for Krevon's release site (manifest.json with sizes,
#      SHA-256s and the signature, the .zip, the .pkg, SHA256SUMS).
#      Nothing is uploaded; it prints what goes where once the site
#      exists. Every household's Krevon server fetches new versions from
#      there and hands them to its own Macs (decision 2026-11-28).
#   3. the build for your own master's feed: the personal build (step 1
#      again with KREVON_FLAVOR=personal) when there is an add-ons
#      folder, else the plain files of step 1
#   4. sign_update on those .zips + write installer/updates/appcast.xml
#      and appcast-intel.xml
#   5. scp both feeds + the .zips + .pkgs → your master's bind-mounted
#      runtime/updates/, served at /updates/ to your own Macs (skipped
#      with --release-only). A server that holds a hand-placed
#      appcast.xml offers exactly those files and never relays a public
#      build over them (krevon/mac_update_relay.py, source "auto"; set
#      "mac_updates": {"source": "local"} to make it explicit).
#
# The .pkg is the one-time installer: its preinstall clears an app with
# an older identifier and its postinstall hands the bundle to the login
# user. Every update after that is the .zip — Sparkle swaps the app in
# place, with no Installer and no password.
#
# Feed URL is per-player-dynamic (UpdateController derives it from
# the configured masterURL). The enclosure URLs in appcast.xml are
# RELATIVE (decision 2026-11-28): Sparkle 2 resolves them against the
# feed's own address, so each Mac downloads from the same server
# address it asked — LAN IP, name or tunnel — and the pairing token it
# sends with Sparkle's requests never goes to another host.
# KREVON_UPDATE_URL_PREFIX still makes them absolute, if ever needed.

set -euo pipefail

VERSION=""
DEPLOY=1
for arg in "$@"; do
  case "$arg" in
    --release-only) DEPLOY=0 ;;
    -*) echo "release.sh: unknown option $arg" >&2; exit 2 ;;
    *) VERSION="$arg" ;;
  esac
done
[ -n "$VERSION" ] || { echo "usage: release.sh <version> [--release-only]  e.g. release.sh 1.0.32" >&2; exit 2; }

REPO="$(cd "$(dirname "$0")/.." && pwd)"
source "$REPO/installer/notary-profile.sh"
SPARKLE_BIN="$REPO/installer/sparkle-bin"
UPDATES_DIR="$REPO/installer/updates"
# Where the plain build's notarized .zip is made. The folder to publish
# is made from it by make-mac-release.sh (installer/build/release/).
PLAIN_DIR="$REPO/installer/build/plain"

# Which build your master's update feed gets (see the top of this script).
ADDONS_SRC="${KREVON_LOCAL_ADDONS:-$REPO/../krevon-private-addons}"
FEED_FLAVOR="plain"
FEED_SUFFIX=""
if [ -d "$ADDONS_SRC" ] && [ "${KREVON_PLAIN_ONLY:-}" != 1 ]; then
    FEED_FLAVOR="personal"
    FEED_SUFFIX="-personal"
fi

DOWNLOAD_URL_PREFIX="${KREVON_UPDATE_URL_PREFIX:-}"
DOWNLOAD_URL_PREFIX="${DOWNLOAD_URL_PREFIX%/}"
# The architectures each build is made for, and their file-name words.
ARCHES=(arm64 x86_64)
arch_name() { [ "$1" = x86_64 ] && echo intel || echo arm64; }

# Master deploy target: the master's bind-mounted ~/krevon/runtime/updates/
# (→ container /app/runtime/updates → served at /updates/). The ssh login
# and key are required and come only from the environment, so this
# script carries no personal host or key name. Checked here, before
# anything is built.
MASTER_SSH="${KREVON_PROD_SSH:-}"
MASTER_SSH_KEY="${KREVON_PROD_SSH_KEY:-}"
if [ "$DEPLOY" = 1 ]; then
  if [ -z "$MASTER_SSH" ] || [ -z "$MASTER_SSH_KEY" ]; then
    echo "release.sh: set both KREVON_PROD_SSH (the master's ssh login, user@host)" >&2
    echo "            and KREVON_PROD_SSH_KEY (the private key file for that login)," >&2
    echo "            or pass --release-only to make the release folder without deploying." >&2
    exit 1
  fi
  if [ ! -f "$MASTER_SSH_KEY" ]; then
    echo "release.sh: KREVON_PROD_SSH_KEY points at '$MASTER_SSH_KEY', which is not a file" >&2
    exit 1
  fi
fi
# Relative paths are resolved from the ssh login's home directory.
MASTER_UPDATES_DIR="${KREVON_PROD_UPDATES_DIR:-krevon/runtime/updates}"

PBXPROJ="$REPO/Player/KrevonPlayer.xcodeproj/project.pbxproj"

# Sparkle compares CFBundleVersion (sparkle:version) to decide if an
# update is newer. The project historically hardcoded
# CURRENT_PROJECT_VERSION=3 (static) — Sparkle could NEVER tell
# releases apart. Derive a monotonic build number from the marketing
# version: 1.0.35 → 1*10000 + 0*100 + 35 = 10035 (safe while
# minor/patch < 100). Stamp BOTH the build number and the marketing
# string into the pbxproj so the built app + the appcast agree.
IFS='.' read -r _vmaj _vmin _vpat <<< "$VERSION" || true
BUILD_NUM=$(( ${_vmaj:-0} * 10000 + ${_vmin:-0} * 100 + ${_vpat:-0} ))
echo "==> Version stamp: $VERSION (CFBundleVersion=$BUILD_NUM)"
sed -i '' "s/MARKETING_VERSION = [0-9.]*;/MARKETING_VERSION = $VERSION;/g" "$PBXPROJ"
sed -i '' "s/CURRENT_PROJECT_VERSION = [0-9]*;/CURRENT_PROJECT_VERSION = $BUILD_NUM;/g" "$PBXPROJ"

_staple() {  # _staple <path-to-staple> — retries the CDN ticket race
    local target="$1" ok=0
    for attempt in 1 2 3 4 5 6; do
        if xcrun stapler staple "$target"; then ok=1; break; fi
        echo "    staple attempt $attempt failed (ticket not propagated); retry in 20s…"
        sleep 20
    done
    [ "$ok" = 1 ] || { echo "ERROR: stapling $target failed after retries"; exit 1; }
}

# build_flavor <plain|personal> <folder for the notarized .app zip> <arm64|x86_64>
# Builds, notarizes and staples one flavor for one architecture. Leaves
# PKG, APP_BUILT and APP_ZIP naming what it made.
build_flavor() {
    local flavor="$1" out_dir="$2" arch="$3" suffix="" name
    [ "$flavor" = personal ] && suffix="-personal"
    name="$(arch_name "$arch")"
    # Each flavor and architecture has its own build folder (the same
    # ones build-pkg.sh would pick), so no build replaces another's app.
    local derived="${DERIVED_DATA:-/tmp/krevon-pkg-build}-$name$suffix"
    PKG="$REPO/installer/build/KrevonPlayer-$VERSION-$name$suffix.pkg"
    # The signed .app build-pkg.sh produces. Sparkle ships THIS, zipped
    # — not the .pkg.
    APP_BUILT="$derived/Build/Products/Release/KrevonPlayer.app"
    APP_ZIP="$out_dir/KrevonPlayer-$VERSION-$name$suffix.zip"

    # Add-on sources left staged from work in Xcode are taken out first
    # (only the copies "stage" made; build-pkg.sh stages them again for
    # the personal build and refuses the plain one if anything is left).
    bash "$REPO/installer/local-addons.sh" clear >/dev/null

    echo "==> [$flavor $name 1/3] build-pkg.sh ($VERSION)"
    VERSION="$VERSION" \
      KREVON_FLAVOR="$flavor" \
      KREVON_ARCH="$arch" \
      DERIVED_DATA="$derived" \
      KREVON_APP_SIGN_ID="${KREVON_APP_SIGN_ID:-Developer ID Application}" \
      KREVON_INSTALLER_SIGN_ID="${KREVON_INSTALLER_SIGN_ID:-Developer ID Installer}" \
      bash "$REPO/installer/build-pkg.sh"

    [ -f "$PKG" ] || { echo "ERROR: $PKG not produced"; exit 1; }

    echo "==> [$flavor $name 2/3] notarize + staple the bootstrap .pkg"
    # The .pkg is the ONE-TIME installer (asks for a password once —
    # acceptable, it's setup). Its postinstall chowns the bundle to the
    # login user so every subsequent Sparkle .app-zip update is silent.
    xcrun notarytool submit "$PKG" --keychain-profile "$NOTARY_PROFILE" --wait
    _staple "$PKG"
    spctl --assess --type install "$PKG"

    echo "==> [$flavor $name 3/3] zip + notarize + staple the .app (Sparkle artifact)"
    mkdir -p "$out_dir"
    [ -d "$APP_BUILT" ] || { echo "ERROR: signed app not at $APP_BUILT"; exit 1; }
    rm -f "$APP_ZIP"
    # ditto preserves symlinks, xattrs, and the code signature — a
    # plain `zip` would corrupt the bundle's signature.
    ditto -c -k --sequesterRsrc --keepParent "$APP_BUILT" "$APP_ZIP"
    xcrun notarytool submit "$APP_ZIP" --keychain-profile "$NOTARY_PROFILE" --wait
    # Staple the .app itself (you can't staple a zip), then RE-zip the
    # now-stapled bundle so the distributed archive is offline-valid.
    _staple "$APP_BUILT"
    rm -f "$APP_ZIP"
    ditto -c -k --sequesterRsrc --keepParent "$APP_BUILT" "$APP_ZIP"
}

# sign_zip <zip> — sets SIGN_OUT (the enclosure attributes) and
# ED_SIGNATURE (the bare signature) for that file.
sign_zip() {
    SIGN_OUT=$("$SPARKLE_BIN/sign_update" "$1")
    echo "    $SIGN_OUT"
    ED_SIGNATURE="$(printf '%s' "$SIGN_OUT" | sed -n 's/.*sparkle:edSignature="\([^"]*\)".*/\1/p')"
    [ -n "$ED_SIGNATURE" ] || { echo "ERROR: sign_update gave no signature for $1"; exit 1; }
}

# The plain builds first: the ones that may be published. Every file is
# checked to be plain, whatever it is called.
rm -rf "$PLAIN_DIR"
# Indexed like ARCHES (macOS's bash 3.2 has no associative arrays):
# [0] Apple silicon, [1] Intel.
PLAIN_ZIPS=(); PLAIN_PKGS=()
for i in 0 1; do
    arch="${ARCHES[$i]}"
    build_flavor plain "$PLAIN_DIR" "$arch"
    PLAIN_ZIPS[$i]="$APP_ZIP"
    PLAIN_PKGS[$i]="$PKG"
    for artifact in "$APP_ZIP" "$PKG"; do
        bash "$REPO/installer/check-plain-build.sh" "$artifact"
    done
done
# The app's own minimum macOS, so the feed and the release manifest
# say what the build really needs.
MIN_MACOS="$(/usr/libexec/PlistBuddy -c 'Print :LSMinimumSystemVersion' "$APP_BUILT/Contents/Info.plist" 2>/dev/null || true)"
MIN_MACOS="${MIN_MACOS:-15.0}"

echo "==> [release folder] sign the plain updates + make-mac-release.sh"
# The public release: the plain builds' notarized files, described by
# the manifest every Krevon server's Mac update relay reads. Made here,
# never uploaded (make-mac-release.sh says what goes where) and never
# sent to a master. The signatures in the manifest are the plain .zips'
# own — a personal build's signature never gets near this folder.
sign_zip "${PLAIN_ZIPS[0]}"
ARM_SIGNATURE="$ED_SIGNATURE"
sign_zip "${PLAIN_ZIPS[1]}"
KREVON_ED_SIGNATURE="$ARM_SIGNATURE" KREVON_ED_SIGNATURE_INTEL="$ED_SIGNATURE" \
  KREVON_MIN_MACOS="$MIN_MACOS" \
  bash "$REPO/installer/make-mac-release.sh" "$VERSION" "$BUILD_NUM" \
    "${PLAIN_ZIPS[0]}" "${PLAIN_PKGS[0]}" \
    "${PLAIN_ZIPS[1]}" "${PLAIN_PKGS[1]}"

# The builds for your own master's feeds.
mkdir -p "$UPDATES_DIR"
# Purge stale artifacts so the staging dir is just this release.
find "$UPDATES_DIR" -maxdepth 1 \( -name '*.tar.xz' -o -name '*.pkg' -o -name '*.zip' \
     -o -name 'appcast*.xml' \) -delete
FEED_ZIPS=(); FEED_PKGS=()
for i in 0 1; do
    arch="${ARCHES[$i]}"
    if [ "$FEED_FLAVOR" = personal ]; then
        build_flavor personal "$UPDATES_DIR" "$arch"
        KIND=0
        bash "$REPO/installer/check-plain-build.sh" "$APP_ZIP" || KIND=$?
        [ "$KIND" = 1 ] || { echo "ERROR: $APP_ZIP was to be the personal build, but is not"; exit 1; }
        FEED_PKG_SRC="$PKG"
    else
        cp "${PLAIN_ZIPS[$i]}" "$UPDATES_DIR/"
        APP_ZIP="$UPDATES_DIR/$(basename "${PLAIN_ZIPS[$i]}")"
        FEED_PKG_SRC="${PLAIN_PKGS[$i]}"
    fi
    cp "$FEED_PKG_SRC" "$UPDATES_DIR/"   # keep the bootstrap installer downloadable too
    FEED_ZIPS[$i]="$APP_ZIP"
    FEED_PKGS[$i]="$UPDATES_DIR/$(basename "$FEED_PKG_SRC")"
done

# write_feed <index into ARCHES> <feed file>: the .app update for that
# architecture.
# Plain application update — NO sparkle:installationType. Sparkle swaps
# the .app bundle in place; because the .pkg postinstall chowned it to
# the login user, that needs NO admin prompt. The Apple silicon item
# needs arm64: appcast.xml is also read by every universal build from
# before the split, and an Intel Mac among them must never install it.
write_feed() {
    local i="$1" feed="$2" url hw="" arch
    arch="${ARCHES[$1]}"
    sign_zip "${FEED_ZIPS[$i]}"
    url="$(basename "${FEED_ZIPS[$i]}")"
    [ -z "$DOWNLOAD_URL_PREFIX" ] || url="$DOWNLOAD_URL_PREFIX/$url"
    [ "$arch" = arm64 ] && hw="
      <sparkle:hardwareRequirements>arm64</sparkle:hardwareRequirements>"
    cat > "$feed" <<XML
<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">
  <channel>
    <title>Krevon Player</title>
    <item>
      <title>Version $VERSION</title>
      <pubDate>$PUBDATE</pubDate>
      <sparkle:version>$BUILD_NUM</sparkle:version>
      <sparkle:shortVersionString>$VERSION</sparkle:shortVersionString>
      <sparkle:minimumSystemVersion>$MIN_MACOS</sparkle:minimumSystemVersion>$hw
      <enclosure
        url="$url"
        type="application/octet-stream"
        $SIGN_OUT />
    </item>
  </channel>
</rss>
XML
    [ -s "$feed" ] || { echo "ERROR: $feed not written"; exit 1; }
    echo "    $(basename "$feed") written ($BUILD_NUM / $VERSION, $arch)"
}
echo "==> [feed] sign_update + hand-author + sign appcast.xml and appcast-intel.xml ($FEED_FLAVOR builds)"
PUBDATE=$(date -u "+%a, %d %b %Y %H:%M:%S +0000")
write_feed 0 "$UPDATES_DIR/appcast.xml"
write_feed 1 "$UPDATES_DIR/appcast-intel.xml"
# The Mac requires a signed feed (SURequireSignedFeed, 2026-12-04): sign
# both, check them, and never touch them again (the signature covers
# every byte; the master serves a hand-placed feed as it is).
for feed in "$UPDATES_DIR/appcast.xml" "$UPDATES_DIR/appcast-intel.xml"; do
    "$SPARKLE_BIN/sign_update" --disable-signing-warning "$feed" >/dev/null \
        || { echo "ERROR: sign_update could not sign $feed"; exit 1; }
    "$SPARKLE_BIN/sign_update" --verify "$feed" >/dev/null 2>&1 \
        || { echo "ERROR: $feed does not verify after signing"; exit 1; }
done

FEED_FILES=("$UPDATES_DIR/appcast.xml" "$UPDATES_DIR/appcast-intel.xml")
for i in 0 1; do FEED_FILES+=("${FEED_ZIPS[$i]}" "${FEED_PKGS[$i]}"); done
FEED_NAMES=()
for f in "${FEED_FILES[@]}"; do FEED_NAMES+=("$(basename "$f")"); done
if [ "$DEPLOY" = 1 ]; then
  echo "==> [deploy] $FEED_FLAVOR builds to master runtime/updates/"
  # The master's runtime/updates is bind-mounted + owned by the container
  # UID (1026), so the SSH user can't scp straight into it. Stage to /tmp,
  # then sudo-move into place + restore container ownership. (The SSH user
  # needs passwordless sudo on the master.)
  scp -O -i "$MASTER_SSH_KEY" "${FEED_FILES[@]}" "$MASTER_SSH:/tmp/"
  MOVES=""
  for n in "${FEED_NAMES[@]}"; do
    MOVES="$MOVES sudo mv '/tmp/$n' '$MASTER_UPDATES_DIR/' && sudo chown 1026:users '$MASTER_UPDATES_DIR/$n' &&"
  done
  ssh -i "$MASTER_SSH_KEY" -o IdentitiesOnly=yes "$MASTER_SSH" "
    sudo mkdir -p '$MASTER_UPDATES_DIR' && $MOVES true"
else
  echo "==> [deploy] skipped (--release-only)"
fi

echo "==> done"
echo
if [ "$DEPLOY" = 1 ]; then
  echo "==> Release $VERSION live on your master ($FEED_FLAVOR builds on the feeds)."
  echo "    Feeds:     <master>/updates/appcast.xml (Apple silicon), appcast-intel.xml (Intel)"
  echo "               (paired Macs and admins only)"
  for i in 0 1; do
  echo "    $(arch_name "${ARCHES[$i]}"):   <master>/updates/$(basename "${FEED_ZIPS[$i]}")  (silent .app swap)"
  echo "               <master>/updates/$(basename "${FEED_PKGS[$i]}")  (one-time install)"
  done
  echo "    Self-update is now passwordless + remote-only."
else
  echo "==> Release $VERSION built ($FEED_FLAVOR builds for the feeds); no master was changed."
fi
echo "    Release folder for the site (plain build): $REPO/installer/build/release/krevon-mac-$VERSION"
if [ "$FEED_FLAVOR" = personal ]; then
    echo
    echo "    The feed files carry the PERSONAL build (add-ons compiled in): never publish them."
    echo "    Before publishing any file: installer/check-plain-build.sh <file>"
fi
