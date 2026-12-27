#!/usr/bin/env bash
set -euo pipefail

ROOT_ENV_FILE=".env"
BLOCK_HEADER="# [solar-telegram] required environment"

usage() {
  cat <<'EOF'
Usage:
  bash core/skills/solar-telegram/scripts/onboard_telegram_env.sh

What it does:
- Creates .env if missing.
- Writes a single compact Telegram block with the *visible* configuration only.
- Preserves existing Telegram values when already defined.
- Moves TELEGRAM_BOT_TOKEN from .env to the process store: the token is an installation secret and
  lives in the process store, outside every tree the IDE indexes.
EOF
}

if [[ "${1:-}" == "--help" ]] || [[ "${1:-}" == "-h" ]]; then
  usage
  exit 0
fi

if [[ ! -f "$ROOT_ENV_FILE" ]]; then
  touch "$ROOT_ENV_FILE"
  echo "Created $ROOT_ENV_FILE"
fi

if [[ -L "$ROOT_ENV_FILE" ]]; then
  # The file behind the link is the one to rewrite: replacing the link would split them.
  ROOT_ENV_FILE="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$ROOT_ENV_FILE")"
fi

# The token or secret leaves .env only through `migrate`, which stores it first
# and leaves in place anything it could not store.
SECRETS_LOADER="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../solar-paths/scripts" && pwd)/solar_secrets.sh"
# shellcheck source=../../solar-paths/scripts/solar_secrets.sh
source "$SECRETS_LOADER"
solar_secrets_ensure >/dev/null
if ! solar_secrets_migrate "$PWD"; then
  echo "WARN: a secret is still in .env because it could not be moved to the process store (see above)." >&2
fi
secret_note="# TELEGRAM_BOT_TOKEN is deliberately absent: installation secret, process store."
if grep -Eq '^[[:space:]]*(export[[:space:]]+)?TELEGRAM_BOT_TOKEN[[:space:]]*=' "$ROOT_ENV_FILE"; then
  secret_note=""
fi

read_key() {
  local key="$1"
  if grep -Eq "^${key}=" "$ROOT_ENV_FILE"; then
    grep -E "^${key}=" "$ROOT_ENV_FILE" | tail -n1 | cut -d= -f2-
    return 0
  fi
  return 1
}

chat_id="REPLACE_ME"
parse_mode="Markdown"
disable_preview="true"

if existing="$(read_key "TELEGRAM_CHAT_ID")"; then
  chat_id="$existing"
fi
if existing="$(read_key "TELEGRAM_PARSE_MODE")"; then
  parse_mode="$existing"
fi
if existing="$(read_key "TELEGRAM_DISABLE_PREVIEW")"; then
  disable_preview="$existing"
fi

tmp="" block_file="" new_env=""
trap 'rm -f "$new_env" "$block_file" "$tmp"' EXIT
tmp="$(mktemp)"
awk '
  $0 ~ /^# TELEGRAM_BOT_TOKEN is deliberately absent/ { next }
  $0 ~ /^TELEGRAM_CHAT_ID=/ { next }
  $0 ~ /^TELEGRAM_PARSE_MODE=/ { next }
  $0 ~ /^TELEGRAM_DISABLE_PREVIEW=/ { next }
  $0 ~ /^# \[solar-telegram\] required environment$/ { next }
  { print }
' "$ROOT_ENV_FILE" >"$tmp"

insert_line="$(awk '
  $0 ~ /^# \[solar-(gateway|transport-gateway|system)\] required environment$/ {
    print NR
    exit
  }
' "$tmp")"

block_file="$(mktemp)"
{
  echo "$BLOCK_HEADER"
  if [[ -n "$secret_note" ]]; then echo "$secret_note"; fi
  echo "TELEGRAM_CHAT_ID=${chat_id}"
  echo "TELEGRAM_PARSE_MODE=${parse_mode}"
  echo "TELEGRAM_DISABLE_PREVIEW=${disable_preview}"
} >"$block_file"

# Built whole next to .env, then renamed over it: a failure halfway leaves .env as it was.
new_env="$(mktemp "$ROOT_ENV_FILE.XXXXXX")"
cp -p "$ROOT_ENV_FILE" "$new_env"    # its permissions, also when it is read-only
chflags nouchg "$new_env" 2>/dev/null || true      # not the macOS lock: the copy could not be removed
mode="$(python3 -c 'import os, sys; print(oct(os.stat(sys.argv[1]).st_mode & 0o777)[2:])' "$new_env")"
chmod u+w "$new_env"
: >"$new_env"
if [[ -n "$insert_line" ]]; then
  if (( insert_line > 1 )); then
    sed -n "1,$((insert_line - 1))p" "$tmp" >>"$new_env"
    printf '\n' >>"$new_env"
  fi
  cat "$block_file" >>"$new_env"
  printf '\n' >>"$new_env"
  sed -n "${insert_line},\$p" "$tmp" >>"$new_env"
else
  cat "$tmp" >>"$new_env"
  if [[ -s "$new_env" ]]; then
    printf '\n' >>"$new_env"
  fi
  cat "$block_file" >>"$new_env"
fi
chmod "$mode" "$new_env"
mv -f "$new_env" "$ROOT_ENV_FILE"
rm -f "$block_file" "$tmp"

echo ""
echo "OK: wrote compact Telegram block in .env."
echo "Next step: set a real TELEGRAM_CHAT_ID if still REPLACE_ME, and put"
echo "TELEGRAM_BOT_TOKEN in the process store (0600, never in the workspace):"
echo "  $(solar_secrets_file)"
