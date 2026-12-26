#!/usr/bin/env bash
# Regression (#232): sync removes only what Solar published, never follows a
# symlinked destination, and leaves an unreadable VS Code settings file alone.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYNC_SCRIPT="$(cd "$SCRIPT_DIR/../../../skills/solar-client/scripts" && pwd)/sync-clients.sh"
SOLAR_INSTALL="$(cd "$(dirname "$SYNC_SCRIPT")/../../../.." && pwd)"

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
absent() { [[ ! -e "$1" && ! -L "$1" ]]; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# shellcheck source=../../support/shell_runtime_guard.sh
source "$SCRIPT_DIR/../../support/shell_runtime_guard.sh"
mkdir -p "$TMP/guard-bin" "$TMP/guard-runtime"
printf '#!/usr/bin/env bash\nexit 1\n' >"$TMP/guard-bin/launchctl"
chmod +x "$TMP/guard-bin/launchctl"
export PATH="$TMP/guard-bin:${PATH}"
unset SOLAR_APP_DATA
export SOLAR_RUNTIME_ROOT="$TMP/guard-runtime"
export SOLAR_CLIENT_LAUNCHCTL="$TMP/guard-bin/launchctl"
solar_test_guard

new_ws() {
  mkdir -p "$1/sun" "$1/.solar" "$1/planets/demo/skills/tool" "$1/planets/demo/agents" "$1/planets/demo/commands"
  echo '{"layout":"solar-client-v1.2","core_source":"global","requires_global_client":true}' >"$1/.solar/settings.json"
  printf -- '---\nname: tool\ndescription: fixture\n---\n' >"$1/planets/demo/skills/tool/SKILL.md"
  echo 'agent' >"$1/planets/demo/agents/helper.md"
  printf 'command\nprompt\n' >"$1/planets/demo/commands/go.md"
}
run_sync() {
  local ws="$1"
  shift
  (cd "$ws" && SOLAR_ROOT="$SOLAR_INSTALL" bash "$SYNC_SCRIPT" "$@")
}
IDES=(--claude-only --cursor-only --gemini-only)
user_files() {
  local dir
  for dir in .claude/skills .cursor/skills .gemini/skills; do echo "$dir/mine/SKILL.md"; done
  for dir in .claude/agents .cursor/agents .claude/commands .cursor/commands; do echo "$dir/mine.md"; done
  echo .gemini/commands/mine.toml
}
plant_user_files() {
  local f
  while IFS= read -r f; do mkdir -p "$1/$(dirname "$f")"; echo "user content" >"$1/$f"; done < <(user_files)
}
check_user_files() {
  local f
  while IFS= read -r f; do assert_ok "$2: keeps $f" grep -qx "user content" "$1/$f"; done < <(user_files)
}

# --- personal resources present before the first sync that records ownership
WS="$TMP/ws"
new_ws "$WS"
plant_user_files "$WS"
# What a version without the record left behind: links and generated toml.
ln -s "$WS/planets/gone/skills/old" "$WS/.claude/skills/gone:old"
ln -s "$WS/planets/gone/agents/old.md" "$WS/.claude/agents/gone:old.md"
ln -s "$TMP/elsewhere" "$WS/.claude/skills/my-link"
# The install or the workspace was somewhere else before.
ln -s "$TMP/old-install/core/skills/solar-retired" "$WS/.claude/skills/solar-retired"
ln -s "$TMP/old-ws/planets/demo/skills/retired" "$WS/.claude/skills/demo:retired"
ln -s "$TMP/old-install/core/skills/other" "$WS/.claude/skills/my-broken-link"
ln -s "$TMP/old-ws/planets/demo/myskills/mine" "$WS/.claude/skills/demo:mine"
mkdir -p "$WS/.agents/skills/demo:tool"
printf '# Auto-generated from x by sync-clients.sh\n' >"$WS/.gemini/commands/gone:old.toml"
mkdir -p "$WS/.cursor/skills/demo:tool"
echo 'older copy' >"$WS/.cursor/skills/demo:tool/SKILL.md"
first="$(run_sync "$WS" "${IDES[@]}")"
check_user_files "$WS" "first sync"
assert_ok "first sync removes a stale Solar skill link" absent "$WS/.claude/skills/gone:old"
assert_ok "first sync removes a stale Solar agent link" absent "$WS/.claude/agents/gone:old.md"
assert_ok "first sync removes a stale generated command" absent "$WS/.gemini/commands/gone:old.toml"
assert_ok "keeps a link that does not point at Solar" test -L "$WS/.claude/skills/my-link"
assert_ok "refreshes a copy made before the record existed" \
  cmp -s "$WS/planets/demo/skills/tool/SKILL.md" "$WS/.cursor/skills/demo:tool/SKILL.md"
assert_ok "keeps aside the copy it replaced" grep -qx "older copy" \
  "$(echo "$WS"/.cursor/.replaced-by-solar/*/skills/demo:tool/SKILL.md)"
assert_ok "says where it is" grep -q "replaced-by-solar" <<<"$first"
assert_ok "removes a broken link to a previous install" absent "$WS/.claude/skills/solar-retired"
assert_ok "names the broken links it removes" grep -q "removed the broken link .*solar-retired ->" <<<"$first"
assert_ok "removes a broken link to a previous workspace" absent "$WS/.claude/skills/demo:retired"
assert_ok "keeps a broken link to another kind of folder" test -L "$WS/.claude/skills/demo:mine"
assert_ok "keeps a broken link with a name of the user's" test -L "$WS/.claude/skills/my-broken-link"
agents="$(run_sync "$WS" --antigravity-only)"
assert_ok "the .agents notice gets through an update" grep -q "  ! Antigravity already has 'demo:tool'" <<<"$agents"
assert_ok "first sync says it left personal entries" grep -q "left unchanged" <<<"$first"

# `solar client update` filters the sync output: the notice has to get through.
mkdir -p "$TMP/update-logs"
shown="$(bash -c 'source "$1"; solar_client_update_view "$2"' _ \
  "$(dirname "$SYNC_SCRIPT")/client_lib.sh" "$TMP/update-logs/view.log" <<<"$first" || true)"
assert_ok "update shows the notice too" grep -q "left unchanged" <<<"$shown"

echo 'changed since' >>"$WS/planets/demo/skills/tool/SKILL.md"
ln -s "/Volumes/unmounted/core/skills/later" "$WS/.claude/skills/later"
second="$(run_sync "$WS" "${IDES[@]}")"
check_user_files "$WS" "second sync"
assert_ok "with a record, a broken link it does not list stays" test -L "$WS/.claude/skills/later"
assert_ok "keeps aside nothing on the next sync" test "$(ls "$WS/.cursor/.replaced-by-solar" | wc -l | tr -d ' ')" = 1
assert_ok "does not repeat the notice on every sync" bash -c '! grep -q "left unchanged" <<<"$1"' _ "$second"

# --- a published resource still goes away with its source
rm -rf "$WS/planets/demo/skills/tool" "$WS/planets/demo/agents/helper.md" "$WS/planets/demo/commands/go.md"
run_sync "$WS" "${IDES[@]}" >/dev/null
for gone in .claude/skills/demo:tool .cursor/skills/demo:tool .gemini/skills/demo:tool \
  .claude/agents/demo:helper.md .cursor/agents/demo:helper.md \
  .claude/commands/demo:go.md .cursor/commands/demo:go.md .gemini/commands/demo:go.toml; do
  assert_ok "prunes published $gone" absent "$WS/$gone"
done
check_user_files "$WS" "after prune"

# --- a personal resource that uses a catalog name is not replaced
printf 'personal\n' >"$WS/.cursor/commands/demo:late.md"
mkdir -p "$WS/.claude/skills/demo:late"
printf 'personal\n' >"$WS/.claude/skills/demo:late/SKILL.md"
echo 'catalog' >"$WS/planets/demo/commands/late.md"
mkdir -p "$WS/planets/demo/skills/late"
printf -- '---\nname: late\ndescription: fixture\n---\n' >"$WS/planets/demo/skills/late/SKILL.md"
run_sync "$WS" "${IDES[@]}" >/dev/null
assert_ok "keeps a personal command with a catalog name" grep -qx personal "$WS/.cursor/commands/demo:late.md"
assert_ok "keeps a personal skill with a catalog name" grep -qx personal "$WS/.claude/skills/demo:late/SKILL.md"

# --- symlinked destinations are refused
for shape in parent child; do
  LWS="$TMP/ws-$shape"
  new_ws "$LWS"
  for client in .claude .cursor .gemini .agents; do
    real="$TMP/real-$shape/$client"
    mkdir -p "$real/skills/mine"
    echo "user content" >"$real/skills/mine/SKILL.md"
    if [[ "$shape" == parent ]]; then
      ln -s "$real" "$LWS/$client"
    else
      mkdir -p "$LWS/$client"
      ln -s "$real/skills" "$LWS/$client/skills"
    fi
  done
  out="$(run_sync "$LWS" "${IDES[@]}" --antigravity-only)"
  for client in .claude .cursor .gemini .agents; do
    real="$TMP/real-$shape/$client"
    assert_ok "$shape symlink: $client target is untouched" \
      test "$(find "$real" -mindepth 1 | wc -l | tr -d ' ')" = 3
  done
  assert_ok "$shape symlink: is reported" grep -q "is a symlink; leaving it untouched" <<<"$out"
done

# A linked settings file alone does not stop the client.
SWS="$TMP/ws-settings"
new_ws "$SWS"
mkdir -p "$SWS/.gemini"
echo '{}' >"$TMP/gemini-settings.json"
ln -s "$TMP/gemini-settings.json" "$SWS/.gemini/settings.json"
run_sync "$SWS" --gemini-only >/dev/null
assert_ok "a linked .gemini/settings.json does not stop the sync" test -L "$SWS/.gemini/skills/demo:tool"

# --- VS Code settings
VWS="$TMP/ws-vscode"
new_ws "$VWS"
mkdir -p "$VWS/.vscode"
for text in $'{\n  // a comment\n  "editor.tabSize": 3\n}' $'{\n  "editor.tabSize": 3,\n}' '["not an object"]'; do
  printf '%s\n' "$text" >"$VWS/.vscode/settings.json"
  cp "$VWS/.vscode/settings.json" "$TMP/before.json"
  out="$(run_sync "$VWS" --vscode-only --cursor-only)"
  assert_ok "unparseable VS Code settings stay byte for byte" cmp -s "$TMP/before.json" "$VWS/.vscode/settings.json"
  assert_ok "unparseable VS Code settings are reported" grep -q "settings.json.*not plain JSON" <<<"$out"
  assert_ok "the remaining clients still sync" test -d "$VWS/.cursor/skills/demo:tool"
done
echo '{"editor.tabSize": 3}' >"$VWS/.vscode/settings.json"
run_sync "$VWS" --vscode-only >/dev/null
assert_ok "valid VS Code settings keep the user's keys" python3 -c \
  'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(d["editor.tabSize"] != 3 or "git.scanRepositories" not in d)' \
  "$VWS/.vscode/settings.json"

echo ""
echo "Summary: PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" -eq 0 ]]
