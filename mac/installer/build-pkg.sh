#!/bin/bash
# build-pkg.sh — Produce a signed .pkg installer for Krevon Player.
#
# Output: installer/build/KrevonPlayer-<version>-<arm64|intel>.pkg
#
# One architecture per build (2026-12-02: the player ships as an Apple
# silicon and an Intel download, no longer one universal app), chosen
# with KREVON_ARCH:
#   arm64    (default) Apple silicon. Every binary arm64 only; the app
#            reads <server>/updates/appcast.xml.
#   x86_64   Intel. Every binary x86_64 only; the app reads
#            <server>/updates/appcast-intel.xml, and says
#            LSRequiresNativeExecution so on Apple silicon it refuses to
#            run under Rosetta (which macOS 28 removes).
# The video engine (Vendor/Engine, tools/build-engine.sh) and Sparkle
# stay universal in the repository; each build keeps only its own slice.
#
# Two-stage Apple-canonical build:
#   1. pkgbuild     — wraps the .app + post-install script into a
#                     component package
#   2. productbuild — wraps the component pkg with installer chrome
#                     (welcome / readme / version gate)
#
# Signing: if KREVON_INSTALLER_SIGN_ID is set in the environment,
# the .pkg is signed with that Developer ID Installer certificate.
# Otherwise it ships unsigned (Gatekeeper will warn the user; fine
# for development + close-loop distribution to your own machines).
#
# Notarization is a separate step (notarytool) — not part of this
# script; do it manually when shipping to anyone outside the lab.
#
# Two kinds of build, chosen with KREVON_FLAVOR:
#   plain     (default) the app as this repository builds it. Refused
#             while anything is in Player/KrevonPlayer/LocalAddOns/.
#             Output: KrevonPlayer-<version>-<arm64|intel>.pkg
#   personal  the same app with the add-on sources of a local folder
#             compiled in (installer/local-addons.sh puts them in for
#             the build and takes them out again). For your own
#             machines only — never publish it.
#             Output: KrevonPlayer-<version>-<arm64|intel>-personal.pkg
# Each build is marked in its Info.plist (KrevonBuildFlavor) and checked
# before packaging; installer/check-plain-build.sh tells the two apart
# afterwards, whatever a file has been renamed to.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BUILD_DIR="$SCRIPT_DIR/build"
SCRATCH="$BUILD_DIR/scratch"

VERSION="${VERSION:-1.0.0}"
FLAVOR="${KREVON_FLAVOR:-plain}"
case "$FLAVOR" in
    plain)    SUFFIX="" ;;
    personal) SUFFIX="-personal" ;;
    *) echo "ERROR: KREVON_FLAVOR must be 'plain' or 'personal' (got '$FLAVOR')" >&2; exit 2 ;;
esac
ARCH="${KREVON_ARCH:-arm64}"
case "$ARCH" in
    arm64)  ARCH_NAME="arm64" ;;
    x86_64) ARCH_NAME="intel" ;;
    *) echo "ERROR: KREVON_ARCH must be 'arm64' or 'x86_64' (got '$ARCH')" >&2; exit 2 ;;
esac
APP_NAME="KrevonPlayer"
APP_BUNDLE_ID="tv.krevon.player"
PKG_BUNDLE_ID="tv.krevon.player.pkg"
DERIVED="${DERIVED_DATA:-/tmp/krevon-pkg-build-$ARCH_NAME$SUFFIX}"
APP_BUILT="$DERIVED/Build/Products/Release/$APP_NAME.app"
COMPONENT_PKG="$BUILD_DIR/KrevonPlayerComponent.pkg"
FINAL_PKG="$BUILD_DIR/$APP_NAME-$VERSION-$ARCH_NAME$SUFFIX.pkg"

# Optional signing identities. Set in env to enable.
APP_SIGN_ID="${KREVON_APP_SIGN_ID:-}"               # "Developer ID Application: ..."
PKG_SIGN_ID="${KREVON_INSTALLER_SIGN_ID:-}"         # "Developer ID Installer: ..."

mkdir -p "$BUILD_DIR" "$SCRATCH"
rm -rf "$SCRATCH"/* "$COMPONENT_PKG" "$FINAL_PKG"

# Add-ons: in for a personal build (and out again when this script ends,
# however it ends), and provably absent for the plain one.
if [ "$FLAVOR" = personal ]; then
    echo "==> Personal build: staging local add-ons"
    trap 'bash "$SCRIPT_DIR/local-addons.sh" clear >/dev/null || true' EXIT
    bash "$SCRIPT_DIR/local-addons.sh" stage
elif ! bash "$SCRIPT_DIR/local-addons.sh" status >/dev/null; then
    echo "ERROR: Player/KrevonPlayer/LocalAddOns/ is not empty; the plain build must not" >&2
    echo "       carry add-ons. See: installer/local-addons.sh status   (and: clear)" >&2
    exit 1
fi

echo "==> Building Release app, $FLAVOR, $ARCH (DERIVED=$DERIVED)"
cd "$REPO_ROOT/Player"
# When Developer ID Application identity is set, build directly with
# it so the .app is notarization-ready out of the gate. Otherwise
# Xcode picks the default Apple Development identity (fine for
# local installs, rejected by notarytool).
XCB_SIGN_ARGS=()
if [ -n "$APP_SIGN_ID" ]; then
    XCB_SIGN_ARGS+=(
        CODE_SIGN_IDENTITY="$APP_SIGN_ID"
        CODE_SIGN_STYLE=Manual
        DEVELOPMENT_TEAM=VW5CBW8GBR
        OTHER_CODE_SIGN_FLAGS="--timestamp"
    )
fi
# This build's architecture only (ARCHS overrides the target's
# "arm64 x86_64"). Naming the generic macOS destination keeps xcodebuild
# from warning "Using the first of multiple matching destinations".
xcodebuild -scheme "$APP_NAME" \
    -configuration Release \
    -destination 'generic/platform=macOS' \
    -derivedDataPath "$DERIVED" \
    ARCHS="$ARCH" ONLY_ACTIVE_ARCH=NO \
    "${XCB_SIGN_ARGS[@]}" \
    clean build \
    | tail -25

if [ ! -d "$APP_BUILT" ]; then
    echo "ERROR: built app not found at $APP_BUILT" >&2
    exit 1
fi

# Step 0a: strip iOS-flavored Info.plist keys.
#
# The Xcode project descended from a multi-platform App template
# and Xcode keeps emitting UIApplicationSupportsIndirectInputEvents
# and UIStatusBarStyle into the macOS Info.plist (with empty/false
# defaults) even though our INFOPLIST_KEY_ entries are SDK-scoped
# to iphoneos. On a fresh macOS install with no Rosetta, Installer.app
# treats the presence of any UI* key as a "Designed for iPad" hint
# and prompts the user to install Rosetta (which carries the iOS-on-
# Mac runtime support layer). Krevon Player is native macOS only —
# delete these keys so Installer leaves Rosetta out of it.
INFO_PLIST="$APP_BUILT/Contents/Info.plist"
if [ -f "$INFO_PLIST" ]; then
    echo "==> Stripping iOS-flavored keys from Info.plist"
    for key in UIApplicationSupportsIndirectInputEvents UIStatusBarStyle \
               UISupportedInterfaceOrientations UISupportedInterfaceOrientations~ipad \
               UISupportedInterfaceOrientations~iphone UILaunchScreen \
               UIApplicationSceneManifest; do
        plutil -remove "$key" "$INFO_PLIST" 2>/dev/null || true
    done

    # Inject NSBonjourServices. macOS Sequoia tightened Local Network
    # permission: NWBrowser-based prompts only fire reliably for service
    # types declared in this array. Without it, the wizard's "Grant"
    # button on the Local Network row appears to do nothing — there is
    # no system prompt and the user is stuck. Declare the service types
    # Krevon Player actually browses (master + http for compatibility).
    plutil -remove NSBonjourServices "$INFO_PLIST" 2>/dev/null || true
    plutil -insert NSBonjourServices -array "$INFO_PLIST"
    plutil -insert NSBonjourServices.0 -string "_krevon._tcp" "$INFO_PLIST"
    plutil -insert NSBonjourServices.1 -string "_http._tcp" "$INFO_PLIST"

    # Say which kind of build this is (see the top of this script).
    plutil -remove KrevonBuildFlavor "$INFO_PLIST" 2>/dev/null || true
    plutil -insert KrevonBuildFlavor -string "$FLAVOR" "$INFO_PLIST"

    # Which Mac it is for. The Intel build refuses Rosetta: on Apple
    # silicon it would run slowly and stop working with macOS 28 — the
    # Apple silicon download is the one to use there.
    for key in LSRequiresNativeExecution LSArchitecturePriority; do
        plutil -remove "$key" "$INFO_PLIST" 2>/dev/null || true
    done
    if [ "$ARCH" = x86_64 ]; then
        plutil -insert LSRequiresNativeExecution -bool YES "$INFO_PLIST"
    else
        plutil -insert LSArchitecturePriority -json '["arm64"]' "$INFO_PLIST"
    fi
fi

# The build must be what it is about to be named: a plain build with
# add-ons in it, or a personal one without, stops here.
KIND=0
bash "$SCRIPT_DIR/check-plain-build.sh" "$APP_BUILT" || KIND=$?
if [ "$FLAVOR" = plain ] && [ "$KIND" != 0 ]; then
    echo "ERROR: this was to be the plain build, but it carries add-ons (or could not be read)." >&2
    exit 1
fi
if [ "$FLAVOR" = personal ] && [ "$KIND" != 1 ]; then
    echo "ERROR: this was to be the personal build, but no add-on was compiled in." >&2
    exit 1
fi

# Step 0b: strip non-MACOS LC_BUILD_VERSION tags from every dylib.
#
# Xcode bundles libswiftCompatibilitySpan.dylib as a weak-linked
# Swift backward-compat shim. It carries TWO LC_BUILD_VERSION load
# commands — MACOS + MACCATALYST — and Installer.app reads the
# MACCATALYST tag as "this app uses iOS-on-Mac runtime support",
# which on a clean macOS install triggers the Rosetta install
# prompt (Rosetta carries that runtime). Krevon Player is native
# macOS, no Catalyst — strip the MACCATALYST tag from anything in
# the bundle that has one. Idempotent: if no MACCATALYST tag,
# vtool returns 1 and we ignore it.
echo "==> Stripping non-MACOS platform tags"
PLATFORM_FIXED=0
strip_nonmacos_platforms() {
    local target="$1"
    local plats
    plats=$(vtool -show-build "$target" 2>/dev/null | awk '/platform/ {print $2}' | sort -u)
    [ -z "$plats" ] && return
    for plat in $plats; do
        [ "$plat" = "MACOS" ] && continue
        chmod u+w "$target" 2>/dev/null || true
        # vtool uses lowercase platform names on the command line.
        local lc
        lc=$(echo "$plat" | tr '[:upper:]' '[:lower:]')
        if vtool -remove-build-version "$lc" -output "$target" "$target" >/dev/null 2>&1; then
            PLATFORM_FIXED=$((PLATFORM_FIXED + 1))
            echo "    stripped $plat from $(basename "$target")"
        fi
    done
}
while IFS= read -r -d '' bin; do
    strip_nonmacos_platforms "$bin"
done < <(find "$APP_BUILT/Contents" -type f \( -name '*.dylib' -o -name '*.so' \) -print0)
strip_nonmacos_platforms "$APP_BUILT/Contents/MacOS/${APP_NAME}"
echo "==> Stripped $PLATFORM_FIXED non-MACOS platform tags"

# Step 0c: one architecture, everywhere in the bundle.
#
# The vendored engine and Sparkle come universal; the Swift shims carry
# arm64e too. Each binary keeps only this build's slice (lipo -thin), so
# the Apple silicon app has no Intel code at all — macOS 27 warns about
# any ("will not open in macOS 28") — and the Intel app none it can't
# run. Then every Mach-O file must be exactly this architecture, built
# for macOS 15.0 or older.
echo "==> Keeping only the $ARCH slice of every binary"
THINNED=0
while IFS= read -r -d '' bin; do
    file -b "$bin" | grep -q 'Mach-O' || continue
    archs=" $(lipo -archs "$bin" 2>/dev/null) "
    [ "$archs" = " $ARCH " ] && continue
    case "$archs" in
        *" $ARCH "*)
            chmod u+w "$bin" 2>/dev/null || true
            lipo -thin "$ARCH" "$bin" -output "$bin.thin" && mv "$bin.thin" "$bin"
            THINNED=$((THINNED + 1)) ;;
    esac
done < <(find "$APP_BUILT/Contents" -type f -print0)
echo "==> Thinned $THINNED binaries"

echo "==> Verifying every binary is $ARCH only (macOS 15.0)"
WRONG_ARCH=""
while IFS= read -r -d '' bin; do
    file -b "$bin" | grep -q 'Mach-O' || continue
    archs="$(lipo -archs "$bin" 2>/dev/null)"
    if [ "$archs" != "$ARCH" ]; then
        WRONG_ARCH="$WRONG_ARCH\n  $bin: $archs (want $ARCH only)"
        continue
    fi
    minos=$(otool -l "$bin" 2>/dev/null \
        | awk '/cmd LC_BUILD_VERSION/ {b=1} b && $1=="minos" {print $2; exit}')
    [ -z "$minos" ] && minos=$(otool -l "$bin" 2>/dev/null \
        | awk '/cmd LC_VERSION_MIN_MACOSX/ {b=1} b && $1=="version" {print $2; exit}')
    if [ -z "$minos" ] || [ "$(printf '%s\n15.0\n' "$minos" | sort -V | tail -1)" != "15.0" ]; then
        WRONG_ARCH="$WRONG_ARCH\n  $bin: minimum macOS '$minos', want 15.0 or older"
    fi
done < <(find "$APP_BUILT/Contents" -type f -print0)
if [ -n "$WRONG_ARCH" ]; then
    printf "==> ERROR: not a clean %s build:%b\n" "$ARCH" "$WRONG_ARCH"
    exit 1
fi
echo "==> Every binary is $ARCH only, for macOS 15.0"

# Step A: the video engine is self-contained. tools/build-engine.sh
# builds it with install names @rpath/<name> and links nothing but
# macOS's own libraries, so nothing is rewritten here any more (until
# 2026-11 the engine was MacPorts' and its /opt/local paths were patched
# at this point). Fail loudly if anything in the bundle still names a
# library by an absolute path outside macOS.
MAIN_BIN="$APP_BUILT/Contents/MacOS/${APP_NAME}"
# The libraries a binary loads (one architecture per build since the
# split, 2026-12-02).
deps_of() {   # <file> <arch>
    otool -arch "$2" -L "$1" 2>/dev/null | awk 'NR>1 && /^\t/ {print $1}'
}
echo "==> Verifying no binary depends on a library outside the bundle and macOS"
FOREIGN_LIST=""
check_foreign() {
    local target="$1" ref a
    for a in "$ARCH"; do
    for ref in $(deps_of "$target" "$a"); do
        case "$ref" in
            @rpath/*|@loader_path/*|@executable_path/*|/usr/lib/*|/System/Library/*) ;;
            *) FOREIGN_LIST="$FOREIGN_LIST\n  $target ($a) → $ref" ;;
        esac
    done
    done
}
check_foreign "$MAIN_BIN"
while IFS= read -r -d '' dylib; do
    check_foreign "$dylib"
done < <(find "$APP_BUILT/Contents" -type f \( -name '*.dylib' -o -name '*.so' \) -print0)
if [ -n "$FOREIGN_LIST" ]; then
    printf "==> ERROR: dependencies outside the bundle and macOS:%b\n" "$FOREIGN_LIST"
    exit 1
fi
echo "==> Only bundled and macOS libraries are referenced"

# Final sanity check — fail loudly if any @rpath ref in the main
# binary or any vendored dylib points at a file that's not in
# Frameworks/. Catches a missing library BEFORE the user hits it on
# the mini.
echo "==> Verifying every @rpath dependency resolves"
MISSING_LIST=""
check_target() {
    local target="$1"
    for ref in $(deps_of "$target" "$ARCH" | grep '^@rpath/' | sort -u || true); do
        n="${ref#@rpath/}"
        if [ ! -e "$APP_BUILT/Contents/Frameworks/$n" ]; then
            MISSING_LIST="$MISSING_LIST\n  $target → $n"
        fi
    done
}
check_target "$MAIN_BIN"
while IFS= read -r -d '' dylib; do
    check_target "$dylib"
done < <(find "$APP_BUILT/Contents" -type f -name '*.dylib' -print0)
if [ -n "$MISSING_LIST" ]; then
    printf "==> ERROR: missing @rpath dependencies:%b\n" "$MISSING_LIST"
    exit 1
fi
echo "==> All @rpath dependencies resolve"

# Duplicate LC_LOAD_DYLIB detection. dyld 1.0 (macOS Sonoma+)
# refuses to load any binary that lists the same dylib path twice
# in its load commands (it caught a rewritten MacPorts library once).
echo "==> Verifying no duplicate LC_LOAD_DYLIB entries"
DUP_LIST=""
check_dups() {
    local target="$1"
    local dups
    dups=$(deps_of "$target" "$ARCH" | sort | uniq -d)
    if [ -n "$dups" ]; then
        DUP_LIST="$DUP_LIST\n  $target → $(echo "$dups" | tr '\n' ' ')"
    fi
}
check_dups "$MAIN_BIN"
while IFS= read -r -d '' dylib; do
    check_dups "$dylib"
done < <(find "$APP_BUILT/Contents" -type f -name '*.dylib' -print0)
if [ -n "$DUP_LIST" ]; then
    printf "==> ERROR: duplicate LC_LOAD_DYLIB entries:%b\n" "$DUP_LIST"
    exit 1
fi
echo "==> No duplicate LC_LOAD_DYLIB entries"

# Notarization requires EVERY executable code in the bundle to be
# signed with a Developer ID + secure timestamp. The vendored engine
# dylibs carry the ad-hoc signature tools/build-engine.sh gave them
# (or the build's development identity), which notarytool rejects.
# Re-sign every dylib + the main app with our identity before
# packaging. (Re-signing also covers the vtool/lipo changes above,
# which invalidate signatures.)
if [ -n "$APP_SIGN_ID" ]; then
    echo "==> Re-signing vendored dylibs with $APP_SIGN_ID"
    DYLIB_COUNT=0
    while IFS= read -r -d '' dylib; do
        codesign --force --sign "$APP_SIGN_ID" \
            --timestamp \
            --options runtime \
            "$dylib" >/dev/null 2>&1
        DYLIB_COUNT=$((DYLIB_COUNT + 1))
    done < <(find "$APP_BUILT/Contents" -type f \( -name '*.dylib' -o -name '*.so' \) -print0)
    echo "==> Re-signed $DYLIB_COUNT vendored binaries"

    # Sparkle.framework ships nested executables (the Autoupdate
    # binary, Updater.app, and the Downloader/Installer XPC services)
    # that the *.dylib loop above doesn't touch and a non-deep app
    # re-sign won't fix. Apple notarization HARD-REJECTS them
    # ("not signed with a valid Developer ID certificate / no secure
    # timestamp") — cost us the 1.0.32 + 1.0.33 releases. Deep-sign
    # them explicitly, innermost-first, before the framework + app.
    SPARKLE_FW="$APP_BUILT/Contents/Frameworks/Sparkle.framework"
    if [ -d "$SPARKLE_FW" ]; then
        echo "==> Re-signing Sparkle.framework inner components"
        SPK_V="$SPARKLE_FW/Versions/B"
        for inner in \
            "$SPK_V/XPCServices/Downloader.xpc" \
            "$SPK_V/XPCServices/Installer.xpc" \
            "$SPK_V/Autoupdate" \
            "$SPK_V/Updater.app" \
            "$SPARKLE_FW"
        do
            [ -e "$inner" ] || continue
            codesign --force --sign "$APP_SIGN_ID" \
                --timestamp \
                --options runtime \
                "$inner" >/dev/null 2>&1
        done
    fi

    # Re-sign the .app itself last — its bundle hash changed because
    # its inner files were re-signed. --force replaces the existing
    # signature.
    echo "==> Re-signing main app bundle"
    codesign --force --sign "$APP_SIGN_ID" \
        --timestamp \
        --options runtime \
        --entitlements "$REPO_ROOT/Player/KrevonPlayer/KrevonPlayer.entitlements" \
        "$APP_BUILT" >/dev/null 2>&1

    # Verify nothing got missed.
    echo "==> Verifying signature"
    codesign --verify --deep --strict --verbose=2 "$APP_BUILT" 2>&1 | tail -5
else
    # Unsigned-test mode: every Mach-O mutation above (vtool, lipo,
    # install_name_tool, plutil) invalidates the Xcode-applied
    # signature. On a fresh Apple Silicon Mac with no Rosetta /
    # Developer-ID-trust cache, the kernel's amfid rejects the
    # broken signature with SIGKILL — the user sees a generic
    # "application can't be opened" with no detail in the GUI, or
    # "zsh: killed" running from Terminal. Ad-hoc re-sign (`--sign -`)
    # produces a hash-only signature that satisfies the kernel's
    # execution gate. Gatekeeper will still complain on first launch
    # (right-click → Open to bypass on a test box) but the binary
    # will at least run. Notarized builds skip this branch entirely.
    echo "==> Ad-hoc re-signing bundle (no Developer ID set)"
    DYLIB_COUNT=0
    while IFS= read -r -d '' dylib; do
        codesign --force --sign - "$dylib" >/dev/null 2>&1
        DYLIB_COUNT=$((DYLIB_COUNT + 1))
    done < <(find "$APP_BUILT/Contents" -type f \( -name '*.dylib' -o -name '*.so' \) -print0)
    # Main app bundle last — its hash changed because inner files
    # were re-signed.
    codesign --force --deep --sign - \
        --entitlements "$REPO_ROOT/Player/KrevonPlayer/KrevonPlayer.entitlements" \
        "$APP_BUILT" >/dev/null 2>&1
    echo "==> Ad-hoc signed $DYLIB_COUNT dylibs + the app"
    codesign --verify --strict --verbose=2 "$APP_BUILT" 2>&1 | tail -3 || true
fi

# Stage the .app under a payload root that mirrors the install
# location. pkgbuild's --install-location will then place
# /Applications/KrevonPlayer.app onto the user's disk.
PAYLOAD_ROOT="$SCRATCH/payload"
mkdir -p "$PAYLOAD_ROOT/Applications"
cp -R "$APP_BUILT" "$PAYLOAD_ROOT/Applications/"
echo "==> Payload staged at $PAYLOAD_ROOT"

# pkgbuild — produces the component package containing the .app +
# post-install script. --install-location is the prefix the payload
# tree gets written under.
echo "==> pkgbuild → $COMPONENT_PKG"
# Pin the app to /Applications. By default the Installer treats an app
# bundle as "relocatable": if it finds another copy with the same
# identifier anywhere on the Mac (a build folder, an old download) it
# installs into THAT copy and leaves /Applications alone. A component
# list with BundleIsRelocatable off, for the app and every bundle
# inside it, makes the destination the only place it can go
# (2026-11-28).
COMPONENT_PLIST="$SCRATCH/components.plist"
pkgbuild --analyze --root "$PAYLOAD_ROOT" "$COMPONENT_PLIST" >/dev/null
/usr/bin/python3 - "$COMPONENT_PLIST" <<'PY'
import plistlib, sys
path = sys.argv[1]
with open(path, "rb") as f:
    items = plistlib.load(f)
def pin(entries):
    for entry in entries:
        entry["BundleIsRelocatable"] = False
        pin(entry.get("ChildBundles", []))
pin(items)
with open(path, "wb") as f:
    plistlib.dump(items, f)
PY
PKGBUILD_ARGS=(
    --root "$PAYLOAD_ROOT"
    --component-plist "$COMPONENT_PLIST"
    --identifier "$PKG_BUNDLE_ID"
    --version "$VERSION"
    --install-location "/"
    --scripts "$SCRIPT_DIR/scripts"
    "$COMPONENT_PKG"
)
if [ -n "$PKG_SIGN_ID" ]; then
    PKGBUILD_ARGS=(--sign "$PKG_SIGN_ID" "${PKGBUILD_ARGS[@]}")
fi
pkgbuild "${PKGBUILD_ARGS[@]}"

# productbuild — wraps the component pkg with installer chrome.
echo "==> productbuild → $FINAL_PKG"
# The Distribution names the one architecture this package is for
# (installer/distribution.xml; see its hostArchitectures).
DISTRIBUTION="$SCRATCH/Distribution.xml"
# Its installation-check refuses the package on the other kind of Mac
# (packageArch).
sed -e "s/hostArchitectures=\"[^\"]*\"/hostArchitectures=\"$ARCH\"/" \
    -e "s/var packageArch = \"[^\"]*\"/var packageArch = \"$ARCH\"/" \
    "$SCRIPT_DIR/distribution.xml" > "$DISTRIBUTION"
PRODUCT_ARGS=(
    --distribution "$DISTRIBUTION"
    --resources "$SCRIPT_DIR/resources"
    --package-path "$BUILD_DIR"
    "$FINAL_PKG"
)
if [ -n "$PKG_SIGN_ID" ]; then
    PRODUCT_ARGS=(--sign "$PKG_SIGN_ID" "${PRODUCT_ARGS[@]}")
fi
productbuild "${PRODUCT_ARGS[@]}"

# Sanity guard: the built .pkg's Distribution names exactly this
# build's architecture. Without arm64 listed, Installer.app on a clean
# Apple Silicon install pre-evaluates under Rosetta and prompts the user
# to install it (caught us once); the Intel package names x86_64 alone,
# so Installer refuses it on Apple silicon instead of installing an app
# that won't start there.
echo "==> Verifying Distribution declares hostArchitectures=$ARCH"
DIST_CHECK_DIR="$(mktemp -d)"
pkgutil --expand "$FINAL_PKG" "$DIST_CHECK_DIR/expanded" >/dev/null 2>&1
if ! grep -q "hostArchitectures=\"$ARCH\"" "$DIST_CHECK_DIR/expanded/Distribution"; then
    echo "==> ERROR: Distribution's hostArchitectures must be $ARCH"
    rm -rf "$DIST_CHECK_DIR"
    exit 1
fi
if ! grep -q "var packageArch = \"$ARCH\"" "$DIST_CHECK_DIR/expanded/Distribution" \
   || ! grep -q "installation-check script=\"krevonArchCheck()\"" "$DIST_CHECK_DIR/expanded/Distribution"; then
    echo "==> ERROR: Distribution's architecture check must be for $ARCH"
    rm -rf "$DIST_CHECK_DIR"
    exit 1
fi
rm -rf "$DIST_CHECK_DIR"

echo "==> done"
ls -lh "$FINAL_PKG"
echo
echo "Install with:  sudo installer -pkg $FINAL_PKG -target /"
echo "Or double-click in Finder."
if [ -z "$PKG_SIGN_ID" ]; then
    echo
    echo "NOTE: pkg is UNSIGNED. Gatekeeper will warn the user on first install."
    echo "      To sign, set KREVON_INSTALLER_SIGN_ID='Developer ID Installer: ...' and rebuild."
elif [ -n "${KREVON_NOTARIZE:-}" ]; then
    # Notarize iff the env opts in, with the keychain profile
    # installer/notary-profile.sh names.
    source "$SCRIPT_DIR/notary-profile.sh"
    echo "==> Submitting to Apple notary service (using keychain profile '$NOTARY_PROFILE')..."
    xcrun notarytool submit "$FINAL_PKG" \
        --keychain-profile "$NOTARY_PROFILE" \
        --wait
    echo "==> Stapling notarization ticket"
    xcrun stapler staple "$FINAL_PKG"
    echo "==> Notarized + stapled. Verifying with Gatekeeper..."
    spctl -a -t install -vv "$FINAL_PKG" 2>&1 | head -3
else
    echo
    echo "NOTE: pkg is signed but NOT notarized. To notarize, set KREVON_NOTARIZE=1 and rebuild,"
    echo "      OR run manually:"
    echo "        xcrun notarytool submit $FINAL_PKG --keychain-profile <your profile> --wait"
    echo "        xcrun stapler staple $FINAL_PKG"
fi
