# notary-profile.sh — sourced by the release scripts: sets NOTARY_PROFILE,
# the notarytool keychain profile they notarize with.
#
#   NOTARY_PROFILE when set; else the one line in
#   installer/notary-profile.local (not tracked: each machine names its
#   own); else "krevon". Make a profile once with
#     xcrun notarytool store-credentials <name> --apple-id <your Apple ID> \
#         --team-id <your team id> --password <an app-specific password>
_notary_here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -z "${NOTARY_PROFILE:-}" ]; then
    if [ -s "$_notary_here/notary-profile.local" ]; then
        NOTARY_PROFILE="$(head -n 1 "$_notary_here/notary-profile.local")"
    else
        NOTARY_PROFILE="krevon"
    fi
fi
