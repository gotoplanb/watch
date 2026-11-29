#!/usr/bin/env bash
# Build the branded Watch release video from the `make demo` clips (storyboards/video/script.md).
#   1. render each card in cards.html to a 1920x1080 PNG (shot-scraper, Inter from Google Fonts);
#   2. frame each clip on the ink ground at 1080p, blurring the header's demo session chip;
#   3. join cards and clips with ffmpeg into $OUT/watch-<version>.mp4 (H.264, 30 fps, yuv420p).
# Silent until the narration is approved; card and clip timings then follow the audio.
# Usage: storyboards/video/build.sh [version]   (needs make demo's clips in /tmp/watch-demos)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
# Zero Mission's mark and artwork are NOT in this (MIT-0) repo: they're read from the brand kit at build time.
BRAND="${ZM_BRAND:-$HOME/zeromission/static/brand}"
for f in zero-mission-mark.svg hero-texture-dark.webp section-ribbon-dark.webp; do
  [ -f "$BRAND/$f" ] || { echo "missing $BRAND/$f (set ZM_BRAND to the Zero Mission brand directory)" >&2; exit 1; }
done
VERSION="${1:-1.0}"
CLIPS="${DEMO_OUT:-/tmp/watch-demos}"
OUT="$CLIPS"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# --- 1. cards -----------------------------------------------------------------------------
mkdir -p "$WORK/cards"
mkdir -p "$WORK/cards/brand" && cp "$BRAND"/zero-mission-mark.svg "$BRAND"/hero-texture-dark.webp "$BRAND"/section-ribbon-dark.webp "$WORK/cards/brand/"
python3 - "$HERE" "$WORK/cards/cards.html" <<'PY'
import re, sys, pathlib
here, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
svg = (pathlib.Path(sys.argv[2]).parent / "brand/zero-mission-mark.svg").read_text()
inner = re.sub(r"^.*?<svg[^>]*>|</svg>\s*$", "", svg, flags=re.S)
inner = re.sub(r"<title>.*?</title>", "", inner, flags=re.S)
out.write_text((here / "cards.html").read_text().replace("MARK_PATHS", inner))
PY
CARDS=(title why sumo pattern c-assessment c-incident c-folded c-race c-rca c-status close cta)
for c in "${CARDS[@]}"; do
  # One page per card (shot-scraper mangles a file:// URL with a #hash).
  sed "s/(location.hash || \"#title\")/(\"#$c\")/" "$WORK/cards/cards.html" > "$WORK/cards/$c.html"
  shot-scraper shot "$WORK/cards/$c.html" -w 1920 -h 1080 --wait 1500 -o "$WORK/$c.png" >/dev/null
  cp "$WORK/$c.png" "$OUT/card-$c.png"
done

# --- 2. segments --------------------------------------------------------------------------
ENC=(-c:v libx264 -preset medium -crf 18 -pix_fmt yuv420p -r 30 -an)
card() {  # card <name> <seconds>
  ffmpeg -v error -y -loop 1 -t "$2" -i "$WORK/$1.png" \
    -vf "fade=in:0:12,fade=out:st=$(python3 -c "print($2-0.4)"):d=0.4,format=yuv420p" "${ENC[@]}" "$WORK/seg-$1.mp4"
}
clip() {  # clip <name> <hold-seconds> <blur: desk|folded|none>
  local src="$CLIPS/$1.mp4" w h blur
  w=$(ffprobe -v error -select_streams v -show_entries stream=width -of csv=p=0 "$src")
  h=$(ffprobe -v error -select_streams v -show_entries stream=height -of csv=p=0 "$src")
  # The header's "session xxxx…" chip: a local throwaway, but never film session ids.
  case "$3" in
    desk) blur="[0:v]split[m][s];[s]crop=150:40:$((w-284)):8,boxblur=8:4[b];[m][b]overlay=$((w-284)):8" ;;
    *)    blur="[0:v]null" ;;
  esac
  ffmpeg -v error -y -i "$src" -filter_complex \
    "$blur,scale=-2:960:flags=lanczos,pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=0x0B0B0D,tpad=stop_mode=clone:stop_duration=$2,fade=in:0:9,format=yuv420p[v]" \
    -map "[v]" "${ENC[@]}" "$WORK/seg-$1.mp4"
}

# Sections, in order: <narration #> <card> [<clip> <blur>]. A section lasts at least as long as its
# visuals, and as long as its narration (narration/NN.mp3 from narrate.sh) plus a beat when there is one.
SECTIONS=(
  "1 title" "2 why" "3 sumo" "4 pattern"
  "5 c-assessment assessment-first desk" "6 c-incident case-incident desk" "7 c-folded case-folded none"
  "8 c-race race-mode desk" "9 c-rca rca-review desk" "10 c-status status-report-form none"
  "11 close" "12 cta"
)
NAR="$HERE/narration"
dur() { ffprobe -v error -show_entries format=duration -of csv=p=0 "$1"; }
add() { python3 -c "print(round(max($1, $2), 2))"; }
LEAD=0.6   # narration starts this far into its section
: > "$WORK/list.txt"; : > "$WORK/alist.txt"
for sec in "${SECTIONS[@]}"; do
  set -- $sec; n=$1; c=$2; v=${3:-}; b=${4:-none}
  na="$NAR/$(printf %02d "$n").mp3"; nd=0
  [ -s "$na" ] && nd=$(python3 -c "print($(dur "$na") + $LEAD + 1.0)")
  if [ -z "$v" ]; then
    if [ "$c" = title ]; then cd_=6; elif [ "$c" = close ]; then cd_=7; else cd_=12; fi
    [ -s "$na" ] && cd_=$(add "$nd" 4)
    card "$c" "$cd_"; total=$cd_
    echo "file '$WORK/seg-$c.mp4'" >> "$WORK/list.txt"
  else
    cd_=4; l=$(dur "$CLIPS/$v.mp4")
    hold=$(python3 -c "print(round(max(2, $nd - $cd_ - $l), 2))")
    card "$c" "$cd_"; clip "$v" "$hold" "$b"
    total=$(python3 -c "print($cd_ + $l + $hold)")
    echo "file '$WORK/seg-$c.mp4'" >> "$WORK/list.txt"; echo "file '$WORK/seg-$v.mp4'" >> "$WORK/list.txt"
  fi
  # This section's audio: the narration after a short lead, padded with silence to the section's length.
  if [ -s "$na" ]; then
    ffmpeg -v error -y -i "$na" -af "adelay=$(python3 -c "print(int($LEAD*1000))"):all=1,apad,atrim=0:$total,aresample=48000" -ac 2 -c:a pcm_s16le "$WORK/a-$n.wav"
  else
    ffmpeg -v error -y -f lavfi -i anullsrc=r=48000:cl=stereo -t "$total" -c:a pcm_s16le "$WORK/a-$n.wav"
  fi
  echo "file '$WORK/a-$n.wav'" >> "$WORK/alist.txt"
done

# --- 3. join ------------------------------------------------------------------------------
ffmpeg -v error -y -f concat -safe 0 -i "$WORK/list.txt" -c copy "$WORK/video.mp4"
if ls "$NAR"/*.mp3 >/dev/null 2>&1; then
  ffmpeg -v error -y -f concat -safe 0 -i "$WORK/alist.txt" -c:a pcm_s16le "$WORK/audio.wav"
  ffmpeg -v error -y -i "$WORK/video.mp4" -i "$WORK/audio.wav" -map 0:v -map 1:a -c:v copy -af loudnorm=I=-16:TP=-1.5:LRA=11 -ar 48000 -c:a aac -b:a 160k \
    -shortest -movflags +faststart "$OUT/watch-$VERSION.mp4"
else
  ffmpeg -v error -y -i "$WORK/video.mp4" -c copy -movflags +faststart "$OUT/watch-$VERSION.mp4"
fi
echo "wrote $OUT/watch-$VERSION.mp4 ($(ffprobe -v error -show_entries format=duration -of csv=p=0 "$OUT/watch-$VERSION.mp4" | cut -d. -f1)s) and $OUT/card-*.png"
