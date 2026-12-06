#!/bin/sh
# Krevon Headless Container Entrypoint
#
# As of the April 2026 standardization pass, stations reference their
# media folders by direct /app/media/{shows,movies,commercials,bumps}
# paths — there are no more catalog/* shortcut symlinks in the
# container. The janitor below still runs so any stale lowercase
# alias symlinks left behind on the NAS (from pre-standardization
# installs) get swept up on the first container start after an
# upgrade.

set -e

# ---------------------------------------------------------------------
# Janitor: prune broken symlinks in /app/catalog (Krevon's own folder)
# so stale aliases left behind by folder renames don't accumulate.
# It no longer touches /app/media: that is the owner's library, and
# Krevon never deletes anything there — not even a dead link (release
# review 2026-11-28). The installer refuses a media folder whose
# top-level links point nowhere, and says why.
# ---------------------------------------------------------------------
broken_count=0
for dir in /app/catalog; do
    [ -d "$dir" ] || continue
    # -L tests resolve through symlinks; combined with -type l + ! -e
    # the predicate matches "is a symlink AND its target doesn't exist"
    for link in "$dir"/*; do
        if [ -L "$link" ] && [ ! -e "$link" ]; then
            echo "  pruning broken: $link"
            rm -f "$link"
            broken_count=$((broken_count + 1))
        fi
    done
done
if [ "$broken_count" -gt 0 ]; then
    echo "Pruned $broken_count broken symlink(s) in /app/catalog."
fi

# Optional one-shot cleanup: the old entrypoint created
# /app/catalog/{tv,commercials,bumps,ppv} symlinks. Stations no
# longer reference catalog/* so remove them if they still exist from
# a previous container build. /app/catalog stays as an empty dir
# (harmless) in case a future feature wants it back.
if [ -d /app/catalog ]; then
    for stale in tv commercials bumps ppv; do
        [ -L "/app/catalog/$stale" ] && rm -f "/app/catalog/$stale" && echo "  removed legacy catalog/$stale symlink"
    done
fi

# ---------------------------------------------------------------------
# Default-runtime overlay. The Dockerfile stashes the git-tracked
# runtime/ folder at /app/runtime-defaults/ so we can always restore
# the canonical defaults (standby.png, brb.png, signoff.mp4,
# off_air_pattern.mp4, guide_audio/, etc.) onto the
# bind-mounted /app/runtime/ — which holds the live writable state
# (krevon_fluid.db, krevon.log, music_art/, etc.) but historically
# wasn't kept in sync with new commits.
#
# This overlay is a one-way refresh: any file that exists in the
# image's defaults gets compared by sha256 with the bind-mount copy.
# If they differ (or the bind-mount copy is missing), the image's
# version wins. Files that exist ONLY in the bind mount (DB, logs,
# generated music_art, etc.) are NEVER touched — they're not in the
# defaults set, so the loop simply doesn't see them.
#
# A side effect: if an operator hand-edits a default-named file in
# the bind mount (e.g. swaps standby.png), the overlay clobbers it
# on next container start. That's the intended behavior — git is
# the source of truth. To override per-rig, commit the change.
# ---------------------------------------------------------------------
if [ -d /app/runtime-defaults ]; then
    echo "Overlaying runtime defaults onto /app/runtime/..."
    cd /app/runtime-defaults
    # find -type f produces every file path under defaults; we
    # rebase each onto /app/runtime/ and copy when sha mismatches.
    find . -type f | while read -r rel; do
        # Strip leading "./" so the rebased path is /app/runtime/<rel>
        rel="${rel#./}"
        src="/app/runtime-defaults/$rel"
        dst="/app/runtime/$rel"
        # Belt-and-suspenders defense for files that should NEVER be
        # restored from defaults. The .dockerignore at the build host
        # already excludes these from the image, but a misconfigured
        # build (or a future hand-built image) could still bake them
        # in. Listed here so the entrypoint refuses to clobber the
        # live file regardless. Any addition here must also be
        # excluded in .dockerignore — these two lists are mirrors.
        case "$rel" in
            secrets.json|media_secret.txt|player_state.json|.last_sync| \
            users.json|sessions.json| \
            krevon_fluid.db|krevon_fluid.db-*|krevon_fluid_*.db| \
            *.log|*.log.[0-9]*|*.socket| \
            backups/*|hls/*|guide_videos/*|guide_images/*|screens/*| \
            music_art/*|musicbrainz_cache/*|system_art/*| \
            tmdb_cache/*|.tmdb_cache/*|ppv_tmdb_cache/*)
                echo "  skipping (user state, never overlaid): runtime/$rel"
                continue
                ;;
        esac
        # Allowlist (wide review 2026-10-01, V10): only the shipped
        # default ASSETS are ever restored. The denylist above missed
        # state added since (player_settings.json,
        # subtitle_*_state.json, opensubtitles_token.json,
        # cf_access.json …) — with runtime/ inside the code folder, a
        # build baked them into the image and every start clobbered
        # the live copy with the stale one.
        case "$rel" in
            *.png|*.jpg|*.jpeg|*.gif|*.svg|*.webp|*.mp4|*.mp3|*.wav|*.m4a| \
            guide_audio/*|igdb_abbreviations.json)
                ;;
            *)
                echo "  skipping (not a shipped default): runtime/$rel"
                continue
                ;;
        esac
        # Make sure parent dir exists in the bind mount.
        dst_parent=$(dirname "$dst")
        [ -d "$dst_parent" ] || mkdir -p "$dst_parent"
        if [ -f "$dst" ]; then
            src_sha=$(sha256sum "$src" | cut -d' ' -f1)
            dst_sha=$(sha256sum "$dst" | cut -d' ' -f1)
            [ "$src_sha" = "$dst_sha" ] && continue
        fi
        # One file that can't be written (owned by another user, say) must
        # not stop the server: under set -e it ended the entrypoint and the
        # container restarted in a loop (release review 2026-12-04).
        if cp -f "$src" "$dst" 2>/dev/null; then
            echo "  refreshed: runtime/$rel"
        else
            echo "  could not refresh runtime/$rel (not writable); keeping the existing copy"
        fi
    done
    cd /app
fi

echo "Starting Krevon headless server..."
exec python3 headless_server.py --logfile runtime/krevon.log
