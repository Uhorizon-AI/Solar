#!/usr/bin/env bash
# status_router.sh — Solar Router live status
# Shows: provider health, in-flight processes, last executions
# Usage: bash core/skills/solar-router/scripts/status_router.sh [--last N]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RESOLVE_SCRIPT="$(cd "$SCRIPT_DIR/../../solar-paths/scripts" && pwd)/resolve_solar_paths.sh"
# shellcheck source=/dev/null
source "$RESOLVE_SCRIPT"
solar_resolve_paths --quiet
SOLAR_WORKSPACE="${SOLAR_WORKSPACE:-$SOLAR_WORKSPACE}"
# shellcheck source=/dev/null
source "$(cd "$SCRIPT_DIR/../../solar-paths/scripts" && pwd)/solar_runtime_paths.sh"
STATE_SCRIPTS="$(cd "$SCRIPT_DIR/../../solar-state/scripts" && pwd)"
export STATE_SCRIPTS
ROUTER_SCRIPTS="$SCRIPT_DIR"
export ROUTER_SCRIPTS
PYTHON="${SOLAR_AI_ROUTER_PYTHON:-python3}"
LAST_N=10

STALE_COUNT_ONLY=false
STALE_ALL=false
STALE_MAX_AGE_HOURS="${SOLAR_ROUTER_STALE_WARN_MAX_AGE_HOURS:-24}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --last) shift; LAST_N="${1:-10}"; shift ;;
    --stale-count) STALE_COUNT_ONLY=true; shift ;;
    --stale-count-all) STALE_COUNT_ONLY=true; STALE_ALL=true; shift ;;
    --max-age-hours)
      shift
      STALE_MAX_AGE_HOURS="${1:-24}"
      shift
      ;;
    *) shift ;;
  esac
done

[[ "$LAST_N" =~ ^[0-9]+$ ]] || { echo "--last needs a non-negative integer" >&2; exit 2; }

if [[ "$STALE_COUNT_ONLY" == true ]]; then
  export STALE_ALL STALE_MAX_AGE_HOURS
  $PYTHON - <<'PYEOF'
import json, os, sys
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, os.environ["STATE_SCRIPTS"])
sys.path.insert(0, os.environ["ROUTER_SCRIPTS"])
import solar_state
from router_open_runs import open_runs, last_claim

count_all = os.environ.get("STALE_ALL", "false").lower() == "true"
max_age_h = float(os.environ.get("STALE_MAX_AGE_HOURS", "24"))

try:
    with solar_state.session() as store:
        starts = open_runs(store.audit_rows(), store.task_status, last_claim(store))
except solar_state.StateError as exc:
    print(exc, file=sys.stderr)
    raise SystemExit(1)

now = datetime.now(timezone.utc)
stale = 0
for rid, row in starts.items():
    if count_all:
        stale += 1
        continue
    ts_raw = row.get("ts", "")
    try:
        ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    except Exception:
        continue
    age_h = (now - ts).total_seconds() / 3600.0
    if age_h <= max_age_h:
        stale += 1
print(stale)
PYEOF
  exit 0
fi

echo ""
echo "══════════════════════════════════════════════"
echo "  Solar Router — Status"
echo "══════════════════════════════════════════════"

# ---------------------------------------------------------------------------
# 1. Provider health (dry-run)
# ---------------------------------------------------------------------------
echo ""
echo "  Providers:"
# Every provider in the configured priority (list_providers.sh), not a fixed list.
providers_out=""
if [[ -f "$SCRIPT_DIR/diagnose_router.sh" ]]; then
  providers_out="$(bash "$SCRIPT_DIR/diagnose_router.sh" --dry-run 2>/dev/null | grep -E "^  - [a-z0-9_-]+: " || true)"
  if [[ -n "$providers_out" ]]; then
    echo "$providers_out" | sed 's/^/  /'
  else
    echo "    (no provider reported: run diagnose_router.sh --dry-run)"
  fi
else
  echo "    (diagnose_router.sh not available)"
fi

# ---------------------------------------------------------------------------
# 2. In-flight processes (start without matching end)
# ---------------------------------------------------------------------------
echo ""
echo "  In-flight:"

$PYTHON - <<'PYEOF'
import os, sys, datetime
sys.path.insert(0, os.environ["STATE_SCRIPTS"])
sys.path.insert(0, os.environ["ROUTER_SCRIPTS"])
import solar_state
from router_open_runs import open_runs, last_claim

try:
    with solar_state.session() as store:
        in_flight = open_runs(store.audit_rows(), store.task_status, last_claim(store))
except solar_state.StateError:
    print("    (no audit yet)")
    raise SystemExit(0)

if not in_flight:
    print("    (none)")
else:
    now = datetime.datetime.now(datetime.timezone.utc)
    for rid, row in in_flight.items():
        ts_str = row.get("ts", "")
        try:
            ts = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=datetime.timezone.utc)
            elapsed = int((now - ts).total_seconds())
            elapsed_str = f"{elapsed}s ago"
        except Exception:
            elapsed_str = "unknown"
        req_id = row.get("request_id", "")
        user = row.get("user_id", "")
        print(f"    - router_id={rid[:8]}...  request_id={req_id}  user={user}  started {elapsed_str}")
PYEOF

# ---------------------------------------------------------------------------
# 3. Last N executions
# ---------------------------------------------------------------------------
echo ""
echo "  Last $LAST_N executions:"

$PYTHON - "$LAST_N" <<'PYEOF'
import datetime, os, sys
sys.path.insert(0, os.environ["STATE_SCRIPTS"])
sys.path.insert(0, os.environ["ROUTER_SCRIPTS"])
import solar_state
from router_open_runs import open_runs, last_claim, parse_ts

last_n = int(sys.argv[1])
starts = {}
ends = {}
try:
    with solar_state.session() as store:
        loaded = store.audit_rows()
        running = open_runs(loaded, store.task_status, last_claim(store))
except solar_state.StateError:
    print("    (no audit yet)")
    raise SystemExit(0)
for row in loaded:
    rid = row.get("router_id", "")
    if row.get("event") == "start":
        starts[rid] = row
    elif row.get("event") == "end":
        ends[rid] = row

# Merge start+end, sorted by start ts descending
merged = []
for rid, start in starts.items():
    end = ends.get(rid)
    merged.append((start.get("ts", ""), rid, start, end))

# By parsed time: ts strings mix "Z", offsets and microsecond precision. Ties keep audit order.
_epoch0 = datetime.datetime.fromtimestamp(0, datetime.timezone.utc)
merged.sort(key=lambda x: parse_ts(x[0]) or _epoch0, reverse=True)

if not merged:
    print("    (no executions yet)")
else:
    for ts, rid, start, end in merged[:last_n]:
        time_str = ts[11:16] if len(ts) >= 16 else ts
        user = start.get("user_id", "-")
        req_id = start.get("request_id", "-")
        meta = start.get("metadata") or {}
        agent = meta.get("agent") or "-"
        planet = meta.get("planet") or "-"

        if end:
            status = end.get("status", "-")
            provider = end.get("provider") or "-"
            duration = end.get("duration_ms")
            jit = end.get("jit_generated", False)
            duration_str = f"{duration}ms" if duration is not None else "-"
            jit_str = "jit=yes" if jit else "jit=no"
            print(f"    - {time_str}  router={rid[:8]}  req={req_id[:12]}  user={user}  {provider}  {status}  {duration_str}  {jit_str}  agent={agent}  planet={planet}")
        else:
            state = "(in-flight)" if rid in running else "(interrupted)"
            print(f"    - {time_str}  router={rid[:8]}  req={req_id[:12]}  user={user}  {state}  agent={agent}  planet={planet}")
PYEOF


# ---------------------------------------------------------------------------
# 1b. GitHub network per client (static: its own settings, no model call)
# ---------------------------------------------------------------------------
echo ""
echo "  GitHub network (shell sandbox of each client):"
# Same environment a task runs with: the workspace .env (e.g. SOLAR_ROUTER_GH_CONFIG_DIR), in a subshell.
NETWORK_OUT="$( set -a; [[ -f "$SOLAR_WORKSPACE/.env" ]] && source "$SOLAR_WORKSPACE/.env"; set +a
  $PYTHON "$SCRIPT_DIR/network_preflight.py" 2>/dev/null )" || true
if [[ -n "$NETWORK_OUT" ]]; then echo "$NETWORK_OUT"; else echo "  (check unavailable: run network_preflight.py to see why)"; fi

echo ""
echo "══════════════════════════════════════════════"
echo ""
