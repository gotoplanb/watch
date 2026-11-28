#!/usr/bin/env bash
# The Tailwind standalone CLI (#75): no Node in the stack. Downloads the pinned binary for this
# platform into .bin/ once, verifies its checksum against the release, then runs it with the
# Instrument config. Usage: scripts/tailwind.sh [--watch] [-o out.css]
set -euo pipefail
VERSION=3.4.17
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
case "$(uname -s)-$(uname -m)" in
  Darwin-arm64)  NAME=macos-arm64; SUM=a1d0c7985759accca0bf12e51ac1dcbf0f6cf2fffb62e6e0f62d091c477a10a3 ;;
  Darwin-x86_64) NAME=macos-x64;   SUM=6cbdad74be776c087ffa5e9a057512c54898f9fe8828d3362212dfe32fc933a3 ;;
  Linux-x86_64)  NAME=linux-x64;   SUM=7d24f7fa191d2193b78cd5f5a42a6093e14409521908529f42d80b11fde1f1d4 ;;
  Linux-aarch64|Linux-arm64) NAME=linux-arm64; SUM=69b1378b8133192d7d2feb12a116fa12d035594f58db3eff215879e4ad8cf39b ;;
  *) echo "tailwind.sh: no pinned binary for $(uname -s)-$(uname -m)" >&2; exit 1 ;;
esac
BIN="$ROOT/.bin/tailwindcss-$VERSION-$NAME"
if [ ! -x "$BIN" ]; then
  mkdir -p "$ROOT/.bin"
  curl -fsSL -o "$BIN.part" "https://github.com/tailwindlabs/tailwindcss/releases/download/v$VERSION/tailwindcss-$NAME"
  echo "$SUM  $BIN.part" | shasum -a 256 -c - >/dev/null || { rm -f "$BIN.part"; echo "tailwind.sh: checksum mismatch" >&2; exit 1; }
  chmod +x "$BIN.part" && mv "$BIN.part" "$BIN"
fi
cd "$ROOT/backend/theme"
OUT="$ROOT/backend/incidents/static/incidents/watch.css"
ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in -o) OUT="$2"; shift 2 ;; *) ARGS+=("$1"); shift ;; esac
done
exec "$BIN" -c tailwind.config.js -i input.css -o "$OUT" --minify ${ARGS[@]+"${ARGS[@]}"}
