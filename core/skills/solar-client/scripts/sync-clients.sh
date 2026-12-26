#!/usr/bin/env bash
# sync-clients.sh
# Sync Solar resources to local AI clients.
# Sources (if present):
# - core/skills/, core/agents/, core/commands/
# - planets/* → any */skills/*/SKILL.md under planets/*; planets/*/agents/, planets/*/commands/
# Targets:
# - .claude/{skills,agents,commands}
# - .cursor/{skills,agents,commands}
# - .agents/skills  (Antigravity and Codex: copies, skills only)
# - .codex/agents   (Codex only, opt-in: derived roles from planet agent contracts,
#                    published by codex_agents.py; off unless `codex-agents enable`)
# Codex does not get a second copy under .codex/skills.
#
# Naming:
# - core/ resources: unprefixed (e.g. solar-router, solar-telegram)
# - planets/* resources: always prefixed <planet-name>:<resource-name> (e.g. uhorizon:lead-scoring)
#
# Usage:
#   bash core/scripts/sync-clients.sh [--codex-only|--claude-only|--cursor-only|--gemini-only|--vscode-only|--antigravity-only]

set -euo pipefail

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
RED='\033[0;31m'
NC='\033[0m'

RESOLVE_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../../solar-paths/scripts/resolve_solar_paths.sh"
# shellcheck source=/dev/null
source "$RESOLVE_SCRIPT"
# shellcheck source=/dev/null
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/client_lib.sh"
solar_resolve_paths --quiet

ROOT_DIR="$SOLAR_WORKSPACE"
SRC_SKILLS="$(solar_core_dir)/skills"
SRC_AGENTS="$(solar_core_dir)/agents"
SRC_COMMANDS="$(solar_core_dir)/commands"
PLANETS_DIR="$ROOT_DIR/planets"

CLAUDE_DIR="$ROOT_DIR/.claude"
CLAUDE_SKILLS="$CLAUDE_DIR/skills"
CLAUDE_AGENTS="$CLAUDE_DIR/agents"
CLAUDE_COMMANDS="$CLAUDE_DIR/commands"

CURSOR_DIR="$ROOT_DIR/.cursor"
CURSOR_SKILLS="$CURSOR_DIR/skills"
CURSOR_AGENTS="$CURSOR_DIR/agents"
CURSOR_COMMANDS="$CURSOR_DIR/commands"

# Antigravity sandbox refuses to execute a file whose real path is outside the
# workspace, so skills are copies under .agents/skills, not symlinks.
# That directory is shared with Codex: Codex reads it from the workspace.
# The v0.29.0 note was wrong. With CODEX_HOME unset, Codex open on this
# workspace also reads .codex/skills, so a symlink there is a second copy.
# Sync does not write .codex/skills. It removes only symlinks that point at
# Solar index sources (core/skills of SOLAR_ROOT, the portable bundle's
# core/skills, or planets/*/skills in this workspace). Other files and links
# stay. If CODEX_HOME points at another directory, that directory is not
# written and not deleted.
AGY_DIR="$ROOT_DIR/.agents"
AGY_SKILLS="$AGY_DIR/skills"

GEMINI_DIR="$ROOT_DIR/.gemini"
GEMINI_SETTINGS="$GEMINI_DIR/settings.json"
GEMINI_SKILLS="$GEMINI_DIR/skills"
GEMINI_COMMANDS="$GEMINI_DIR/commands"

SYNC_CODEX=false
CODEX_AGENTS_FAILED=false
SYNC_CLAUDE=false
SYNC_CURSOR=false
SYNC_GEMINI=false
SYNC_VSCODE=false
SYNC_ANTIGRAVITY=false

# Temp directory for tracking
TEMP_DIR="$(mktemp -d)"
trap "rm -rf '$TEMP_DIR'" EXIT

SKILLS_INDEX="$TEMP_DIR/skills.txt"
AGENTS_INDEX="$TEMP_DIR/agents.txt"
COMMANDS_INDEX="$TEMP_DIR/commands.txt"
PUBLISH_INDEX="$TEMP_DIR/publish.txt"

for arg in "$@"; do
  case "$arg" in
    --codex-only) SYNC_CODEX=true ;;
    --claude-only) SYNC_CLAUDE=true ;;
    --cursor-only) SYNC_CURSOR=true ;;
    --gemini-only) SYNC_GEMINI=true ;;
    --vscode-only) SYNC_VSCODE=true ;;
    --antigravity-only) SYNC_ANTIGRAVITY=true ;;
    -h|--help)
      echo "Usage: $0 [--codex-only|--claude-only|--cursor-only|--gemini-only|--vscode-only|--antigravity-only]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

if ! $SYNC_CODEX && ! $SYNC_CLAUDE && ! $SYNC_CURSOR && ! $SYNC_GEMINI && ! $SYNC_VSCODE && ! $SYNC_ANTIGRAVITY; then
  SYNC_CODEX=true
  SYNC_CLAUDE=true
  SYNC_CURSOR=true
  SYNC_GEMINI=true
  SYNC_VSCODE=true
  SYNC_ANTIGRAVITY=true
fi

log_section() {
  echo -e "${BLUE}$1${NC}"
}

log_ok() {
  echo -e "${GREEN}✓${NC} $1"
}

log_warn() {
  echo -e "${YELLOW}⚠${NC} $1"
}

# Something of the user's was left alone. The short view of `solar client update`
# hides log_warn lines and shows this prefix as a warning.
log_kept() {
  echo "  ! $1"
}

log_conflict() {
  echo -e "${RED}⚠ CONFLICT:${NC} $1"
}

log_tree_mid() {
  local label="$1"
  local message="$2"
  echo -e " ├─ ${BLUE}${label}${NC}: ${message}"
}

log_tree_end() {
  local label="$1"
  local message="$2"
  echo -e " └─ ${BLUE}${label}${NC}: ${message}"
}

ensure_dir() {
  mkdir -p "$1"
}

index_has_name() {
  local index_file="$1"
  local wanted="$2"
  [ -f "$index_file" ] || return 1
  while IFS='|' read -r indexed_name _; do
    [ "$indexed_name" = "$wanted" ] && return 0
  done < "$index_file"
  return 1
}

# A destination that is a symlink, or whose client folder is one, may be the
# user's own folder somewhere else: nothing is written or removed there.
target_is_symlinked() {
  local path
  for path in "$(dirname "$1")" "$1"; do
    if [ -L "$path" ]; then
      log_kept "$path is a symlink; leaving it untouched"
      return 0
    fi
  done
  return 1
}

# True when Solar published this entry. The record is `.solar-managed`, one name
# per line. Versions before the record existed leave none: then a link into a
# Solar source, a command with our generated header, or a catalog name (those
# versions rewrote every catalog name on each sync) is Solar's; the rest is not.
# Args: target_dir name index_name index_file kind(link|copy|toml)
is_solar_entry() {
  local target_dir="$1" name="$2" index_name="$3" index_file="$4" kind="$5"
  local path="$target_dir/$name" link
  # Solar only publishes links here, so a real file or folder is the user's.
  if [ "$kind" = "link" ] && [ ! -L "$path" ]; then
    return 1
  fi
  if [ -f "$target_dir/.solar-managed" ]; then
    grep -Fxq -- "$name" "$target_dir/.solar-managed"
    return
  fi
  # A broken link into a core or planet that moved, left by a version without the record.
  if [ "$kind" = "link" ] && [ ! -e "$path" ]; then
    link="$(readlink "$path")"
    local folder
    folder="$(basename "$target_dir")"
    case "$link" in */core/"$folder/$name") return 0 ;; esac
    if [[ "$name" == *:* ]]; then
      case "$link" in
        */planets/"${name%%:*}"/"$folder/${name#*:}"|*/planets/"${name%%:*}"/*/"$folder/${name#*:}") return 0 ;;
      esac
    fi
  fi
  if [ "$kind" = "toml" ]; then
    [ -f "$path" ] && head -n 1 "$path" | grep -q '^# Auto-generated from .* by sync-clients\.sh$'
    return
  fi
  index_has_name "$index_file" "$index_name" && return 0
  [ "$kind" = "link" ] || return 1
  link="$(readlink "$path")"
  [[ "$link" == /* ]] || link="$target_dir/$link"
  link_is_solar_source "$link" "$(basename "$target_dir")"
}

# Remove what Solar published and is no longer in the index, then record what this
# sync will publish. Writes that list (same format as the index) to $PUBLISH_INDEX.
# Args: index_file target_dir kind(link|copy|toml)
prepare_target() {
  local index_file="$1" target_dir="$2" kind="$3"
  local managed="$target_dir/.solar-managed"
  local item name index_name source record removed=0 kept=0 saved=0
  local saved_dir=""

  ensure_dir "$target_dir"
  : > "$PUBLISH_INDEX"

  shopt -s nullglob dotglob
  local items=("$target_dir"/*)
  shopt -u dotglob nullglob
  # Dangling symlinks (a deleted planet) are in the glob too.
  for item in ${items[@]+"${items[@]}"}; do
    name="$(basename "$item")"
    [ "$name" = ".solar-managed" ] && continue
    index_name="$name"
    [ "$kind" = "toml" ] && index_name="${name%.toml}.md"
    index_has_name "$index_file" "$index_name" && continue
    if is_solar_entry "$target_dir" "$name" "$index_name" "$index_file" "$kind"; then
      if [ ! -f "$managed" ] && [ -L "$item" ] && [ ! -e "$item" ]; then
        log_kept "removed the broken link $item -> $(readlink "$item")"
      fi
      rm -rf "$item"
      removed=$((removed + 1))
    else
      kept=$((kept + 1))
    fi
  done
  if [ "$removed" -gt 0 ]; then
    log_ok "Pruned $removed stale entries from $target_dir"
  fi
  # Once, when the record is created: an older version may have left some of them.
  if [ "$kept" -gt 0 ] && [ ! -f "$managed" ]; then
    log_kept "$target_dir: $kept entries not published by Solar; left unchanged."
  fi

  record="$(mktemp "$target_dir/.solar-managed.XXXXXX")"
  if [ -f "$index_file" ]; then
    while IFS='|' read -r index_name source; do
      name="$index_name"
      [ "$kind" = "toml" ] && name="${index_name%.md}.toml"
      if [ -e "$target_dir/$name" ] || [ -L "$target_dir/$name" ]; then
        if ! is_solar_entry "$target_dir" "$name" "$index_name" "$index_file" "$kind"; then
          log_kept "$target_dir already has '$name', not published by Solar; left unchanged."
          continue
        fi
        # Without a record, a copy that differs may be an older one of ours or the user's own.
        if [ "$kind" = "copy" ] && [ ! -f "$managed" ] && [ ! -L "$target_dir/$name" ] \
          && ! diff -rq "$source" "$target_dir/$name" >/dev/null 2>&1; then
          if [ -z "$saved_dir" ]; then
            # A folder of its own: two syncs at once never write over what the other kept.
            ensure_dir "$(dirname "$target_dir")/.replaced-by-solar"
            saved_dir="$(mktemp -d "$(dirname "$target_dir")/.replaced-by-solar/$(date +%Y%m%d%H%M%S).XXXXXX")/$(basename "$target_dir")"
            mkdir "$saved_dir"
          fi
          mv "$target_dir/$name" "$saved_dir/$name"
          saved=$((saved + 1))
        fi
      fi
      printf '%s|%s\n' "$index_name" "$source" >> "$PUBLISH_INDEX"
      printf '%s\n' "$name" >> "$record"
    done < "$index_file"
  fi
  if [ "$saved" -gt 0 ]; then
    log_kept "$target_dir: $saved entries differed from Solar's and were replaced; the previous ones are in $saved_dir"
  fi
  # Recorded before publishing: an interrupted sync can then repair its own entries.
  mv "$record" "$managed"
}

clean_symlinks_from_prefix() {
  local target_dir="$1"
  local prefix="$2"
  [ -d "$target_dir" ] || return 0
  for item in "$target_dir"/*; do
    [ -L "$item" ] || continue
    local link_target
    link_target="$(readlink "$item")"
    if [[ "$link_target" == "$prefix"* ]]; then
      rm -f "$item"
    fi
  done
}

# Check if a resource name is already indexed
# Args: index_file resource_name
is_duplicate() {
  local index_file="$1"
  local name="$2"
  [ -f "$index_file" ] || return 1
  while IFS='|' read -r indexed_name _; do
    [ "$indexed_name" = "$name" ] && return 0
  done < "$index_file"
  return 1
}

# Add resource to index
# Args: index_file resource_name source_path
add_to_index() {
  local index_file="$1"
  local name="$2"
  local source="$3"
  echo "$name|$source" >> "$index_file"
}

# Get source path for a resource name
# Args: index_file resource_name
get_source() {
  local index_file="$1"
  local name="$2"
  [ -f "$index_file" ] || return 0
  while IFS='|' read -r indexed_name source_path; do
    [ "$indexed_name" = "$name" ] && { echo "$source_path"; return 0; }
  done < "$index_file"
  return 0
}

# A skill can be kept out of every client, core included. Two ways, both checked
# on the *index*, so one decision reaches Codex, Claude, Cursor, Gemini and Antigravity alike:
#
#   1. the skill itself declares `sync: false` in its SKILL.md frontmatter — the
#      property travels with the skill and survives a settings edit. This is how
#      a skill whose verb became a gated MCP tool stops being shipped to IDEs;
#   2. `sync_exclude_skills` in .solar/settings.json — the operator's list, the
#      per-skill counterpart of `sync_exclude_planets`.
#
# `sync_exclude_planets` cannot express either: core is not a planet.
# Discover all resources from core/ and planets/*/
discover_resources() {
  log_section "🔍 Discovering resources..."

  # One scanner supplies native publication and MCP discovery. A failed scan
  # aborts before any managed client resource is removed.
  python3 "$(dirname "${BASH_SOURCE[0]}")/skill_inventory.py" \
    --workspace "$ROOT_DIR" --core "$(solar_core_dir)" > "$SKILLS_INDEX"

  # Discover core agents
  if [ -d "$SRC_AGENTS" ]; then
    shopt -s nullglob
    for file in "$SRC_AGENTS"/*.md; do
      [ -f "$file" ] || continue
      local name
      name="$(basename "$file")"
      add_to_index "$AGENTS_INDEX" "$name" "$file"
    done
    shopt -u nullglob
  fi

  # Discover core commands
  if [ -d "$SRC_COMMANDS" ]; then
    shopt -s nullglob
    for file in "$SRC_COMMANDS"/*.md; do
      [ -f "$file" ] || continue
      local name
      name="$(basename "$file")"
      add_to_index "$COMMANDS_INDEX" "$name" "$file"
    done
    shopt -u nullglob
  fi

  # Discover planet resources
  if [ -d "$PLANETS_DIR" ]; then
    local _sync_exclude_raw
    if ! _sync_exclude_raw="$(solar_client_read_sync_exclude_planets "$ROOT_DIR")"; then
      echo "ERROR: cannot read sync exclusions; run solar client update --repair" >&2
      return 1
    fi
    _SYNC_EXCLUDE=""
    while IFS= read -r _ex; do
      [[ -n "$_ex" ]] || continue
      _SYNC_EXCLUDE="${_SYNC_EXCLUDE}"$'\n'"${_ex}"
    done <<<"$_sync_exclude_raw"
    for planet_dir in "$PLANETS_DIR"/*; do
      [ -d "$planet_dir" ] || continue
      local planet_name
      planet_name="$(basename "$planet_dir")"

      if printf '%s\n' "$_SYNC_EXCLUDE" | grep -Fxq -- "$planet_name"; then
        log_ok "Skipping excluded planet: $planet_name"
        continue
      fi

      # Skill entries already come from the shared inventory above.

      # Planet agents (always prefixed)
      if [ -d "$planet_dir/agents" ]; then
        shopt -s nullglob
        for file in "$planet_dir/agents"/*.md; do
          [ -f "$file" ] || continue
          local name
          name="$(basename "$file")"
          local prefixed_name="$planet_name:$name"
          add_to_index "$AGENTS_INDEX" "$prefixed_name" "$file"
        done
        shopt -u nullglob
      fi

      # Planet commands (always prefixed)
      if [ -d "$planet_dir/commands" ]; then
        shopt -s nullglob
        for file in "$planet_dir/commands"/*.md; do
          [ -f "$file" ] || continue
          local name
          name="$(basename "$file")"
          local prefixed_name="$planet_name:$name"
          add_to_index "$COMMANDS_INDEX" "$prefixed_name" "$file"
        done
        shopt -u nullglob
      fi
    done
  fi

  local sc=0
  local ac=0
  local cc=0
  [ -f "$SKILLS_INDEX" ] && sc=$(wc -l < "$SKILLS_INDEX" | tr -d ' ')
  [ -f "$AGENTS_INDEX" ] && ac=$(wc -l < "$AGENTS_INDEX" | tr -d ' ')
  [ -f "$COMMANDS_INDEX" ] && cc=$(wc -l < "$COMMANDS_INDEX" | tr -d ' ')
  log_ok "Found $sc skills, $ac agents, $cc commands"
  echo
}

sync_resources_as_symlink() {
  local index_file="$1"
  local target_dir="$2"
  local label="$3"
  local branch="${4:-mid}"

  target_is_symlinked "$target_dir" && return 0
  prepare_target "$index_file" "$target_dir" link

  local count=0
  while IFS='|' read -r name source; do
    rm -rf "$target_dir/$name"
    ln -s "$source" "$target_dir/$name"
    count=$((count + 1))
  done < "$PUBLISH_INDEX"
  if [ "$branch" = "end" ]; then
    log_tree_end "$label" "${GREEN}✓${NC} $count (link)"
  else
    log_tree_mid "$label" "${GREEN}✓${NC} $count (link)"
  fi
}

sync_resources_as_copy() {
  local index_file="$1"
  local target_dir="$2"
  local is_dir="${3:-false}"
  local label="$4"
  local branch="${5:-mid}"

  target_is_symlinked "$target_dir" && return 0
  prepare_target "$index_file" "$target_dir" copy

  local count=0
  while IFS='|' read -r name source; do
    # Removed first: a plain `cp` would write through a symlink.
    rm -rf "$target_dir/$name"
    if [ "$is_dir" = "true" ]; then
      cp -R "$source" "$target_dir/$name"
    else
      cp "$source" "$target_dir/$name"
    fi
    count=$((count + 1))
  done < "$PUBLISH_INDEX"
  if [ "$branch" = "end" ]; then
    log_tree_end "$label" "${GREEN}✓${NC} $count (copy)"
  else
    log_tree_mid "$label" "${GREEN}✓${NC} $count (copy)"
  fi
}

# 0 when the symlink target is a Solar source of this kind (skills, agents or
# commands) that this sync may remove.
# Dangling links are matched on the path text; live links also on realpath.
link_is_solar_source() {
  local target="$1" kind="$2"
  python3 - "$target" "$(solar_core_dir)/$kind" "$ROOT_DIR" "$kind" <<'PY'
import os, sys

target, core_source, root, kind = sys.argv[1:]

def forms(path):
    path = os.path.normpath(path)
    found = {path}
    if os.path.exists(path):
        found.add(os.path.realpath(path))
        return found
    head = path
    tail = []
    while head and head != os.sep and not os.path.exists(head):
        head, name = os.path.split(head)
        tail.append(name)
    if head and os.path.exists(head):
        rebuilt = os.path.realpath(head)
        for name in reversed(tail):
            rebuilt = os.path.join(rebuilt, name)
        found.add(os.path.normpath(rebuilt))
    return found

def within(path, parent):
    return path == parent or path.startswith(parent + os.sep)

target_forms = forms(target)
roots = []
roots.extend(forms(core_source))
roots.extend(forms(os.path.join(root, ".solar", "bundle", "core", kind)))
for form in target_forms:
    for parent in roots:
        if within(form, parent):
            sys.exit(0)
planets_forms = forms(os.path.join(root, "planets"))
for form in target_forms:
    for planets in planets_forms:
        if not within(form, planets):
            continue
        rel = form[len(planets) + 1:]
        parts = rel.split(os.sep)
        if kind in parts and parts.index(kind) >= 1:
            sys.exit(0)
sys.exit(1)
PY
}

# Workspace .codex/skills only. A CODEX_HOME that is some other directory is
# left alone, including when the workspace skills dir would overlap it.
prune_workspace_codex_solar_links() {
  local skills_dir="$ROOT_DIR/.codex/skills"
  # -d and the glob follow a symlink. A .codex or .codex/skills that points
  # outside the workspace would be edited, and rmdir would hit the target.
  if [[ -L "$ROOT_DIR/.codex" ]]; then
    log_warn "$ROOT_DIR/.codex is a symlink; leaving it untouched"
    return 0
  fi
  if [[ -L "$skills_dir" ]]; then
    log_warn "$skills_dir is a symlink; leaving it untouched"
    return 0
  fi
  if [[ -n "${CODEX_HOME:-}" ]]; then
    local home_real ws_real skills_real
    home_real="$(python3 -c 'import os,sys; p=sys.argv[1]; print(os.path.realpath(p) if os.path.exists(p) else os.path.normpath(p))' "$CODEX_HOME")"
    if [[ -e "$ROOT_DIR/.codex" ]]; then
      ws_real="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$ROOT_DIR/.codex")"
    else
      ws_real="$(python3 -c 'import os,sys; print(os.path.normpath(sys.argv[1]))' "$ROOT_DIR/.codex")"
    fi
    if [[ "$home_real" != "$ws_real" ]]; then
      if [[ -e "$skills_dir" ]]; then
        skills_real="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$skills_dir")"
      else
        skills_real="$(python3 -c 'import os,sys; print(os.path.normpath(sys.argv[1]))' "$skills_dir")"
      fi
      if python3 -c 'import os,sys; a,b=sys.argv[1:]; a,b=os.path.normpath(a),os.path.normpath(b); sys.exit(0 if a==b or a.startswith(b+os.sep) or b.startswith(a+os.sep) else 1)' "$skills_real" "$home_real"; then
        log_ok "CODEX_HOME points elsewhere; leaving $CODEX_HOME untouched"
        return 0
      fi
    fi
  fi

  [[ -d "$skills_dir" ]] || return 0

  local item raw target removed
  removed=0
  shopt -s nullglob dotglob
  for item in "$skills_dir"/*; do
    [[ -L "$item" ]] || continue
    raw="$(readlink "$item")"
    if [[ "$raw" != /* ]]; then
      raw="$(dirname "$item")/$raw"
    fi
    target="$(python3 -c 'import os,sys; print(os.path.normpath(sys.argv[1]))' "$raw")"
    if link_is_solar_source "$target" skills; then
      rm "$item"
      removed=$((removed + 1))
    fi
  done
  local leftover=("$skills_dir"/*)
  shopt -u dotglob nullglob
  if [[ ${#leftover[@]} -eq 0 ]]; then
    rmdir "$skills_dir"
    log_ok "Removed empty $skills_dir"
  elif [[ "$removed" -gt 0 ]]; then
    log_ok "Removed $removed Solar symlinks from $skills_dir"
  fi
}

sync_codex() {
  log_section "🔄 Codex (.agents)"
  prune_workspace_codex_solar_links
  # Same copies Antigravity publishes. Skip when that pass will run too.
  if $SYNC_ANTIGRAVITY; then
    log_tree_end "📦 Skills" "${GREEN}✓${NC} shared with Antigravity (.agents/skills)"
  else
    warn_antigravity_shared_names
    sync_antigravity_skills "$AGENTS_PROFILE_INDEX" "$AGY_SKILLS"
  fi
  sync_codex_agents
  echo
}

# Native Codex agents (.codex/agents). Opt-in; the publisher itself returns 0
# without reading any planet while disabled. Exit 3 means conflicts were left
# untouched (warn and continue); any other failure is reported, the remaining
# clients still sync, and the script exits non-zero at the end.
sync_codex_agents() {
  # Off by default: when disabled, invoke nothing and print nothing, so a sync
  # with no changes writes nothing and stays silent.
  if [[ "$(solar_client_codex_agents_enabled "$ROOT_DIR")" != "true" ]]; then
    return 0
  fi
  local rc=0
  # Shared resolver: honours SOLAR_CODEX_AGENTS_PY and reports a clear error if
  # the publisher is missing (instead of a raw python traceback).
  local helper
  if ! helper="$(solar_client_codex_agents_py)"; then
    echo -e "${RED}ERROR:${NC} Codex agent publisher is missing; other clients were still synced" >&2
    CODEX_AGENTS_FAILED=true
    return 0
  fi
  python3 "$helper" --workspace "$ROOT_DIR" publish || rc=$?
  case "$rc" in
    0) ;;
    3) log_warn "Codex agents: some agents were left untouched because of conflicts (see above)" ;;
    *)
      echo -e "${RED}ERROR:${NC} Codex agent publication failed (exit $rc); other clients were still synced" >&2
      CODEX_AGENTS_FAILED=true
      ;;
  esac
}

sync_claude() {
  log_section "🔄 Claude (.claude)"
  sync_resources_as_symlink "$SKILLS_INDEX" "$CLAUDE_SKILLS" "📦 Skills" "mid"
  sync_resources_as_symlink "$AGENTS_INDEX" "$CLAUDE_AGENTS" "🤖 Agents" "mid"
  sync_resources_as_symlink "$COMMANDS_INDEX" "$CLAUDE_COMMANDS" "🧩 Commands" "end"
  echo
}

sync_cursor() {
  log_section "🔄 Cursor (.cursor)"
  sync_resources_as_copy "$SKILLS_INDEX" "$CURSOR_SKILLS" true "📦 Skills" "mid"
  sync_resources_as_copy "$AGENTS_INDEX" "$CURSOR_AGENTS" false "🤖 Agents" "mid"
  sync_resources_as_copy "$COMMANDS_INDEX" "$CURSOR_COMMANDS" false "🧩 Commands" "end"
  echo
}

# sync_gemini_commands
# Converts .md command definitions to .toml for Gemini.
# Assumes .md format: First line is description, the rest is the prompt.
sync_gemini_commands() {
  local index_file="$1"
  local target_dir="$2"
  local label="$3"
  local branch="${4:-mid}"

  target_is_symlinked "$target_dir" && return 0
  prepare_target "$index_file" "$target_dir" toml

  local count=0
  while IFS='|' read -r name source; do
    # Convert name like 'cmd.md' to 'cmd.toml' or 'planet:cmd.md' to 'planet:cmd.toml'
    local toml_name=$(echo "$name" | sed 's/\.md$/.toml/')
    # Read first line for description, escape double quotes for TOML
    local description
    description=$(head -n 1 "$source" | sed 's/"/\\"/g')
    # Read the rest of the file for the prompt
    local prompt
    prompt=$(tail -n +2 "$source")

    # Create the .toml file from the .md source (removed first: `>` follows a symlink)
    rm -rf "$target_dir/$toml_name"
    cat > "$target_dir/$toml_name" <<EOF
# Auto-generated from $source by sync-clients.sh
description = "$description"
prompt = """
$prompt
"""
EOF
    count=$((count + 1))
  done < "$PUBLISH_INDEX"
  if [ "$branch" = "end" ]; then
    log_tree_end "$label" "${GREEN}✓${NC} $count (toml)"
  else
    log_tree_mid "$label" "${GREEN}✓${NC} $count (toml)"
  fi
}

sync_gemini() {
  log_section "🔄 Gemini (.gemini)"
  if [ -L "$GEMINI_DIR" ]; then
    log_kept "$GEMINI_DIR is a symlink; leaving it untouched"
    return 0
  fi
  ensure_dir "$GEMINI_DIR"

  if [ ! -f "$GEMINI_SETTINGS" ]; then
    log_tree_mid "⚙️  Settings" "${GREEN}✓${NC} Created settings.json"
    cat > "$GEMINI_SETTINGS" <<EOF
{
  "general": {
    "enablePromptCompletion": true
  },
  "context": {
    "fileFiltering": {
      "respectGitIgnore": true
    }
  }
}
EOF
  else
    log_tree_mid "⚙️  Settings" "${YELLOW}⚠${NC} $GEMINI_SETTINGS already exists."
  fi

  sync_resources_as_symlink "$SKILLS_INDEX" "$GEMINI_SKILLS" "📦 Skills" "mid"
  sync_gemini_commands "$COMMANDS_INDEX" "$GEMINI_COMMANDS" "🧩 Commands" "end"
  echo
}

sync_vscode() {
  log_section "🔄 VS Code / Cursor Workspace Settings (.vscode)"
  local vscode_dir="$ROOT_DIR/.vscode"
  local vscode_settings="$vscode_dir/settings.json"

  local rc=0
  python3 -c "
import json
import os
import glob
import sys

workspace_root = sys.argv[1]
vscode_settings = sys.argv[2]
planets_dir = sys.argv[3]

def repo_has_git(rel_path: str) -> bool:
    return os.path.isdir(os.path.join(workspace_root, rel_path, '.git'))

discovered_repos = []
for name in ('sun', 'solar'):
    if repo_has_git(name):
        discovered_repos.append(name)

if os.path.isdir(planets_dir):
    for planet_path in glob.glob(os.path.join(planets_dir, '*')):
        if not os.path.isdir(planet_path):
            continue
        rel = f'planets/{os.path.basename(planet_path)}'
        if repo_has_git(rel):
            discovered_repos.append(rel)

discovered_repos = sorted(discovered_repos)

if os.path.exists(vscode_settings):
    # VS Code accepts comments and trailing commas; json does not. Rewriting such
    # a file would lose the user's settings, so it is left alone (exit 3).
    try:
        with open(vscode_settings, 'r', encoding='utf-8') as f:
            text = f.read()
        data = json.loads(text) if text.strip() else {}
    except (OSError, ValueError):
        sys.exit(3)
    if not isinstance(data, dict):
        sys.exit(3)
else:
    data = {}

existing_scan_repos = data.get('git.scanRepositories', [])
if not isinstance(existing_scan_repos, list):
    existing_scan_repos = []

merged_scan_repos = []
seen = set()
for repo in discovered_repos + existing_scan_repos:
    if not isinstance(repo, str):
        continue
    repo = repo.strip().strip('/')
    if not repo or repo in seen:
        continue
    if not repo_has_git(repo):
        continue
    merged_scan_repos.append(repo)
    seen.add(repo)

data['explorer.excludeGitIgnore'] = False
data['search.useIgnoreFiles'] = False
data['git.autoRepositoryDetection'] = 'subFolders'
data['git.repositoryScanMaxDepth'] = 2
data['git.scanRepositories'] = merged_scan_repos
data['python.terminal.activateEnvironment'] = False

for exclude_key in ('files.exclude', 'search.exclude'):
    existing = data.get(exclude_key)
    if isinstance(existing, dict):
        existing.pop('.solar', None)
        if existing:
            data[exclude_key] = existing
        else:
            data.pop(exclude_key, None)

ignored_folders = data.get('git.repositoryScanIgnoredFolders')
if isinstance(ignored_folders, list):
    filtered_ignored_folders = [
        item for item in ignored_folders
        if item not in ('planets', 'sun', 'solar')
    ]
    if filtered_ignored_folders:
        data['git.repositoryScanIgnoredFolders'] = filtered_ignored_folders
    else:
        data.pop('git.repositoryScanIgnoredFolders', None)
else:
    data.pop('git.repositoryScanIgnoredFolders', None)

os.makedirs(os.path.dirname(vscode_settings), exist_ok=True)
with open(vscode_settings, 'w', encoding='utf-8') as f:
    json.dump(data, f, indent=2)
    f.write('\n')
" "$ROOT_DIR" "$vscode_settings" "$PLANETS_DIR" || rc=$?
  if [ "$rc" -eq 3 ]; then
    log_kept "$vscode_settings is not plain JSON (comments or trailing commas?); left unchanged, Solar's workspace settings were not added"
    echo
    return 0
  elif [ "$rc" -ne 0 ]; then
    log_tree_mid "⚙️  Settings" "${RED}✗${NC} Failed to update $vscode_settings"
    return 1
  fi

  local git_repo_count=0
  git_repo_count="$(python3 -c "
import json, sys
with open(sys.argv[1], encoding='utf-8') as f:
    data = json.load(f)
repos = data.get('git.scanRepositories', [])
print(len(repos) if isinstance(repos, list) else 0)
" "$vscode_settings" 2>/dev/null || echo 0)"
  log_tree_mid "⚙️  Settings" "${GREEN}✓${NC} Updated $vscode_settings"
  log_tree_end "📁 Git scan" "${GREEN}✓${NC} ${git_repo_count} subfolder repositories (sun, solar, planets/*)"
  echo
}

# Antigravity takes the frontmatter `name`, not the directory name. Two skills
# in different planets can both be `commit`. Report that and leave the names.
warn_antigravity_shared_names() {
  [ -f "$SKILLS_INDEX" ] || return 0
  local report
  report="$(awk -F'|' '
    function fm_name(path,   line, n, val) {
      while ((getline line < path) > 0) {
        n++
        if (n == 1 && line != "---") { close(path); return "" }
        if (n > 1 && line == "---") { close(path); return "" }
        if (n > 1 && line ~ /^name:[[:space:]]*/) {
          val = line
          sub(/^name:[[:space:]]*/, "", val)
          gsub(/^"|"$/, "", val)
          if (substr(val, 1, 1) == sprintf("%c", 39)) val = substr(val, 2)
          if (substr(val, length(val), 1) == sprintf("%c", 39)) val = substr(val, 1, length(val) - 1)
          gsub(/[[:space:]]+$/, "", val)
          close(path)
          return val
        }
      }
      close(path)
      return ""
    }
    {
      indexed = $1
      source = $2
      name = fm_name(source "/SKILL.md")
      if (name == "") next
      if (index(indexed, ":") > 0) {
        planet = substr(indexed, 1, index(indexed, ":") - 1)
      } else {
        planet = "core"
      }
      key = name SUBSEP planet
      if (!(key in seen)) {
        seen[key] = 1
        planet_n[name]++
      }
      listed[name] = listed[name] (listed[name] ? ", " : "") indexed
    }
    END {
      for (name in planet_n)
        if (planet_n[name] > 1)
          print name "\t" listed[name]
    }
  ' "$SKILLS_INDEX")"
  [ -n "$report" ] || return 0
  local fm listed
  while IFS=$'\t' read -r fm listed; do
    [ -n "$fm" ] || continue
    log_warn "Antigravity reads frontmatter name '${fm}' from more than one planet: ${listed}. Names are left unchanged."
  done <<<"$report"
}

# .agents/skills is not a Solar folder. Prune names this script published
# (one per line in .solar-managed) that are no longer in the index.
sync_antigravity_skills() {
  local index_file="$1"
  local target_dir="$2"
  local managed="$target_dir/.solar-managed"
  local name source removed count published

  target_is_symlinked "$target_dir" && return 0
  ensure_dir "$target_dir"
  removed=0
  if [ -f "$managed" ]; then
    while IFS= read -r name || [ -n "$name" ]; do
      name="${name%%$'\r'}"
      [ -n "$name" ] || continue
      [[ "$name" == *"/"* || "$name" == "." || "$name" == ".." || "$name" == ".solar-managed" ]] && continue
      if ! index_has_name "$index_file" "$name"; then
        rm -rf "$target_dir/$name"
        removed=$((removed + 1))
      fi
    done < "$managed"
  fi
  if [ "$removed" -gt 0 ]; then
    log_ok "Pruned $removed stale Solar skills from $target_dir"
  fi

  count=0
  published="$TEMP_DIR/agy-published.txt"
  : > "$published"
  if [ -f "$index_file" ]; then
    while IFS='|' read -r name source; do
      [ -n "$name" ] || continue
      # A folder the user already had is not ours to replace, even when the
      # catalog uses the same name.
      if [[ -e "$target_dir/$name" || -L "$target_dir/$name" ]] \
        && { [ ! -f "$managed" ] || ! grep -Fxq -- "$name" "$managed"; }; then
        log_kept "Antigravity already has '${name}'; left unchanged and not recorded."
        continue
      fi
      rm -rf "$target_dir/$name"
      cp -R "$source" "$target_dir/$name"
      printf '%s\n' "$name" >> "$published"
      count=$((count + 1))
    done < "$index_file"
  fi
  cp "$published" "$managed"
  log_tree_end "📦 Skills" "${GREEN}✓${NC} $count (copy)"
}

sync_antigravity() {
  log_section "🔄 Antigravity (.agents)"
  warn_antigravity_shared_names
  sync_antigravity_skills "$AGENTS_PROFILE_INDEX" "$AGY_SKILLS"
  echo
}

# Main execution
discover_resources

# Validate the profile and registered MCP before pruning any client surface.
# This profile affects only .agents, shared by Codex and Antigravity.
AGENTS_PROFILE_INDEX="$TEMP_DIR/agents-profile-skills.txt"
if $SYNC_CODEX || $SYNC_ANTIGRAVITY; then
  if $SYNC_ANTIGRAVITY; then
    python3 "$(dirname "${BASH_SOURCE[0]}")/client_profile.py" \
      --workspace "$ROOT_DIR" --core "$(solar_core_dir)" index --include-antigravity > "$AGENTS_PROFILE_INDEX"
  else
    python3 "$(dirname "${BASH_SOURCE[0]}")/client_profile.py" \
      --workspace "$ROOT_DIR" --core "$(solar_core_dir)" index > "$AGENTS_PROFILE_INDEX"
  fi
fi

$SYNC_CLAUDE && sync_claude
$SYNC_CODEX && sync_codex
$SYNC_GEMINI && sync_gemini

$SYNC_VSCODE && sync_vscode
$SYNC_CURSOR && sync_cursor
$SYNC_ANTIGRAVITY && sync_antigravity

if $CODEX_AGENTS_FAILED; then
  echo -e "${RED}Sync finished with errors: Codex agents were not published.${NC}" >&2
  exit 1
fi

echo -e "${GREEN}✅ Sync complete.${NC}"
