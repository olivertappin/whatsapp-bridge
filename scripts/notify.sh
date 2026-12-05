#!/usr/bin/env bash
# Send a proactive WhatsApp alert from the Mac Mini via the orchestrator.
#
#   scripts/notify.sh "Backup finished"
#   scripts/notify.sh -t "CI" "Build #42 failed on main"
#   df -h / | scripts/notify.sh -t "Disk usage"        # message from stdin
#
# Config (env vars override .env in the repo root):
#   INTERNAL_NOTIFY_TOKEN   bearer token (required)
#   NOTIFY_URL              default http://127.0.0.1:${ORCHESTRATOR_HOST_PORT:-8000}/internal/notify
#
# Exit codes: 0 queued, 1 request failed, 2 usage error.
# Compatible with the stock macOS bash 3.2 and curl; no jq required.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ENV_FILE:-$SCRIPT_DIR/../.env}"

usage() {
  cat >&2 <<EOF
Usage: $(basename "$0") [-t TITLE] [-c CHAT_JID] [MESSAGE...]
  -t TITLE     Bold title line prepended to the message
  -c CHAT_JID  Destination JID (must be in ALLOWED_SENDER_JID; default: first entry)
  -h           Show this help
If MESSAGE is omitted it is read from stdin.
EOF
  exit 2
}

# Read KEY from .env without executing it (safe against arbitrary shell in .env).
env_get() {
  [ -f "$ENV_FILE" ] || return 0
  local line
  line="$(grep -E "^[[:space:]]*$1=" "$ENV_FILE" | tail -n 1 || true)"
  line="${line#*=}"
  line="${line%\"}"; line="${line#\"}"
  line="${line%\'}"; line="${line#\'}"
  printf '%s' "$line"
}

json_escape() {
  local s
  # Drop control chars other than \t \n \r, then escape for JSON.
  s="$(printf '%s' "$1" | LC_ALL=C tr -d '\000-\010\013\014\016-\037')"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\t'/\\t}"
  s="${s//$'\r'/\\r}"
  s="${s//$'\n'/\\n}"
  printf '"%s"' "$s"
}

TITLE=""
CHAT=""
while getopts ":t:c:h" opt; do
  case "$opt" in
    t) TITLE="$OPTARG" ;;
    c) CHAT="$OPTARG" ;;
    h|*) usage ;;
  esac
done
shift $((OPTIND - 1))

if [ "$#" -gt 0 ]; then
  MESSAGE="$*"
elif [ ! -t 0 ]; then
  MESSAGE="$(cat)"
else
  usage
fi
[ -n "${MESSAGE//[[:space:]]/}" ] || { echo "notify: message is empty" >&2; exit 2; }

TOKEN="${INTERNAL_NOTIFY_TOKEN:-$(env_get INTERNAL_NOTIFY_TOKEN)}"
[ -n "$TOKEN" ] || { echo "notify: INTERNAL_NOTIFY_TOKEN not set (env or $ENV_FILE)" >&2; exit 2; }
PORT="${ORCHESTRATOR_HOST_PORT:-$(env_get ORCHESTRATOR_HOST_PORT)}"
URL="${NOTIFY_URL:-http://127.0.0.1:${PORT:-8000}/internal/notify}"

BODY="{\"message\":$(json_escape "$MESSAGE")"
[ -n "$TITLE" ] && BODY="$BODY,\"title\":$(json_escape "$TITLE")"
[ -n "$CHAT" ] && BODY="$BODY,\"chat_id\":$(json_escape "$CHAT")"
BODY="$BODY}"

# Token is passed via a process-substitution header file so it never appears in `ps`.
if ! RESPONSE="$(printf '%s' "$BODY" | curl --silent --show-error --fail-with-body \
      --max-time 15 --retry 3 --retry-connrefused --retry-delay 2 \
      -H @<(printf 'Authorization: Bearer %s\n' "$TOKEN") \
      -H 'Content-Type: application/json' \
      -X POST --data-binary @- "$URL")"; then
  echo "notify: failed to queue alert -> ${RESPONSE:-no response}" >&2
  exit 1
fi
echo "notify: $RESPONSE"
