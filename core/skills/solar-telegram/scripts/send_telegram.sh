#!/usr/bin/env bash
set -euo pipefail

# Only callers requesting a linked delivery distinguish safe retry from other failures.
not_sent=1
if [[ "${SOLAR_TELEGRAM_PRINT_MESSAGE_ID:-}" == "1" ]]; then
  not_sent=80
fi
readonly not_sent

ROOT_ENV_FILE=".env"
parse_mode_default="Markdown"
disable_preview_default="true"

usage() {
  cat <<'EOF'
Usage:
  bash core/skills/solar-telegram/scripts/send_telegram.sh "Message text"
  echo "Message text" | bash core/skills/solar-telegram/scripts/send_telegram.sh

Behavior:
- Loads `.env` for visible configuration only (chat id, parse mode, preview).
- TELEGRAM_PARSE_MODE=none sends plain text (no parse_mode): use it for text you
  do not control, such as titles or paths, where a stray `_` or `*` would make
  Telegram reject the message with HTTP 400.
- Takes TELEGRAM_BOT_TOKEN from the environment. It is never read from `.env`,
  and this script does not open the installation secret store: the Solar runtime
  that calls it (gateway, task notifier, MCP send tool) puts the token in the
  environment after passing its own gate.
EOF
}

if [[ "${1:-}" == "--help" ]] || [[ "${1:-}" == "-h" ]]; then
  usage
  exit 0
fi

# Preserve caller overrides across `.env` sourcing (e.g. calendar-sync forces HTML;
# async-tasks notify forces origin chat_id).
_PRESERVE_PARSE_MODE="${TELEGRAM_PARSE_MODE-__UNSET__}"
_PRESERVE_DISABLE_PREVIEW="${TELEGRAM_DISABLE_PREVIEW-__UNSET__}"
_PRESERVE_CHAT_ID="${TELEGRAM_CHAT_ID-__UNSET__}"
# The token is an installation secret: whatever a workspace `.env` still says
# about it is ignored, including an empty value.
_PRESERVE_BOT_TOKEN="${TELEGRAM_BOT_TOKEN-__UNSET__}"

if [[ -f "$ROOT_ENV_FILE" ]]; then
  set -a
  # shellcheck source=/dev/null
  source "$ROOT_ENV_FILE"
  set +a
fi

if [[ "$_PRESERVE_PARSE_MODE" != "__UNSET__" ]]; then
  TELEGRAM_PARSE_MODE="$_PRESERVE_PARSE_MODE"
fi
if [[ "$_PRESERVE_DISABLE_PREVIEW" != "__UNSET__" ]]; then
  TELEGRAM_DISABLE_PREVIEW="$_PRESERVE_DISABLE_PREVIEW"
fi
if [[ "$_PRESERVE_CHAT_ID" != "__UNSET__" ]]; then
  TELEGRAM_CHAT_ID="$_PRESERVE_CHAT_ID"
fi
if [[ "$_PRESERVE_BOT_TOKEN" == "__UNSET__" ]]; then
  unset TELEGRAM_BOT_TOKEN
else
  TELEGRAM_BOT_TOKEN="$_PRESERVE_BOT_TOKEN"
fi
unset _PRESERVE_PARSE_MODE _PRESERVE_DISABLE_PREVIEW _PRESERVE_CHAT_ID _PRESERVE_BOT_TOKEN

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
  echo "Missing required key: TELEGRAM_BOT_TOKEN"
  echo "It is an installation secret held by the Solar process, not by the"
  echo "workspace. To send from an agent, use the gated MCP operation"
  echo "telegram.send (through solar_execute), which needs an approval granted out of band."
  exit "$not_sent"
fi

if [[ -z "${TELEGRAM_CHAT_ID:-}" ]]; then
  echo "Missing required key: TELEGRAM_CHAT_ID"
  echo "Define it in .env (root) or environment."
  exit "$not_sent"
fi

# Exit 80 is reserved for definite non-delivery. Never propagate a curl exit code.
if ! command -v python3 >/dev/null 2>&1; then
  echo "Missing dependency: python3"
  exit "$not_sent"
fi

if ! command -v curl >/dev/null 2>&1; then
  echo "Missing dependency: curl"
  exit "$not_sent"
fi

msg="${1:-}"
if [[ -z "$msg" ]]; then
  if [ ! -t 0 ]; then
    msg="$(cat)"
  fi
fi

if [[ -z "$msg" ]]; then
  echo "Message is required."
  usage
  exit "$not_sent"
fi

parse_mode="${TELEGRAM_PARSE_MODE:-$parse_mode_default}"
disable_preview="${TELEGRAM_DISABLE_PREVIEW:-$disable_preview_default}"

api_url="https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage"
curl_args=(
  --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}"
  --data-urlencode "text=${msg}"
  --data-urlencode "disable_web_page_preview=${disable_preview}"
)
if [[ "$(printf '%s' "$parse_mode" | tr '[:upper:]' '[:lower:]')" != "none" ]]; then
  curl_args+=(--data-urlencode "parse_mode=${parse_mode}")
fi
# Keep the error body for explicit API rejections. Never retry a POST or echo its payload.
resp="$(curl -q -sS --write-out '\n%{http_code}' -X POST "$api_url" "${curl_args[@]}")" || exit 1
result="$(printf '%s' "$resp" | python3 -c '
import json, sys

body, _, status = sys.stdin.read().rpartition("\n")
data = json.loads(body)
# A proxy failure or contradictory response cannot prove non-delivery.
if status not in ("200", "400", "401", "403", "404", "429"):
    sys.exit(1)
if status != "200" and data.get("ok") is False and data.get("error_code") == int(status):
    print("rejected")
elif status == "200" and data.get("ok") is True:
    message = data.get("result")
    ref = message.get("message_id") if isinstance(message, dict) else None
    print(ref if type(ref) is int and ref > 0 else "unlinked")
else:
    sys.exit(1)
' 2>/dev/null)" || { echo "Telegram delivery could not be confirmed." >&2; exit 1; }

if [[ "$result" == rejected ]]; then
  echo "Telegram rejected the message." >&2
  exit "$not_sent"
fi
echo "OK: message sent to Telegram chat ${TELEGRAM_CHAT_ID}."
if [[ "${SOLAR_TELEGRAM_PRINT_MESSAGE_ID:-}" == "1" && "$result" != unlinked ]]; then
  echo "MESSAGE_ID: $result"
fi
