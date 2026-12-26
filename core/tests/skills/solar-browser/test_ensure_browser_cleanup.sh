#!/usr/bin/env bash
# Issue #235: ensure_browser.sh may only end DevTools MCP helpers whose client is gone.
# `ps` and `kill` are replaced by functions: no real process is listed or signalled.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
SCRIPT="$ROOT/core/skills/solar-browser/scripts/ensure_browser.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/ws/sun" "$TMP/ws/planets" "$TMP/ws/.solar"
echo '{}' >"$TMP/ws/.solar/settings.json"

cd "$TMP/ws"
export PS_TABLE="$TMP/ps" KILLED="$TMP/killed"
ps() {   # the columns the script asked for, out of: pid ppid etime command
  LC_ALL=C awk -v want="$*" '{
    pid = $1; ppid = $2; etime = $3; $1 = $2 = $3 = ""; sub(/^ +/, "")
    out = ""
    if (want ~ /[ ,]pid=/) out = out pid " "
    if (want ~ /ppid=/)  out = out ppid " "
    if (want ~ /etime=/) out = out etime " "
    print out $0
  }' "$PS_TABLE"
}
kill() {
  [[ "${!#}" != "${KILL_DENIED:-}" ]] || return 1
  echo "${!#}" >>"$KILLED"
}
curl() { return 1; }
export -f ps kill curl

PASS=0 FAIL=0
check() {   # name, threshold, expected pids (space separated), process table on stdin
  cat >"$PS_TABLE"
  : >"$KILLED"
  env -u SOLAR_ROOT SOLAR_WORKSPACE="$TMP/ws" SOLAR_BROWSER_SKIP_DOTENV=1 \
    SOLAR_BROWSER_MCP_LEAK_THRESHOLD="$2" bash "$SCRIPT" >"$TMP/out" 2>&1
  local got
  got="$(sort -n "$KILLED" | tr '\n' ' ' | sed 's/ $//')"
  if [[ "$got" == "$3" ]] && grep -q "Chrome is not listening" "$TMP/out"; then
    PASS=$((PASS + 1)); echo "ok   $1"
  else
    FAIL=$((FAIL + 1)); echo "FAIL $1: ended [$got], expected [$3]"; sed 's/^/     /' "$TMP/out"
  fi
}

check "live sessions are kept, however old and however many" 1 "" <<'T'
1 0 09-00:00:00 /sbin/launchd
100 1 05-00:00:00 /Applications/Client.app/client
101 100 05-00:00:00 npm exec chrome-devtools-mcp@latest --browserUrl http://127.0.0.1:9222
102 101 05-00:00:00 chrome-devtools-mcp
200 1 03:00:00 codex
201 200 03:00:00 npm exec chrome-devtools-mcp@latest --browserUrl http://127.0.0.1:9222
202 201 03:00:00 chrome-devtools-mcp
203 202 03:00:00 /opt/node/bin/node /cache/node_modules/chrome-devtools-mcp/watchdog.js
T

check "a helper chain whose client is gone is ended whole, the live one is kept" 1 "301 302 303" <<'T'
1 0 09-00:00:00 /sbin/launchd
100 1 05-00:00:00 claude
101 100 05-00:00:00 npm exec chrome-devtools-mcp@latest
102 101 05-00:00:00 chrome-devtools-mcp
301 1 02:00:00 npm exec chrome-devtools-mcp@latest
302 301 02:00:00 chrome-devtools-mcp
303 302 02:00:00 node /cache/node_modules/chrome-devtools-mcp/watchdog.js
T

check "orphans adopted by the systemd user instance are ended" 0 "301 302" <<'T'
1 0 09-00:00:00 /sbin/init splash
50 1 09-00:00:00 /usr/lib/systemd/systemd --user
301 50 02:00:00 npm exec chrome-devtools-mcp@latest
302 301 02:00:00 chrome-devtools-mcp
T

check "orphans within the threshold are left, and the oldest go first above it" 2 "301" <<'T'
1 0 09-00:00:00 /sbin/launchd
301 1 02:00:00 chrome-devtools-mcp
302 1 01:00:00 chrome-devtools-mcp
303 1 30:00 chrome-devtools-mcp
T

check "a client that only names the package in its arguments is never ended" 0 "" <<'T'
1 0 09-00:00:00 /sbin/launchd
400 1 02:00:00 codex exec -c mcp_servers.chrome.args=["-y","chrome-devtools-mcp@latest"]
401 1 02:00:00 node /opt/client/cli.js --mcp chrome-devtools-mcp@latest
402 1 02:00:00 tail -f /tmp/chrome-devtools-mcp.log
T

check "a parent that cannot be identified keeps the helper" 0 "" <<'T'
1 0 09-00:00:00 /opt/client/agent
301 1 02:00:00 npm exec chrome-devtools-mcp@latest
302 999 02:00:00 chrome-devtools-mcp
T

check "a package that only starts with the same name is not a helper" 0 "" <<'T'
1 0 09-00:00:00 /sbin/launchd
400 1 02:00:00 node /work/chrome-devtools-mcp-tools/agent.js
401 400 02:00:00 npm exec chrome-devtools-mcp@latest
T

check "only the init of the system adopts orphans, not any process called init" 0 "" <<'T'
1 0 09-00:00:00 /init
60 1 02:00:00 /init
301 60 02:00:00 npm exec chrome-devtools-mcp@latest
302 301 02:00:00 chrome-devtools-mcp
T

KILL_DENIED=301
export KILL_DENIED
check "a helper that cannot be ended does not use up the excess" 1 "302" <<'T'
1 0 09-00:00:00 /sbin/launchd
301 1 02:00:00 chrome-devtools-mcp
302 1 01:00:00 chrome-devtools-mcp
T
unset KILL_DENIED

utf8="$(locale -a 2>/dev/null | grep -iE '^(en_US|C)\.utf-?8$' | head -1)"
export LC_ALL="${utf8:-C}"
printf '1 0 09-00:00:00 /sbin/launchd\n70 1 02:00:00 other caf\xe9 process\n301 1 02:00:00 chrome-devtools-mcp\n' >"$TMP/bytes"
check "a process of someone else with bytes that are not UTF-8 does not break the script" 0 "301" <"$TMP/bytes"
unset LC_ALL

echo "PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" -eq 0 ]]
