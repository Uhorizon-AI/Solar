#!/usr/bin/env bash
# Issue #235: ensure_browser.sh may only end DevTools MCP helpers whose client is gone.
# `ps` and `kill` are replaced by functions: no real process is listed or signalled.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
SCRIPT="$ROOT/core/skills/solar-browser/scripts/ensure_browser.sh"
TMP="$(mktemp -d)" || exit 1
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/ws/sun" "$TMP/ws/planets" "$TMP/ws/.solar"
echo '{}' >"$TMP/ws/.solar/settings.json"

cd "$TMP/ws"
# Set before anything runs: no case may ever launch the real browser of this machine.
cat >"$TMP/chrome" <<'S'
#!/bin/sh
echo $$ >"$FAKE_PID"
S
chmod +x "$TMP/chrome"
export SOLAR_BROWSER_BINARY="$TMP/chrome" FAKE_PID="$TMP/fake-pid"
export SOLAR_BROWSER_LOG_PATH="$TMP/log" SOLAR_BROWSER_START_TIMEOUT_SECS=1
# Without the fake the script would look for the real one: stop here instead.
[[ -x "$SOLAR_BROWSER_BINARY" ]] || { echo "FAIL the fake browser could not be created"; exit 1; }
export PS_TABLE="$TMP/ps" KILLED="$TMP/killed"
ps() {   # the columns the script asked for, out of: pid ppid etime command
  [[ -z "${PS_DENIED:-}" ]] || return 1
  local only="" table="$PS_TABLE"
  [[ "$*" != *" -p "* ]] || { only="${!#}"; table="${PS_LATER:-$PS_TABLE}"; }
  LC_ALL=C sed "s/SELF/$$/" "$table" | LC_ALL=C awk -v want="$*" -v only="$only" 'only == "" || $1 == only {
    pid = $1; ppid = $2; etime = $3; $1 = $2 = $3 = ""; sub(/^ +/, "")
    out = ""
    if (want ~ /[ ,]pid=/) out = out pid " "
    if (want ~ /ppid=/)  out = out ppid " "
    if (want ~ /etime=/) out = out etime " "
    print out $0
  }'
}
kill() {
  [[ "${!#}" != "${KILL_DENIED:-}" ]] || return 1
  echo "${!#}" >>"$KILLED"
}
cat() {   # /proc/<pid>/cgroup of a process started with systemd-run
  case "$*" in
    "/proc/${TRANSIENT:-none}/cgroup") printf '%b' "${CGROUP:-0::/user.slice/user@1000.service/app.slice/my-browser-mcp.service}" ;;
    "/proc/302/cgroup") echo "0::/user.slice/user@1000.service/init.scope" ;;
    /proc/*) return 1 ;;
    *) command cat "$@" ;;
  esac
}
curl() { return 1; }
export -f ps kill cat curl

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

check "other ways to start the helper are recognised" 0 "301 302 303 304" <<'T'
1 0 09-00:00:00 /sbin/launchd
301 1 02:00:00 sh -c npx -y chrome-devtools-mcp@latest
302 1 02:00:00 node --max-old-space-size=512 /cache/node_modules/chrome-devtools-mcp/build/src/index.js
303 1 02:00:00 node /opt/node/bin/npx -y chrome-devtools-mcp@latest
304 1 02:00:00 node /opt/node/lib/node_modules/npm/bin/npm-cli.js exec chrome-devtools-mcp@latest
T

check "a client started from a folder with the name of the package is not a helper" 0 "" <<'T'
1 0 09-00:00:00 /sbin/launchd
400 1 02:00:00 node /work/chrome-devtools-mcp/agent.js
401 1 02:00:00 sh -c node /opt/client/cli.js --mcp chrome-devtools-mcp@latest
T

export TRANSIENT=301
check "a helper started with systemd-run is kept, its client may be connected" 0 "302" <<'T'
1 0 09-00:00:00 /sbin/init
50 1 09-00:00:00 /usr/lib/systemd/systemd --user
301 50 02:00:00 npm exec chrome-devtools-mcp@latest
302 50 01:00:00 npm exec chrome-devtools-mcp@latest
T
for CGROUP in '0::/user.slice/user@1000.service/app.slice/my.service/worker' \
  '5:cpu:/\n1:name=systemd:/user.slice/user@1000.service/my.service\n0::/'; do
  export CGROUP
  check "the same with ${CGROUP%%:*} groups" 0 "302" <<'T'
1 0 09-00:00:00 /sbin/init
50 1 09-00:00:00 /usr/lib/systemd/systemd --user
301 50 02:00:00 npm exec chrome-devtools-mcp@latest
302 50 01:00:00 npm exec chrome-devtools-mcp@latest
T
done
unset TRANSIENT CGROUP

export PS_LATER="$TMP/later"
printf '301 1 00:01 /usr/bin/other\n302 1 01:00:00 chrome-devtools-mcp\n' >"$PS_LATER"
check "a pid that belongs to something else by then is not signalled" 0 "302" <<'T'
1 0 09-00:00:00 /sbin/launchd
301 1 02:00:00 chrome-devtools-mcp
302 1 01:00:00 chrome-devtools-mcp
T
unset PS_LATER

export PS_DENIED=1
check "without a process list nothing is ended" 0 "" <<'T'
301 1 02:00:00 chrome-devtools-mcp
T
grep -q "ps failed" "$TMP/out" && PASS=$((PASS + 1)) || { FAIL=$((FAIL + 1)); echo "FAIL it does not say why"; }
unset PS_DENIED

# The Chrome of these cases was opened by an agent, unless the case says otherwise.
export SOLAR_BROWSER_PROFILE_DIR="$TMP/profile"
MARK="$SOLAR_BROWSER_PROFILE_DIR/.solar-opened-by-agent"
mkdir -p "$SOLAR_BROWSER_PROFILE_DIR"
echo 900 >"$MARK"
STOP_ARGS=(--stop)
stop() {   # name, expected exit code, process table on stdin (SELF is the pid of the script)
  cat >"$PS_TABLE"
  echo "900 1 02:00:00 chrome --remote-debugging-port=9222 --user-data-dir=$SOLAR_BROWSER_PROFILE_DIR" >>"$PS_TABLE"
  : >"$KILLED"
  env -u SOLAR_ROOT -u SOLAR_BROWSER_DEBUG_PORT \
    SOLAR_WORKSPACE="$TMP/ws" SOLAR_BROWSER_SKIP_DOTENV=1 \
    bash "$SCRIPT" "${STOP_ARGS[@]}" >"$TMP/out" 2>&1
  local code=$? closed=1
  grep -qx 900 "$KILLED" && closed=0
  if [[ "$code" == "$2" && "$closed" == "$2" ]]; then
    PASS=$((PASS + 1)); echo "ok   $1"
  else
    FAIL=$((FAIL + 1)); echo "FAIL $1: exit $code"; sed 's/^/     /' "$TMP/out"
  fi
}

stop "the browser stops with only the caller's session, whatever its number of processes" 0 <<'T'
1 0 09-00:00:00 /sbin/launchd
100 1 05-00:00:00 claude
101 100 05-00:00:00 npm exec chrome-devtools-mcp@latest
102 101 05-00:00:00 chrome-devtools-mcp
103 102 05-00:00:00 node /cache/node_modules/chrome-devtools-mcp/watchdog.js
150 100 00:01 zsh
SELF 150 00:01 bash ensure_browser.sh --stop
T

stop "the browser stops when nobody uses it" 0 <<'T'
1 0 09-00:00:00 /sbin/launchd
SELF 1 00:01 bash ensure_browser.sh --stop
T

stop "a helper whose client is gone does not keep the browser" 0 <<'T'
1 0 09-00:00:00 /sbin/launchd
301 1 02:00:00 npm exec chrome-devtools-mcp@latest
302 301 02:00:00 chrome-devtools-mcp
SELF 1 00:01 bash ensure_browser.sh --stop
T

export TRANSIENT=301
stop "a helper that is a service does, its client may be connected" 1 <<'T'
1 0 09-00:00:00 /sbin/init
50 1 09-00:00:00 /usr/lib/systemd/systemd --user
301 50 02:00:00 npm exec chrome-devtools-mcp@latest
SELF 1 00:01 bash ensure_browser.sh --stop
T
unset TRANSIENT

stop "the browser is kept for a single session of someone else" 1 <<'T'
1 0 09-00:00:00 /sbin/launchd
100 1 05-00:00:00 claude
101 100 05-00:00:00 chrome-devtools-mcp
SELF 1 00:01 bash ensure_browser.sh --stop
T

stop "the browser is kept while the caller's client holds another session" 1 <<'T'
1 0 09-00:00:00 /sbin/launchd
100 1 05-00:00:00 claude
101 100 05-00:00:00 chrome-devtools-mcp
201 100 05-00:00:00 chrome-devtools-mcp
SELF 100 00:01 bash ensure_browser.sh --stop
T

stop "the browser is kept while a second session exists" 1 <<'T'
1 0 09-00:00:00 /sbin/launchd
100 1 05-00:00:00 claude
101 100 05-00:00:00 npm exec chrome-devtools-mcp@latest
102 101 05-00:00:00 chrome-devtools-mcp
200 1 03:00:00 codex
201 200 03:00:00 unknown-launcher chrome-devtools-mcp@latest
T

export PS_DENIED=1
stop "the browser is kept when nobody can tell who uses it" 1 <<<""
STOP_ARGS=(--stop --force)
stop "a forced stop that cannot find the browser does not say it stopped it" 1 <<<""
unset PS_DENIED

result() {   # name, then a command that must succeed
  if "${@:2}"; then PASS=$((PASS + 1)); echo "ok   $1"; else FAIL=$((FAIL + 1)); echo "FAIL $1"; sed 's/^/     /' "$TMP/out"; fi
}
run() {   # the script as an agent runs it
  : >"$KILLED"
  env -u SOLAR_ROOT -u SOLAR_BROWSER_DEBUG_PORT SOLAR_WORKSPACE="$TMP/ws" SOLAR_BROWSER_SKIP_DOTENV=1 \
    bash "$SCRIPT" "$@" </dev/null >"$TMP/out" 2>&1
}
run_person() {   # and as a person does, in a terminal
  : >"$KILLED"
  env -u SOLAR_ROOT -u SOLAR_BROWSER_DEBUG_PORT SOLAR_WORKSPACE="$TMP/ws" SOLAR_BROWSER_SKIP_DOTENV=1 \
    python3 -c 'import os, pty, sys; sys.exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[1:])))' \
    bash "$SCRIPT" "$@" </dev/null >"$TMP/out" 2>&1
}
closed() { grep -qx 900 "$KILLED"; }
stays() { ! closed; }
chrome="900 1 02:00:00 chrome --remote-debugging-port=9222 --user-data-dir=$SOLAR_BROWSER_PROFILE_DIR"
printf '1 0 09-00:00:00 /sbin/launchd\n%s\n' "$chrome" >"$PS_TABLE"

rm "$MARK"
run --stop; code=$?
result "an agent does not close the browser the user opened" stays
result "and it is not an error" test "$code" = 0
echo 899 >"$MARK"
run --stop
result "nor when the mark is of a browser that is gone" stays
printf '900\nother\n' >"$MARK"
run --stop
result "nor when the mark is damaged" stays
rm "$MARK"
run --start; code=$?
result "an agent does not replace the user's browser when it does not answer" stays
result "and says so" test "$code" = 1
echo 900 >"$MARK"
(   # the agent's browser closes and the user opens another between two looks at the processes
  export LOOKS="$TMP/looks"; : >"$LOOKS"
  eval "listed_$(declare -f ps)"
  ps() {
    if [[ "$*" == "-axo pid=,command=" ]]; then
      echo x >>"$LOOKS"
      if [[ "$(wc -l <"$LOOKS")" -gt 1 ]]; then listed_ps "$@" | sed 's/^900 /901 /'; return; fi
    fi
    listed_ps "$@"
  }
  export -f ps listed_ps
  run --stop
  : >"$LOOKS"
  cp "$KILLED" "$TMP/killed-stop"
  run --start
)
result "nor one that appears during an agent's --start" test ! -s "$KILLED"
cp "$TMP/killed-stop" "$KILLED"
result "nor one the user opens while the agent's is being closed" test ! -s "$KILLED"
rm "$MARK"
run --stop --force
result "--force closes it" closed
run_person --stop
result "the user closes it from a terminal" closed

# A Chrome that answers on the debug port once it is launched.
rm -f "$FAKE_PID"
export SOLAR_BROWSER_START_TIMEOUT_SECS=5
curl() { [ -s "$FAKE_PID" ]; }
export -f curl
printf '1 0 09-00:00:00 /sbin/launchd\n' >"$PS_TABLE"
rm -f "$MARK"
run --start
result "a browser opened by an agent is marked with its pid" cmp -s "$MARK" "$FAKE_PID"
run_person --start
result "the user takes it over with --start" test ! -e "$MARK"
run --start
result "an agent does not take over the user's" test ! -e "$MARK"
rm "$FAKE_PID" "$MARK" 2>/dev/null
run --start
run --start
result "a second --start of an agent keeps the mark" cmp -s "$MARK" "$FAKE_PID"
for opened in "" yes; do                   # the agent's is still open, or a new one is opened
[[ -z "$opened" ]] || rm "$FAKE_PID"
echo 1 >"$MARK"
python3 - "$SCRIPT" "$TMP" <<'P'
import os, pty, subprocess, sys
env = {**os.environ, "SOLAR_WORKSPACE": sys.argv[2] + "/ws", "SOLAR_BROWSER_SKIP_DOTENV": "1"}
env.pop("SOLAR_ROOT", None)
_, terminal = pty.openpty()
subprocess.run(["bash", sys.argv[1], "--start"], stdin=terminal, stdout=subprocess.DEVNULL, env=env)
P
result "a user's --start with its output redirected leaves none${opened:+, new browser}" test ! -e "$MARK"
done
rm "$FAKE_PID"; echo 1 >"$MARK"
run_person --start
result "a browser opened by the user has no mark" test ! -e "$MARK"
unset -f curl
unset SOLAR_BROWSER_PROFILE_DIR
curl() { return 1; }
export -f curl

utf8="$(locale -a 2>/dev/null | grep -iE '^(en_US|C)\.utf-?8$' | head -1)"
export LC_ALL="${utf8:-C}"
printf '1 0 09-00:00:00 /sbin/launchd\n70 1 02:00:00 other caf\xe9 process\n301 1 02:00:00 chrome-devtools-mcp\n' >"$TMP/bytes"
check "a process of someone else with bytes that are not UTF-8 does not break the script" 0 "301" <"$TMP/bytes"
unset LC_ALL

echo "PASS=$PASS FAIL=$FAIL"
[[ "$FAIL" -eq 0 ]]
