#!/bin/bash
# make-mac-release.sh — the Mac player's release folder, for Krevon's
# release site (decision 2026-11-28: Mac updates are relayed by each
# household's own Krevon server, which fetches them from that site).
#
#   installer/make-mac-release.sh <version> <build> \
#       <arm64 update.zip> <arm64 installer.pkg> <intel update.zip> <intel installer.pkg>
#
# release.sh calls this after notarizing; it can also be run by hand on
# files release.sh made. It makes ONE folder and uploads nothing,
# mirroring the server's release folder (tools/release-server.sh in the
# server repository):
#
#   installer/build/release/krevon-mac-<version>/
#     manifest.json                        what the server's relay reads
#     KrevonPlayer-<version>-arm64.zip     Apple silicon: the Sparkle update
#     KrevonPlayer-<version>-arm64.pkg     Apple silicon: the first install
#     KrevonPlayer-<version>-intel.zip     Intel: the Sparkle update
#     KrevonPlayer-<version>-intel.pkg     Intel: the first install
#     appcast-arm64.xml                    Apple silicon: its signed Sparkle feed
#     appcast-intel.xml                    Intel: its signed Sparkle feed
#     SHA256SUMS
#
# Two builds since 2026-12-02 (no longer one universal app). The
# manifest's top-level update_* / installer_* fields are the Apple
# silicon build — what a server from before the split reads — marked
# "update_arch": "arm64"; the Intel build's are under "intel". The
# server's relay offers each on its own feed (appcast.xml and
# appcast-intel.xml).
#
# The feeds (2026-12-04): the Mac player accepts only a feed signed with
# Krevon's Sparkle key (SURequireSignedFeed), and a household's server has
# no key. So each build's feed is written and signed here, once, with
# enclosure URLs "relay/<version>/<file>" — where the server's relay keeps
# the files — and the server serves it byte for byte. Never edit a feed
# after this: its signature covers every byte.
#
# manifest.json carries everything a server needs to check the files
# and to write a Sparkle feed item: version, build number, size and
# SHA-256 of both files, the update's Sparkle EdDSA signature, the
# minimum macOS, the release date and "what's new". One key per line,
# like the server's manifest.
#
# Only the public ("plain") build may go into this folder. File names
# with "-personal" are refused, and where installer/check-plain-build.sh
# exists every file must pass it.
#
# Environment:
#   KREVON_ED_SIGNATURE        the Apple silicon update's EdDSA signature,
#   KREVON_ED_SIGNATURE_INTEL  and the Intel one's, when already made
#                              (release.sh passes them); else sign_update runs
#   KREVON_MIN_MACOS       minimum macOS (default 15.0)
#   KREVON_WHATS_NEW       a text file with the release notes (optional)
#   KREVON_RELEASE_OUT     where the folder goes (default installer/build/release)
#   KREVON_RELEASE_SOURCE  the release site's address, only to print the
#                          exact upload places; it is RELEASE_URL in the
#                          server's install/release-source.conf (none yet)
set -euo pipefail

USAGE="usage: make-mac-release.sh <version> <build> <arm64.zip> <arm64.pkg> <intel.zip> <intel.pkg>"
VERSION="${1:?$USAGE}"
BUILD="${2:?missing build number}"
ZIP="${3:?missing the Apple silicon update .zip}"
PKG="${4:?missing the Apple silicon installer .pkg}"
INTEL_ZIP="${5:?missing the Intel update .zip}"
INTEL_PKG="${6:?missing the Intel installer .pkg}"

REPO="$(cd "$(dirname "$0")/.." && pwd)"
SPARKLE_BIN="$REPO/installer/sparkle-bin"
OUT_BASE="${KREVON_RELEASE_OUT:-$REPO/installer/build/release}"
OUT="$OUT_BASE/krevon-mac-$VERSION"
MIN_MACOS="${KREVON_MIN_MACOS:-15.0}"

fail() { printf 'make-mac-release.sh: %s\n' "$*" >&2; exit 1; }

[[ "$VERSION" =~ ^[0-9]+(\.[0-9]+){1,3}$ ]] || fail "version '$VERSION' is not like 1.2.0"
[[ "$BUILD" =~ ^[1-9][0-9]*$ ]] || fail "build '$BUILD' is not a number"
for f in "$ZIP" "$PKG" "$INTEL_ZIP" "$INTEL_PKG"; do
    [ -f "$f" ] || fail "no file $f"
done

# The public build only. A build with the owner's add-ons is offered by
# his own server alone and must never reach the release site.
for f in "$ZIP" "$PKG" "$INTEL_ZIP" "$INTEL_PKG"; do
    case "$(basename "$f")" in *personal*) fail "$(basename "$f") is a personal build: never published" ;; esac
    if [ -f "$REPO/installer/check-plain-build.sh" ]; then
        bash "$REPO/installer/check-plain-build.sh" "$f" || fail "$(basename "$f") is not a plain build"
    fi
done
ZIP_NAME="KrevonPlayer-$VERSION-arm64.zip"
PKG_NAME="KrevonPlayer-$VERSION-arm64.pkg"
INTEL_ZIP_NAME="KrevonPlayer-$VERSION-intel.zip"
INTEL_PKG_NAME="KrevonPlayer-$VERSION-intel.pkg"
[ "$(basename "$ZIP")" = "$ZIP_NAME" ] || fail "the Apple silicon update must be named $ZIP_NAME"
[ "$(basename "$PKG")" = "$PKG_NAME" ] || fail "the Apple silicon installer must be named $PKG_NAME"
[ "$(basename "$INTEL_ZIP")" = "$INTEL_ZIP_NAME" ] || fail "the Intel update must be named $INTEL_ZIP_NAME"
[ "$(basename "$INTEL_PKG")" = "$INTEL_PKG_NAME" ] || fail "the Intel installer must be named $INTEL_PKG_NAME"

signature_of() {   # <zip> <signature already made, or empty>
    local sig="$2"
    if [ -z "$sig" ]; then
        sig="$("$SPARKLE_BIN/sign_update" "$1" | sed -n 's/.*sparkle:edSignature="\([^"]*\)".*/\1/p')"
    fi
    [[ "$sig" =~ ^[A-Za-z0-9+/]{40,200}={0,2}$ ]] || fail "no usable Sparkle signature for $(basename "$1")"
    printf '%s' "$sig"
}
SIGNATURE="$(signature_of "$ZIP" "${KREVON_ED_SIGNATURE:-}")"
INTEL_SIGNATURE="$(signature_of "$INTEL_ZIP" "${KREVON_ED_SIGNATURE_INTEL:-}")"

WHATS_NEW=""
if [ -n "${KREVON_WHATS_NEW:-}" ]; then
    [ -f "$KREVON_WHATS_NEW" ] || fail "KREVON_WHATS_NEW names '$KREVON_WHATS_NEW', which is not a file"
    WHATS_NEW="$(head -c 4000 "$KREVON_WHATS_NEW")"
fi
json_text() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/	/\\t/g' | awk 'NR > 1 {printf "\\n"} {printf "%s", $0}'; }
size_of() { stat -f %z "$1"; }
sha_of() { shasum -a 256 "$1" | cut -c 1-64; }

RELEASED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
rm -rf "$OUT"
mkdir -p "$OUT"
cp "$ZIP" "$OUT/$ZIP_NAME"
cp "$PKG" "$OUT/$PKG_NAME"
cp "$INTEL_ZIP" "$OUT/$INTEL_ZIP_NAME"
cp "$INTEL_PKG" "$OUT/$INTEL_PKG_NAME"

# write_feed <feed file> <update zip name> <its signature> <arm64|intel>
write_feed() {
    WHATS_NEW="$WHATS_NEW" python3 - "$1" "$VERSION" "$BUILD" "$MIN_MACOS" "$RELEASED" \
        "$2" "$3" "$(size_of "$OUT/$2")" "$4" <<'PY' || fail "could not write $(basename "$1")"
import datetime, email.utils, os, sys
from xml.sax.saxutils import escape, quoteattr
feed, version, build, minimum, released, name, sig, size, kind = sys.argv[1:]
when = datetime.datetime.strptime(released, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
lines = ['<?xml version="1.0" encoding="utf-8"?>',
         '<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">',
         "  <channel>", "    <title>Krevon Player</title>", "    <item>",
         f"      <title>Version {escape(version)}</title>",
         f"      <pubDate>{email.utils.format_datetime(when)}</pubDate>",
         f"      <sparkle:version>{build}</sparkle:version>",
         f"      <sparkle:shortVersionString>{escape(version)}</sparkle:shortVersionString>",
         f"      <sparkle:minimumSystemVersion>{escape(minimum)}</sparkle:minimumSystemVersion>"]
if kind == "arm64":
    # Universal builds from before the split, on Intel Macs too, read the
    # Apple silicon feed: they must skip this item.
    lines.append("      <sparkle:hardwareRequirements>arm64</sparkle:hardwareRequirements>")
whats_new = os.environ.get("WHATS_NEW", "")
if whats_new:
    lines.append(f"      <description>{escape(whats_new)}</description>")
lines += ["      <enclosure",
          f"        url={quoteattr('relay/' + version + '/' + name)}",
          '        type="application/octet-stream"',
          f"        sparkle:edSignature={quoteattr(sig)}",
          f'        length="{size}" />',
          "    </item>", "  </channel>", "</rss>", ""]
with open(feed, "w", encoding="utf-8", newline="\n") as f:
    f.write("\n".join(lines))
PY
    "$SPARKLE_BIN/sign_update" --disable-signing-warning "$1" >/dev/null \
        || fail "sign_update could not sign $(basename "$1")"
    "$SPARKLE_BIN/sign_update" --verify "$1" >/dev/null 2>&1 \
        || fail "$(basename "$1") does not verify after signing"
}
write_feed "$OUT/appcast-arm64.xml" "$ZIP_NAME" "$SIGNATURE" arm64
write_feed "$OUT/appcast-intel.xml" "$INTEL_ZIP_NAME" "$INTEL_SIGNATURE" intel

cat > "$OUT/manifest.json" <<EOF
{
  "format": 1,
  "name": "Krevon Player for Mac",
  "version": "$VERSION",
  "build": $BUILD,
  "flavor": "plain",
  "released": "$RELEASED",
  "minimum_macos": "$MIN_MACOS",
  "update_arch": "arm64",
  "update_file": "$ZIP_NAME",
  "update_size": $(size_of "$OUT/$ZIP_NAME"),
  "update_sha256": "$(sha_of "$OUT/$ZIP_NAME")",
  "update_ed_signature": "$SIGNATURE",
  "installer_file": "$PKG_NAME",
  "installer_size": $(size_of "$OUT/$PKG_NAME"),
  "installer_sha256": "$(sha_of "$OUT/$PKG_NAME")",
  "feed_file": "appcast-arm64.xml",
  "feed_size": $(size_of "$OUT/appcast-arm64.xml"),
  "feed_sha256": "$(sha_of "$OUT/appcast-arm64.xml")",
  "intel": {
    "update_file": "$INTEL_ZIP_NAME",
    "update_size": $(size_of "$OUT/$INTEL_ZIP_NAME"),
    "update_sha256": "$(sha_of "$OUT/$INTEL_ZIP_NAME")",
    "update_ed_signature": "$INTEL_SIGNATURE",
    "installer_file": "$INTEL_PKG_NAME",
    "installer_size": $(size_of "$OUT/$INTEL_PKG_NAME"),
    "installer_sha256": "$(sha_of "$OUT/$INTEL_PKG_NAME")",
    "feed_file": "appcast-intel.xml",
    "feed_size": $(size_of "$OUT/appcast-intel.xml"),
    "feed_sha256": "$(sha_of "$OUT/appcast-intel.xml")"
  },
  "whats_new": "$(json_text "$WHATS_NEW")"
}
EOF
python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$OUT/manifest.json" \
    || fail "the manifest written is not valid JSON"
( cd "$OUT" && shasum -a 256 manifest.json "$ZIP_NAME" "$PKG_NAME" \
      "$INTEL_ZIP_NAME" "$INTEL_PKG_NAME" appcast-arm64.xml appcast-intel.xml > SHA256SUMS )

SITE="${KREVON_RELEASE_SOURCE:-}"
SITE="${SITE%/}"
[ -n "$SITE" ] || SITE="<release site>"
echo "==> Mac release folder ready: $OUT"
( cd "$OUT" && ls -l | awk 'NR > 1 {printf "    %10.1f MB  %s\n", $5 / 1048576, $9}' )
[ -n "$WHATS_NEW" ] || echo "    (no release notes: set KREVON_WHATS_NEW to a text file to include some)"
cat <<EOF

Nothing was uploaded. When Krevon's release site exists (its address is
RELEASE_URL in the server's install/release-source.conf; none is set yet),
publish this release by copying the CONTENTS of
    $OUT
to two places on the site:
    $SITE/mac/$VERSION/
        kept for good, one folder per version
    $SITE/mac/latest/
        replaced by each release; only its manifest.json is read,
        so the other files may be left out there
Upload mac/$VERSION/ first and mac/latest/manifest.json last: every
Krevon server checks the latest manifest once a day and downloads the
files from mac/$VERSION/.
EOF
