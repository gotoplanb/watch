#!/usr/bin/env bash
# Screenshot /ui/ pages on an iPhone Duo simulator in all three postures (watch#75):
# outer (folded), inner portrait, inner landscape. Uses a dedicated "Watch Duo" simulator so
# simulators used by other projects are left alone, and AXe (brew install cameroncooke/axe/axe).
#
#   make duo-screens                                  # the default pages below
#   make duo-screens DUO_PAGES="/ui/incidents/ /ui/schedule/" DUO_OUT=/tmp/shots
#
# One-time: sign in to Safari on the simulator (make duo-open), since Watch needs a session.
# The session cookie persists across runs. Measured Safari CSS viewports (iOS 27.2):
# outer 382x580 (Safari's side rail takes width), inner landscape 867x585, inner portrait 669x867.
set -euo pipefail

NAME="${DUO_NAME:-Watch Duo}"
BASE="${DUO_BASE:-http://localhost:8010}"
OUT="${DUO_OUT:-docs/design/duo-latest}"
PAGES="${DUO_PAGES:-/ui/assessments/ /ui/incidents/}"
MODE="${1:-capture}"

command -v axe >/dev/null || { echo "AXe not found: brew install cameroncooke/axe/axe" >&2; exit 1; }

udid=$(xcrun simctl list devices | awk -v n="$NAME" -F'[()]' 'index($0, n" (") {print $2; exit}')
if [ -z "$udid" ]; then
  runtime=$(xcrun simctl list runtimes | awk '/iOS/ && /iPhone19/ {print $NF}' | tail -1)
  [ -n "$runtime" ] || runtime=$(xcrun simctl list runtimes | awk '/^iOS/ {print $NF}' | tail -1)
  udid=$(xcrun simctl create "$NAME" com.apple.CoreSimulator.SimDeviceType.iPhone-Duo "$runtime")
  echo "created $NAME ($udid)"
fi
xcrun simctl boot "$udid" 2>/dev/null || true
xcrun simctl bootstatus "$udid" -b >/dev/null

if [ "$MODE" = open ]; then
  axe hinge set open --udid "$udid" >/dev/null
  xcrun simctl openurl "$udid" "$BASE/api-auth/login/?next=/ui/"
  open -a Simulator
  echo "Sign in on the Watch Duo simulator, then run: make duo-screens"
  exit 0
fi

loaded() {
  for _ in $(seq 1 60); do
    axe describe-ui --agent --view navigation --udid "$udid" 2>/dev/null | grep -q "IsPageLoaded=true" && return 0
  done
  echo "  (page did not report loaded; capturing anyway)" >&2
}

shoot() {
  local posture=$1
  for path in $PAGES; do
    local slug
    slug=$(echo "$path" | sed -e 's#^/ui/##' -e 's#/$##' -e 's#[/?=&]#-#g'); slug=${slug:-home}
    xcrun simctl openurl "$udid" "$BASE$path"
    loaded
    axe screenshot --udid "$udid" --output "$OUT/$slug-$posture.png" >/dev/null 2>&1
    echo "  $OUT/$slug-$posture.png"
  done
}

mkdir -p "$OUT"
rm -f "$OUT"/*.png
axe hinge set closed --udid "$udid" >/dev/null; shoot outer
axe hinge set open --udid "$udid" >/dev/null
if axe displays --udid "$udid" | grep -q "Active.*landscape"; then
  shoot inner-landscape; axe rotate right --udid "$udid" >/dev/null; shoot inner-portrait
else
  shoot inner-portrait; axe rotate right --udid "$udid" >/dev/null; shoot inner-landscape
fi
echo "Pages that look signed out: run make duo-open and sign in."
