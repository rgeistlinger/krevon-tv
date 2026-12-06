#!/usr/bin/env bash
# Make a small media library for install tests: a show with four
# sitcom-length episodes, a movie, six commercials and two bumps —
# generated test pictures and tones, a few MB in all.
#
#   tests/installer/make_media.sh /path/to/new/media/folder
#
# Uses ffmpeg on this machine. Where there is none, set
# KREVON_FFMPEG_IMAGE to a Docker image that has ffmpeg (the Krevon
# image itself does) and it runs there, as the current user so that the
# files are not root's. KREVON_FFMPEG_NAME names that container.
set -euo pipefail

OUT="${1:?usage: make_media.sh <folder>}"
mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"

ffmpeg_run() {
    if [ -n "${KREVON_FFMPEG_IMAGE:-}" ]; then
        docker run --rm --name "${KREVON_FFMPEG_NAME:-krevon-make-media}" \
            --user "$(id -u):$(id -g)" --network none \
            -v "$OUT:$OUT" --entrypoint ffmpeg "$KREVON_FFMPEG_IMAGE" "$@"
    else
        ffmpeg "$@"
    fi
}

# clip FILE SECONDS TONE — a test picture with a tone, H.264 + AAC.
# Small and slow-moving on purpose: 22 minutes come to about 2 MB.
clip() {
    local file="$1" seconds="$2" tone="$3"
    [ -s "$file" ] && return 0
    mkdir -p "$(dirname "$file")"
    ffmpeg_run -hide_banner -loglevel error -y \
        -f lavfi -i "testsrc=size=160x120:rate=5" \
        -f lavfi -i "sine=frequency=$tone:sample_rate=22050" \
        -t "$seconds" -c:v libx264 -preset ultrafast -crf 40 -pix_fmt yuv420p \
        -c:a aac -b:a 24k -shortest "$file"
}

# An episode long enough to fill a half-hour slot the way a sitcom does.
EPISODE="${KREVON_TEST_EPISODE_SECONDS:-1320}"
for n in 1 2 3 4; do
    clip "$OUT/shows/Test Show/Season 01/Test Show S01E0$n Episode $n.mp4" "$EPISODE" $((300 + n * 40))
done
clip "$OUT/movies/Test Movie (1999).mp4" 300 520
for n in 1 2 3 4 5 6; do
    clip "$OUT/commercials/80s/test-ad-$n.mp4" $((15 + n * 5)) $((600 + n * 30))
done
clip "$OUT/bumps/KTST/ident-1.mp4" 5 700
clip "$OUT/bumps/KTST/ident-2.mp4" 8 740

echo "Media library ready in $OUT: $(find "$OUT" -name '*.mp4' | wc -l | tr -d ' ') clips, $(du -sh "$OUT" | awk '{print $1}')."
