#!/usr/bin/env bash
# Regression (#232): onboarding takes a secret out of `.env` only once the
# process store holds it. Fixtures only: the machine's real store is never used.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILLS="$(cd "$SCRIPT_DIR/../../../skills" && pwd)"

PASS=0
FAIL=0
assert_ok() {
  local label="$1"
  shift
  if "$@"; then
    echo "PASS: $label"; PASS=$((PASS + 1))
  else
    echo "FAIL: $label" >&2; FAIL=$((FAIL + 1))
  fi
}
refute() { ! "$@"; }

TMP="$(mktemp -d)"
trap 'chmod -R u+rwx "$TMP" 2>/dev/null || true; rm -rf "$TMP"' EXIT

check() {
  local name="$1" script="$2" key="$3" visible="$4"
  local ws="$TMP/$name" store out
  store="$ws-store/installation.env"
  mkdir -p "$ws"
  run() { (cd "$ws" && SOLAR_SECRETS_FILE="$store" bash "$script" 2>&1); }

  printf '%s=REPLACE_ME\n' "$key" >"$ws/.env"
  run >/dev/null
  assert_ok "$name: drops the old placeholder" refute grep -q "^$key=" "$ws/.env"
  assert_ok "$name: does not store the placeholder" refute grep -q REPLACE_ME "$store"

  printf 'OTHER=1\n%s=value-one\n' "$key" >"$ws/.env"
  out="$(run)"
  assert_ok "$name: moves the secret to an empty store" grep -qx "$key=value-one" "$store"
  assert_ok "$name: then removes it from .env" refute grep -q "^$key=" "$ws/.env"
  assert_ok "$name: keeps unrelated keys" grep -qx "OTHER=1" "$ws/.env"
  assert_ok "$name: writes its block" grep -q "^$visible=" "$ws/.env"
  assert_ok "$name: never prints the value" refute grep -q "value-one" <<<"$out"
  cp "$ws/.env" "$TMP/once"
  run >/dev/null
  assert_ok "$name: a second run adds and drops nothing" diff -B "$TMP/once" "$ws/.env"

  printf '%s=value-one\n' "$key" >>"$ws/.env"
  run >/dev/null
  assert_ok "$name: removes a copy the store already has" refute grep -q "^$key=" "$ws/.env"

  printf '%s=value-two\n' "$key" >>"$ws/.env"
  out="$(run)"
  assert_ok "$name: keeps a value the store does not have" grep -qx "$key=value-two" "$ws/.env"
  assert_ok "$name: the store keeps its own value" grep -qx "$key=value-one" "$store"
  assert_ok "$name: reports it" grep -q "still in .env" <<<"$out"
  assert_ok "$name: does not claim it is absent" refute grep -q "$key is deliberately absent" "$ws/.env"

  printf '%s=REPLACE_ME\n' "$key" >"$store"
  run >/dev/null
  assert_ok "$name: a placeholder in the store does not block the secret" grep -qx "$key=value-two" "$store"
  assert_ok "$name: and it leaves .env" refute grep -q "^$key=" "$ws/.env"

  mv "$ws/.env" "$TMP/$name-real.env"
  ln -s "$TMP/$name-real.env" "$ws/.env"
  printf 'LINKED=1\n' >"$TMP/$name-real.env"
  chmod 640 "$TMP/$name-real.env"
  run >/dev/null
  assert_ok "$name: keeps a linked .env linked" test -L "$ws/.env"
  assert_ok "$name: writes the file behind the link" grep -q "^$visible=" "$TMP/$name-real.env"
  assert_ok "$name: with the permissions it had" \
    test "$(python3 -c 'import os, sys; print(oct(os.stat(sys.argv[1]).st_mode)[-3:])' "$TMP/$name-real.env")" = 640
  printf 'LINKED=1\n' >"$TMP/$name-real.env"
  chmod 400 "$TMP/$name-real.env"
  assert_ok "$name: a read-only .env does not stop it" run
  assert_ok "$name: and it stays read-only" \
    test "$(python3 -c 'import os, sys; print(oct(os.stat(sys.argv[1]).st_mode)[-3:])' "$TMP/$name-real.env")" = 400
  # macOS "Locked": it cannot be written, and no locked copy with the secrets may stay beside it.
  if chflags uchg "$TMP/$name-real.env" 2>/dev/null; then
    printf 'LINKED=1\n' >"$TMP/$name-expected"
    chflags nouchg "$TMP/$name-real.env"
    chmod 600 "$TMP/$name-real.env"
    cp "$TMP/$name-expected" "$TMP/$name-real.env"
    chflags uchg "$TMP/$name-real.env"
    assert_ok "$name: a locked .env is refused" refute run
    chflags nouchg "$TMP/$name-real.env"
    assert_ok "$name: and left as it was" cmp -s "$TMP/$name-expected" "$TMP/$name-real.env"
    assert_ok "$name: with no copy beside it" test -z "$(find "$TMP" -maxdepth 1 -name "$name-real.env.*")"
  fi
  rm "$ws/.env"

  # A store that cannot be created: a file sits where its folder should be.
  printf '%s=value-three\n' "$key" >"$ws/.env"
  : >"$TMP/$name-blocker"
  store="$TMP/$name-blocker/installation.env"
  run >/dev/null || true
  assert_ok "$name: keeps the secret when the store is not available" grep -qx "$key=value-three" "$ws/.env"
}

# A write that fails halfway (full disk, interruption) leaves .env as it was.
interrupted="$TMP/interrupted"
mkdir -p "$interrupted/bin"
printf '#!/bin/sh\ncase "$1$2" in -n*p) exit 1 ;; esac\nexec /usr/bin/sed "$@"\n' >"$interrupted/bin/sed"
chmod +x "$interrupted/bin/sed"
printf 'OTHER_SECRET=keep\n\n# [solar-gateway] required environment\nSOLAR_WS_PORT=1\n' >"$interrupted/.env"
cp "$interrupted/.env" "$TMP/before"
(cd "$interrupted" && PATH="$interrupted/bin:$PATH" SOLAR_SECRETS_FILE="$TMP/interrupted-store/installation.env" \
  bash "$SKILLS/solar-telegram/scripts/onboard_telegram_env.sh" >/dev/null 2>&1) && failed=0 || failed=1
assert_ok "interrupted: the script fails" test "$failed" -eq 1
assert_ok "interrupted: .env is untouched" cmp -s "$TMP/before" "$interrupted/.env"
assert_ok "interrupted: no copy of .env is left behind" test -z "$(find "$interrupted" -name '.env.*')"

check telegram "$SKILLS/solar-telegram/scripts/onboard_telegram_env.sh" TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID
check gateway "$SKILLS/solar-gateway/scripts/onboard_websocket_env.sh" SOLAR_N8N_WEBHOOK_SECRET SOLAR_WS_PORT

echo ""
echo "Summary: PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" -eq 0 ]]
