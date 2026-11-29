#!/usr/bin/env bash
# Narrate the release video through Conduct's TTS (storyboards/video/script.md, one job per section).
#   POST /tts {"text", "voice": "watch-narrator", "sensitivity": "public"}   -> 202 {job_id, poll_url}
#   GET  /jobs/<id> until complete; the MP3 lands in Conduct's output/ directory.
# "public" is required: the dave client refuses to send "internal" text to ElevenLabs (400).
# Each section is sent once; an existing narration/<n>.mp3 is kept (ElevenLabs Free is 10K chars/month,
# shared with the Bosshardt videos). Delete a file to re-record just that section.
# Env: CONDUCT_DAVE_KEY (the `dave` client's key; never echoed), CONDUCT_URL (default localhost:8000),
#      CONDUCT_OUTPUT (default ~/conduct/output).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
URL="${CONDUCT_URL:-http://localhost:8000}"
SRC="${CONDUCT_OUTPUT:-$HOME/conduct/output}"
OUT="$HERE/narration"
: "${CONDUCT_DAVE_KEY:?set CONDUCT_DAVE_KEY to the Conduct key of the dave client}"
mkdir -p "$OUT"

python3 "$HERE/sections.py" "$HERE/script.md" "$OUT"

for n in $(python3 -c "import json;print(' '.join(json.load(open('$OUT/sections.json'))))"); do
  f="$OUT/$(printf %02d "$n").mp3"
  if [ -s "$f" ]; then echo "  $n: kept"; continue; fi
  body=$(python3 -c "import json;t=json.load(open('$OUT/sections.json'))['$n'];print(json.dumps({'text':t,'voice':'watch-narrator','sensitivity':'public'}))")
  job=$(curl -sf -X POST "$URL/tts" -H "Authorization: Bearer $CONDUCT_DAVE_KEY" -H "Content-Type: application/json" -d "$body" \
        | python3 -c "import json,sys;print(json.load(sys.stdin)['job_id'])")
  for _ in $(seq 1 90); do
    st=$(curl -sf "$URL/jobs/$job" -H "Authorization: Bearer $CONDUCT_DAVE_KEY")
    case "$(echo "$st" | python3 -c "import json,sys;print(json.load(sys.stdin)['status'])")" in
      complete) break ;;
      failed|error) echo "  $n: failed: $(echo "$st" | head -c 300)" >&2; exit 1 ;;
    esac
    sleep 2
  done
  name=$(echo "$st" | python3 -c "import json,sys;print(json.load(sys.stdin)['response'].rsplit('/',1)[-1])")
  cp "$SRC/$name" "$f"
  echo "  $n: $(ffprobe -v error -show_entries format=duration -of csv=p=0 "$f" | cut -c1-5)s"
done
