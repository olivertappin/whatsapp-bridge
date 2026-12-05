#!/usr/bin/env bash
# Fetch the WhatsApp pairing QR code from WAHA and open it (macOS Preview).
# Used by `make qr`. Scan it in WhatsApp > Settings > Linked devices > Link a device.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$SCRIPT_DIR/.."
ENV_FILE="${ENV_FILE:-$ROOT/.env}"

env_get() {
  [ -f "$ENV_FILE" ] || return 0
  local line
  line="$(grep -E "^[[:space:]]*$1=" "$ENV_FILE" | tail -n 1 || true)"
  line="${line#*=}"
  line="${line%\"}"; line="${line#\"}"
  line="${line%\'}"; line="${line#\'}"
  printf '%s' "$line"
}

API_KEY="${WAHA_API_KEY:-$(env_get WAHA_API_KEY)}"
SESSION="${WAHA_SESSION:-$(env_get WAHA_SESSION)}"; SESSION="${SESSION:-default}"
PORT="${WAHA_HOST_PORT:-$(env_get WAHA_HOST_PORT)}"; PORT="${PORT:-3000}"
BASE="http://127.0.0.1:$PORT"
OUT="$ROOT/data/qr.png"

[ -n "$API_KEY" ] || { echo "qr: WAHA_API_KEY not set" >&2; exit 2; }
HDR=(-H "X-Api-Key: $API_KEY")

status() {
  curl -fsS "${HDR[@]}" "$BASE/api/sessions/$SESSION" 2>/dev/null \
    | sed -n 's/.*"status"[[:space:]]*:[[:space:]]*"\([A-Z_]*\)".*/\1/p'
}

echo "Waiting for session '$SESSION' to be ready for pairing..."
for _ in $(seq 1 45); do
  S="$(status || true)"
  case "$S" in
    WORKING) echo "Session is already paired and WORKING - nothing to do."; exit 0 ;;
    SCAN_QR_CODE) break ;;
    *) sleep 2 ;;
  esac
done
[ "${S:-}" = "SCAN_QR_CODE" ] || {
  echo "qr: session status is '${S:-unreachable}', expected SCAN_QR_CODE." >&2
  echo "    Check 'make logs' (the orchestrator creates the session on startup)." >&2
  exit 1
}

mkdir -p "$(dirname "$OUT")"
curl -fsS "${HDR[@]}" -H "Accept: image/png" \
  "$BASE/api/$SESSION/auth/qr?format=image" -o "$OUT"
echo "QR saved to $OUT - scan it within ~20s (rerun 'make qr' if it expires)."
command -v open >/dev/null && open "$OUT"
