#!/usr/bin/env bash
# Without --start: only MCP cleanup + readiness check; does NOT launch Chrome.
# With --start: launch Chrome if the debug port is not already responding.
# With --stop: terminate Chrome using this profile + debug port (see list_daemon_pids), if an
# agent opened it. The one a person opened stays open, unless a person asks or with --force.
# Usage: ensure_browser.sh [--start|--stop] [--force]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../solar-paths/scripts/resolve_solar_paths.sh
source "$SCRIPT_DIR/../../solar-paths/scripts/resolve_solar_paths.sh"
solar_resolve_paths --quiet
cd "$SOLAR_WORKSPACE"

WANT_START=false
WANT_STOP=false
WANT_FORCE=false
for arg in "$@"; do
  case "$arg" in
    --start) WANT_START=true ;;
    --stop) WANT_STOP=true ;;
    --force) WANT_FORCE=true ;;
    -h|--help)
      echo "Usage: $(basename "$0") [--start|--stop] [--force]" >&2
      echo "  (default)  End orphaned MCP helpers above the threshold; exit 0 if Chrome answers on the debug port, else 1 without launching." >&2
      echo "  --start    Launch Chrome (if needed) until the debug port is ready." >&2
      echo "  --stop     Stop Chrome bound to SOLAR_BROWSER_PROFILE_DIR + debug port. From an agent, only if an agent opened it." >&2
      echo "  --force    With --stop, force shutdown even if active chrome-devtools-mcp processes are detected or the user opened the browser." >&2
      exit 0
      ;;
    *)
      echo "Unknown option: $arg (try --start, --stop, --force, or --help)" >&2
      exit 1
      ;;
  esac
done

if [[ "$WANT_START" == "true" && "$WANT_STOP" == "true" ]]; then
  echo "Use either --start or --stop, not both." >&2
  exit 1
fi

if [[ "$WANT_FORCE" == "true" && "$WANT_STOP" != "true" ]]; then
  echo "--force is only valid together with --stop." >&2
  exit 1
fi

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

# A caller that already resolved the settings (Solar MCP browser.read validates the three
# SOLAR_BROWSER_* keys itself) sets SOLAR_BROWSER_SKIP_DOTENV=1 so this script never executes the
# workspace .env: sourcing runs every line of it, not only those keys.
if [[ -f ".env" && "${SOLAR_BROWSER_SKIP_DOTENV:-}" != "1" ]]; then
  set -a
  # shellcheck source=/dev/null
  source ".env"
  set +a
fi

BROWSER_HOST="${SOLAR_BROWSER_DEBUG_HOST:-127.0.0.1}"
BROWSER_PORT="${SOLAR_BROWSER_DEBUG_PORT:-9222}"
BROWSER_PROFILE_DIR="${SOLAR_BROWSER_PROFILE_DIR:-/tmp/com.solar.browser-profile}"
BROWSER_LOG_PATH="${SOLAR_BROWSER_LOG_PATH:-/tmp/com.solar.browser.log}"
START_TIMEOUT="${SOLAR_BROWSER_START_TIMEOUT_SECS:-15}"
MCP_LEAK_THRESHOLD="${SOLAR_BROWSER_MCP_LEAK_THRESHOLD:-${SOLAR_SYSTEM_MAX_BROWSER_MCP_PROCS:-3}}"

browser_debug_url() {
  echo "http://${BROWSER_HOST}:${BROWSER_PORT}/json/version"
}

browser_ready() {
  curl --silent --show-error --fail --max-time 2 "$(browser_debug_url)" >/dev/null 2>&1
}

find_browser_binary() {
  if [[ -n "${SOLAR_BROWSER_BINARY:-}" && -x "${SOLAR_BROWSER_BINARY}" ]]; then
    echo "${SOLAR_BROWSER_BINARY}"
    return 0
  fi

  local candidates=(
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    "$HOME/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary"
    "$HOME/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary"
    "/Applications/Chromium.app/Contents/MacOS/Chromium"
    "$HOME/Applications/Chromium.app/Contents/MacOS/Chromium"
  )
  local candidate
  for candidate in "${candidates[@]}"; do
    if [[ -x "$candidate" ]]; then
      echo "$candidate"
      return 0
    fi
  done

  return 1
}

# The helper itself, not a client or a log viewer that names the package in its arguments.
HELPER_AWK='
  # The process that adopts what a gone client leaves: the init of the system or of the user.
  function is_init(pid, c) {
    return (pid == 1 && c ~ /^([^ ]*\/)?(launchd|init|systemd)( |$)/) || c ~ /^([^ ]*\/)?systemd --user( |$)/
  }
  function is_helper(c,    pkg) {
    sub(/^([^ ]*\/)?(sh|bash|dash|zsh) -c +(exec +)?/, "", c)
    pkg = "(-[^ ]+ +)*chrome-devtools-mcp([@ ]|$)"
    return c ~ /^([^ ]*\/)?chrome-devtools-mcp( |$)/ ||
           c ~ ("^([^ ]*/)?(npm exec|npx) +" pkg) ||
           c ~ ("^([^ ]*/)?node +(-[^ ]+ +)*[^ ]*/(npx|npx-cli\\.js|(npm|npm-cli\\.js) exec) +" pkg) ||
           c ~ /^([^ ]*\/)?node +(-[^ ]+ +)*([^ ]*\/)?(chrome-devtools-mcp( |$)|node_modules\/chrome-devtools-mcp\/)/
  }
'

# A service (systemd-run and the like) is a child of systemd from the start: its parent does not
# say that its client is gone, and systemd ends what the service leaves.
in_service() {
  local groups
  # Any line (cgroup v1 has several) and any level: a service may have groups of its own below it.
  groups="$(cat "/proc/$1/cgroup" 2>/dev/null)" || return 1
  printf '%s\n' "$groups" | sed 's|/user@[^/]*\.service||g' | grep -Eq '\.service(/|$)'
}

# Ends DevTools MCP helpers above the threshold, oldest first, and only those whose client is gone.
# A helper belongs to whoever started its chain (client -> npm exec -> server -> watchdog): when that
# client ends, the system's init adopts the top of the chain. Age and count say nothing about use.
cleanup_excess_browser_mcp_processes() {
  local keep="$MCP_LEAK_THRESHOLD"
  if ! [[ "$keep" =~ ^[0-9]+$ ]]; then
    echo "⚠️  Invalid browser MCP leak threshold=$keep, skipping browser MCP cleanup."
    return 0
  fi

  local table orphans
  if ! table="$(ps -axo pid=,ppid=,etime=,command= 2>/dev/null)"; then
    echo "⚠️  The processes cannot be listed (ps failed), skipping browser MCP cleanup."
    return 0
  fi
  # macOS BSD ps uses etime= (D-HH:MM:SS) instead of etimes= (GNU, integer secs)
  # LC_ALL=C: this reads the arguments of every process, and BSD awk aborts on bytes that are not UTF-8.
  orphans="$(printf '%s\n' "$table" | LC_ALL=C awk -v keep="$keep" "$HELPER_AWK"'
    function etime_to_secs(e,    parts, days, h, m, s, n) {
      days = 0
      if (split(e, parts, "-") == 2) { days = parts[1] + 0; e = parts[2] }
      n = split(e, parts, ":")
      if (n == 3) { h = parts[1]+0; m = parts[2]+0; s = parts[3]+0 }
      else        { h = 0;          m = parts[1]+0; s = parts[2]+0 }
      return days*86400 + h*3600 + m*60 + s
    }
    {
      pid = $1; parent[pid] = $2; secs[pid] = etime_to_secs($3)
      $1 = $2 = $3 = ""; sub(/^ +/, "")
      if (is_init(pid, $0)) init[pid] = 1
      if (is_helper($0)) { helper[pid] = $0; total++ }
    }
    END {
      if (total <= keep) exit
      for (pid in helper) {
        top = pid
        for (hops = 0; (parent[top] in helper) && hops < 20; hops++) top = parent[top]
        if (parent[top] in init) print secs[pid], pid, total - keep, helper[pid]
      }
    }
  ' | LC_ALL=C sort -k1,1nr -k2,2n)" || orphans=""      # cleaning up never stops the browser from starting
  [[ -n "$orphans" ]] || return 0

  local _secs pid excess command now ended=0
  while read -r _secs pid excess command; do
    [[ "$ended" -lt "$excess" ]] || break
    in_service "$pid" && continue
    now="$(ps -o command= -p "$pid" 2>/dev/null | LC_ALL=C awk '{ $1 = $1; print }')" || now=""
    [[ "$now" == "$command" ]] || continue        # it ended, and its pid may be someone else's now
    if kill "$pid" 2>/dev/null; then
      ended=$((ended + 1))
    fi
  done <<<"$orphans"
  if [[ "$ended" -gt 0 ]]; then
    echo "🧹 Ended $ended browser DevTools MCP process(es) whose client is gone."
  fi
}

# Sessions, not processes: npm exec, the server and its watchdog are one. Anything else that names
# the package counts too, so an unknown way to start it is never taken for nobody. The caller's own
# session, the one whose client is also an ancestor of this script, is not counted, but only one can
# be: a client may hold several. Neither is a helper whose client is gone. Fails without ps.
count_other_browser_mcp_sessions() {
  local table sessions pid others=0
  table="$(ps -axo pid=,ppid=,command= 2>/dev/null)" || return 1
  sessions="$(printf '%s\n' "$table" | LC_ALL=C awk -v self="$$" "$HELPER_AWK"'
    {
      pid = $1; up[pid] = $2; $1 = $2 = ""; sub(/^ +/, "")
      if (is_init(pid, $0)) init[pid] = 1
      if (index($0, "chrome-devtools-mcp")) parent[pid] = up[pid]
      if (is_helper($0)) helper[pid] = 1
    }
    END {
      for (hops = 0; self > 1 && hops < 100; hops++) { mine[self] = 1; self = up[self] + 0 }
      for (pid in parent) {
        if (parent[pid] in helper) continue
        if ((pid in helper) && (parent[pid] in init)) print "orphan", pid
        else if (parent[pid] in mine && !own++) continue
        else print "other", pid
      }
    }
  ')"
  local kind
  while read -r kind pid; do
    [[ -n "$kind" ]] || continue
    [[ "$kind" == "other" ]] || in_service "$pid" || continue
    others=$((others + 1))
  done <<<"$sessions"
  echo "$others"
}

list_daemon_pids() {
  ps -axo pid=,command= | awk -v profile="$BROWSER_PROFILE_DIR" -v port="$BROWSER_PORT" '
    index($0, "--remote-debugging-port=" port) && index($0, "--user-data-dir=" profile) {
      pid = $1
      if (pid ~ /^[0-9]+$/) print pid
    }
  '
}

# A person runs this in a terminal; an agent runs it with its input and output captured.
run_by_person() {
  [[ -t 0 && -t 1 ]]
}

# Enough to call the browser the user's: a person may redirect the output.
maybe_person() {
  [[ -t 0 || -t 1 ]]
}

# Holds the pid of the Chrome an agent opened. Without it, or with another pid, a person did.
AGENT_BROWSER_FILE="$BROWSER_PROFILE_DIR/.solar-opened-by-agent"

agent_browser_pid() {
  local pid
  pid="$(cat "$AGENT_BROWSER_FILE" 2>/dev/null)" || return 0
  if [[ "$pid" =~ ^[0-9]+$ ]]; then echo "$pid"; fi
}

opened_by_person() {
  local pids mark
  pids="$(list_daemon_pids 2>/dev/null)" || return 1
  [[ -n "$pids" ]] || return 1
  mark="$(agent_browser_pid)"
  [[ -z "$mark" ]] || ! grep -qxF -- "$mark" <<<"$pids"
}

# Args: agent (only the Chrome an agent opened: the user may open another meanwhile) | any
kill_stale_daemons() {
  local pid only=""
  [[ "$1" != "agent" ]] || only="$(agent_browser_pid)"
  local found=0
  while IFS= read -r pid; do
    [[ -n "$pid" ]] || continue
    [[ "$1" != "agent" || "$pid" == "$only" ]] || continue
    found=1
    kill "$pid" 2>/dev/null || true
  done < <(list_daemon_pids)

  if [[ "$found" -eq 1 ]]; then
    sleep 1
  fi
}

if [[ "$WANT_STOP" == "true" ]]; then
  if [[ "$WANT_FORCE" != "true" ]] && ! run_by_person && opened_by_person; then
    cleanup_excess_browser_mcp_processes
    echo "✅ Nothing to stop: the user opened this browser, so it stays open."
    exit 0
  fi
  if ! other_count="$(count_other_browser_mcp_sessions)" && [[ "$WANT_FORCE" != "true" ]]; then
    echo "❌ Refusing to stop shared browser: the processes cannot be listed (ps failed), so other sessions cannot be ruled out." >&2
    exit 1
  fi
  if [[ "$WANT_FORCE" != "true" && "${other_count:-0}" -gt 0 ]]; then
    echo "❌ Refusing to stop shared browser: detected ${other_count} other active chrome-devtools-mcp session(s)." >&2
    echo "   Safe stop allows only your current MCP session. Use --force only when you are sure no other workflow needs this runtime." >&2
    exit 1
  fi
  if ! ps -axo pid= >/dev/null 2>&1; then
    echo "❌ Could not stop the browser: the processes cannot be listed (ps failed)." >&2
    exit 1
  fi
  cleanup_excess_browser_mcp_processes
  if [[ "$WANT_FORCE" == "true" ]] || run_by_person; then
    kill_stale_daemons any
  else
    kill_stale_daemons agent
  fi
  if [[ "$WANT_FORCE" == "true" ]]; then
    echo "✅ Solar browser force-stopped (port ${BROWSER_PORT}, profile ${BROWSER_PROFILE_DIR})."
  else
    echo "✅ Solar browser stopped (port ${BROWSER_PORT}, profile ${BROWSER_PROFILE_DIR})."
  fi
  exit 0
fi

cleanup_excess_browser_mcp_processes

if browser_ready; then
  if [[ "$WANT_START" == "true" ]] && maybe_person; then
    rm -f "$AGENT_BROWSER_FILE"            # from now on it is the user's
  fi
  echo "✅ Solar browser already healthy at $(browser_debug_url)"
  exit 0
fi

if [[ "$WANT_START" != "true" ]]; then
  echo "ℹ️  Chrome is not listening at $(browser_debug_url) (nothing was started)." >&2
  echo "   Run: bash $SCRIPT_DIR/ensure_browser.sh --start" >&2
  echo "   …when you are about to use browser MCP (right before that work)." >&2
  exit 1
fi

if ! run_by_person && opened_by_person; then
  echo "❌ The browser the user opened does not answer at $(browser_debug_url); it was left as it is." >&2
  echo "   Try again in a moment, or ask the user to close it." >&2
  exit 1
fi

mkdir -p "$BROWSER_PROFILE_DIR"
mkdir -p "$(dirname "$BROWSER_LOG_PATH")"

if run_by_person; then kill_stale_daemons any; else kill_stale_daemons agent; fi

BROWSER_BINARY="$(find_browser_binary || true)"
if [[ -z "$BROWSER_BINARY" ]]; then
  echo "❌ Could not find a browser binary. Set SOLAR_BROWSER_BINARY to continue." >&2
  exit 1
fi

nohup "$BROWSER_BINARY" \
  --remote-debugging-address="$BROWSER_HOST" \
  --remote-debugging-port="$BROWSER_PORT" \
  --user-data-dir="$BROWSER_PROFILE_DIR" \
  --no-first-run \
  --no-default-browser-check \
  --disable-background-networking \
  --disable-default-apps \
  --disable-sync \
  --new-window \
  about:blank >>"$BROWSER_LOG_PATH" 2>&1 &
if maybe_person; then
  rm -f "$AGENT_BROWSER_FILE"
else
  echo "$!" >"$AGENT_BROWSER_FILE" || true
fi

for _ in $(seq 1 "$START_TIMEOUT"); do
  if browser_ready; then
    echo "✅ Solar browser ready at $(browser_debug_url)"
    exit 0
  fi
  sleep 1
done

echo "❌ Solar browser did not become ready at $(browser_debug_url)" >&2
echo "   Log: $BROWSER_LOG_PATH" >&2
exit 1
