#!/usr/bin/env bash
# client_lib.sh — shared Solar Client workspace helpers (v1.1).
set -euo pipefail

_CLIENT_LIB_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../solar-paths/scripts/resolve_solar_paths.sh
source "$_CLIENT_LIB_SCRIPT_DIR/../../solar-paths/scripts/resolve_solar_paths.sh"
# shellcheck source=../../solar-paths/scripts/solar_runtime_paths.sh
source "$_CLIENT_LIB_SCRIPT_DIR/../../solar-paths/scripts/solar_runtime_paths.sh"

solar_client_install_root() {
  _resolve_global_root
}

# Canonical public framework repo (install / bootstrap / docs).
solar_client_canonical_repo_url() {
  printf '%s\n' "${SOLAR_REPO_URL:-https://github.com/Uhorizon-AI/Solar.git}"
}

# Default global install root (Claude/Codex-style: hidden data dir, not ~/Solar/solar).
# Override with SOLAR_ROOT, SOLAR_INSTALL_DIR, or install --install-dir.
solar_client_default_install_dir() {
  if [[ -n "${SOLAR_ROOT:-}" ]]; then
    printf '%s\n' "$SOLAR_ROOT"
    return 0
  fi
  if [[ -n "${SOLAR_INSTALL_DIR:-}" ]]; then
    printf '%s\n' "$SOLAR_INSTALL_DIR"
    return 0
  fi
  printf '%s\n' "${HOME}/.local/share/solar"
}

solar_client_releases_latest_api() {
  printf '%s\n' "${SOLAR_RELEASES_API_URL:-https://api.github.com/repos/Uhorizon-AI/Solar/releases/latest}"
}

# Resolve latest stable GitHub Release tag_name via curl + JSON parse.
# Override for tests/offline: SOLAR_STABLE_RELEASE_TAG=vX.Y.Z
# Returns tag on stdout; exit 1 on failure (no fallback to main).
solar_client_resolve_stable_release_tag() {
  if [[ -n "${SOLAR_STABLE_RELEASE_TAG:-}" ]]; then
    local forced="${SOLAR_STABLE_RELEASE_TAG}"
    if [[ ! "$forced" =~ ^v[0-9]+\.[0-9]+\.[0-9]+([.-].+)?$ ]]; then
      echo "ERROR: SOLAR_STABLE_RELEASE_TAG invalid: $forced" >&2
      return 1
    fi
    # Reject prerelease-looking overrides unless explicitly allowed
    if [[ "$forced" =~ (beta|rc|alpha|pre) ]] && [[ "${SOLAR_ALLOW_PRERELEASE:-}" != "1" ]]; then
      echo "ERROR: refusing prerelease tag as stable: $forced (set SOLAR_ALLOW_PRERELEASE=1 to override)" >&2
      return 1
    fi
    printf '%s\n' "$forced"
    return 0
  fi

  if ! command -v curl >/dev/null 2>&1; then
    echo "ERROR: curl is required to resolve the stable Solar release" >&2
    return 1
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 is required to resolve the stable Solar release" >&2
    return 1
  fi

  local api_url body tag
  api_url="$(solar_client_releases_latest_api)"
  if ! body="$(curl -fsSL -H 'Accept: application/vnd.github+json' "$api_url" 2>/dev/null)"; then
    echo "ERROR: failed to fetch stable release from $api_url" >&2
    return 1
  fi

  tag="$(printf '%s' "$body" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception as exc:
    sys.stderr.write(f"ERROR: invalid releases API JSON: {exc}\n")
    sys.exit(1)
if data.get("draft"):
    sys.stderr.write("ERROR: latest release is a draft\n")
    sys.exit(1)
if data.get("prerelease"):
    sys.stderr.write("ERROR: latest release is a prerelease; no stable channel available\n")
    sys.exit(1)
tag = (data.get("tag_name") or "").strip()
if not tag:
    sys.stderr.write("ERROR: releases API response missing tag_name\n")
    sys.exit(1)
print(tag)
')" || return 1

  if [[ -z "$tag" ]]; then
    echo "ERROR: empty stable release tag" >&2
    return 1
  fi
  printf '%s\n' "$tag"
}

# Callers capture the complete output synchronously before read/printing. A
# process substitution can leave SIGCHLD pending during a piped echo on Bash 3.2.
solar_client_git_identity() {
  local client_root="$1"
  local git_root version commit
  git_root="$(_resolve_abs "$client_root")"
  if git -C "$git_root" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    version="$(git -C "$git_root" describe --tags --always 2>/dev/null || echo "dev")"
    commit="$(git -C "$git_root" rev-parse HEAD 2>/dev/null || echo "unknown")"
  else
    version="dev"
    commit="unknown"
  fi
  printf '%s %s\n' "$version" "$commit"
}

# Prefer settings.json; fall back to legacy manifest.json for reads.
# If neither exists, returns the canonical write path (.solar/settings.json).
solar_client_settings_path() {
  local workspace="$1"
  if [[ -f "$workspace/.solar/settings.json" ]]; then
    printf '%s\n' "$workspace/.solar/settings.json"
  elif [[ -f "$workspace/.solar/manifest.json" ]]; then
    printf '%s\n' "$workspace/.solar/manifest.json"
  else
    printf '%s\n' "$workspace/.solar/settings.json"
  fi
}

solar_client_settings_exists() {
  local workspace="$1"
  [[ -f "$workspace/.solar/settings.json" || -f "$workspace/.solar/manifest.json" ]]
}

# Canonical write target (always settings.json under layout v1.2).
solar_client_settings_write_path() {
  printf '%s\n' "$1/.solar/settings.json"
}

# Print sync_exclude_planets one per line (empty if absent/[]).
solar_client_read_sync_exclude_planets() {
  local workspace="$1"
  local path
  path="$(solar_client_settings_path "$workspace")"
  [[ -f "$path" ]] || return 0
  python3 - <<'PY' "$path"
import json, sys
path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
except Exception as exc:
    sys.stderr.write(f"ERROR: invalid Solar workspace settings: {path}: {exc}\n")
    sys.exit(1)
if not isinstance(data, dict):
    sys.stderr.write(f"ERROR: Solar workspace settings must be a JSON object: {path}\n")
    sys.exit(1)
planets = data.get("sync_exclude_planets", [])
if not isinstance(planets, list):
    sys.stderr.write(f"ERROR: sync_exclude_planets must be an array of planet names: {path}\n")
    sys.exit(1)
for p in planets:
    if not isinstance(p, str) or not p.strip() or "/" in p or "\\" in p or p in (".", ".."):
        sys.stderr.write(f"ERROR: invalid planet name in sync_exclude_planets: {p!r}\n")
        sys.exit(1)
    print(p.strip())
PY
}

# Print sync_exclude_skills one per line (empty if absent/[]).
# Names are as they appear in the catalog: "solar-telegram" for a core skill,
# "planet:skill" for a planet one.
solar_client_read_sync_exclude_skills() {
  local workspace="$1"
  local path
  path="$(solar_client_settings_path "$workspace")"
  [[ -f "$path" ]] || return 0
  python3 - <<'PY' "$path"
import json, sys
path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
except Exception as exc:
    sys.stderr.write(f"ERROR: invalid Solar workspace settings: {path}: {exc}\n")
    sys.exit(1)
if not isinstance(data, dict):
    sys.stderr.write(f"ERROR: Solar workspace settings must be a JSON object: {path}\n")
    sys.exit(1)
skills = data.get("sync_exclude_skills", [])
if not isinstance(skills, list):
    sys.stderr.write(f"ERROR: sync_exclude_skills must be an array of skill names: {path}\n")
    sys.exit(1)
for s in skills:
    if not isinstance(s, str) or not s.strip() or "/" in s or "\\" in s or s in (".", ".."):
        sys.stderr.write(f"ERROR: invalid skill name in sync_exclude_skills: {s!r}\n")
        sys.exit(1)
    print(s.strip())
PY
}

# Replace sync_exclude_skills with the given list (args after workspace).
solar_client_write_sync_exclude_skills() {
  local workspace="$1"
  shift
  local write_path read_path
  write_path="$(solar_client_settings_write_path "$workspace")"
  read_path="$(solar_client_settings_path "$workspace")"
  mkdir -p "$workspace/.solar"
  python3 - <<'PY' "$write_path" "$read_path" "$@"
import json, os, sys, tempfile

write_path, read_path = sys.argv[1], sys.argv[2]
skills = []
seen = set()
for skill in sys.argv[3:]:
    skill = skill.strip()
    if not skill or "/" in skill or "\\" in skill or skill in (".", ".."):
        sys.stderr.write(f"ERROR: invalid skill name: {skill!r}\n")
        sys.exit(2)
    if skill not in seen:
        seen.add(skill)
        skills.append(skill)

data = {}
if os.path.isfile(read_path):
    try:
        with open(read_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        sys.stderr.write(f"ERROR: invalid Solar workspace settings: {read_path}: {exc}\n")
        sys.exit(1)
    if not isinstance(data, dict):
        sys.stderr.write(f"ERROR: Solar workspace settings must be a JSON object: {read_path}\n")
        sys.exit(1)

data["sync_exclude_skills"] = skills
data["scope"] = "workspace"
data["layout"] = "solar-client-v1.2"

os.makedirs(os.path.dirname(write_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=os.path.dirname(write_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, write_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise

legacy = os.path.join(os.path.dirname(write_path), "manifest.json")
if os.path.isfile(legacy) and os.path.realpath(legacy) != os.path.realpath(write_path):
    os.unlink(legacy)
PY
}

# Replace sync_exclude_planets with the given list (args after workspace).
# Empty list → write "sync_exclude_planets": [] (key kept).
solar_client_write_sync_exclude_planets() {
  local workspace="$1"
  shift
  local write_path read_path
  write_path="$(solar_client_settings_write_path "$workspace")"
  read_path="$(solar_client_settings_path "$workspace")"
  mkdir -p "$workspace/.solar"
  python3 - <<'PY' "$write_path" "$read_path" "$@"
import json, os, sys, tempfile

write_path, read_path = sys.argv[1], sys.argv[2]
planets = []
seen = set()
for planet in sys.argv[3:]:
    planet = planet.strip()
    if not planet or "/" in planet or "\\" in planet or planet in (".", ".."):
        sys.stderr.write(f"ERROR: invalid planet name: {planet!r}\n")
        sys.exit(2)
    if planet not in seen:
        seen.add(planet)
        planets.append(planet)

data = {}
if os.path.isfile(read_path):
    try:
        with open(read_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        sys.stderr.write(f"ERROR: invalid Solar workspace settings: {read_path}: {exc}\n")
        sys.exit(1)
    if not isinstance(data, dict):
        sys.stderr.write(f"ERROR: Solar workspace settings must be a JSON object: {read_path}\n")
        sys.exit(1)

data["sync_exclude_planets"] = planets
data["scope"] = "workspace"
data["layout"] = "solar-client-v1.2"

os.makedirs(os.path.dirname(write_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=os.path.dirname(write_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, write_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise

legacy = os.path.join(os.path.dirname(write_path), "manifest.json")
if os.path.isfile(legacy) and os.path.realpath(legacy) != os.path.realpath(write_path):
    os.unlink(legacy)
PY
}

# The alias table ships next to this file, inside the solar-client skill.
solar_client_console_language_py() {
  local helper="${SOLAR_CONSOLE_LANGUAGE_PY:-$_CLIENT_LIB_SCRIPT_DIR/console_language.py}"
  if [[ ! -f "$helper" ]]; then
    printf 'ERROR: console language table is missing: %s. It ships inside the solar-client skill (scripts/console_language.py).\n' "$helper" >&2
    return 1
  fi
  printf '%s\n' "$helper"
}

# Print "true" when codex_agents.enabled is true in .solar/settings.json
# (default false). Tolerant: any read problem prints "false" and exits 0.
solar_client_codex_agents_enabled() {
  local workspace="$1"
  local path
  path="$(solar_client_settings_path "$workspace")"
  [[ -f "$path" ]] || { printf 'false\n'; return 0; }
  python3 - <<'PY' "$path"
import json, sys
enabled = False
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
    block = data.get("codex_agents") if isinstance(data, dict) else None
    enabled = bool(block.get("enabled")) if isinstance(block, dict) else False
except Exception:
    enabled = False
print("true" if enabled else "false")
PY
}

# Codex native agent publisher (opt-in); ships next to this file.
solar_client_codex_agents_py() {
  local helper="${SOLAR_CODEX_AGENTS_PY:-$_CLIENT_LIB_SCRIPT_DIR/codex_agents.py}"
  if [[ ! -f "$helper" ]]; then
    printf 'ERROR: Codex agent publisher is missing: %s. It ships inside the solar-client skill (scripts/codex_agents.py).\n' "$helper" >&2
    return 1
  fi
  printf '%s\n' "$helper"
}

# Dashboard registration helper; ships next to this file.
solar_client_dashboards_py() {
  local helper="${SOLAR_DASHBOARDS_PY:-$_CLIENT_LIB_SCRIPT_DIR/dashboards.py}"
  if [[ ! -f "$helper" ]]; then
    printf 'ERROR: dashboard registration helper is missing: %s. It ships inside the solar-client skill (scripts/dashboards.py).\n' "$helper" >&2
    return 1
  fi
  printf '%s\n' "$helper"
}

# Effective console language: en when the key is missing or not Spanish.
solar_client_read_language() {
  local workspace="$1"
  local path helper
  helper="$(solar_client_console_language_py)" || return 1
  path="$(solar_client_settings_path "$workspace")"
  [[ -f "$path" ]] || { printf '%s\n' "en"; return 0; }
  python3 - <<'PY' "$path" "$helper"
import importlib.util, json, sys
path, helper = sys.argv[1], sys.argv[2]
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
except Exception as exc:
    sys.stderr.write(f"ERROR: invalid Solar workspace settings: {path}: {exc}\n")
    sys.exit(1)
if not isinstance(data, dict):
    sys.stderr.write(f"ERROR: Solar workspace settings must be a JSON object: {path}\n")
    sys.exit(1)
spec = importlib.util.spec_from_file_location("console_language", helper)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(module.effective_language(data.get("language")))
PY
}

# Write canonical "en" or "es" into .solar/settings.json. Other keys stay.
# Accepted aliases are defined in console_language.py.
solar_client_write_language() {
  local workspace="$1"
  local requested="${2:-}"
  local write_path read_path language helper
  helper="$(solar_client_console_language_py)" || return 1
  write_path="$(solar_client_settings_write_path "$workspace")"
  read_path="$(solar_client_settings_path "$workspace")"
  language="$(python3 "$helper" canonical "$requested")"
  mkdir -p "$workspace/.solar"
  python3 - <<'PY' "$write_path" "$read_path" "$language"
import json, os, sys, tempfile

write_path, read_path, language = sys.argv[1:4]
if language not in {"en", "es"}:
    sys.stderr.write("ERROR: language must be en or es\n")
    sys.exit(2)

data = {}
if os.path.isfile(read_path):
    try:
        with open(read_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        sys.stderr.write(f"ERROR: invalid Solar workspace settings: {read_path}: {exc}\n")
        sys.exit(1)
    if not isinstance(data, dict):
        sys.stderr.write(f"ERROR: Solar workspace settings must be a JSON object: {read_path}\n")
        sys.exit(1)

data["language"] = language
data["scope"] = data.get("scope") or "workspace"
data["layout"] = data.get("layout") or "solar-client-v1.2"

os.makedirs(os.path.dirname(write_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=os.path.dirname(write_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, write_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise

legacy = os.path.join(os.path.dirname(write_path), "manifest.json")
if os.path.isfile(legacy) and os.path.realpath(legacy) != os.path.realpath(write_path):
    os.unlink(legacy)
print(language)
PY
}

# Writes .solar/settings.json (layout solar-client-v1.2). Prefer this name over the legacy alias.
solar_client_write_settings_v12() {
  local workspace="$1"
  local client_root="$2"
  local preserve_synced="${3:-}"
  local profile_json="${4:-}"
  local version commit synced_at write_path read_path
  local git_identity
  git_identity="$(solar_client_git_identity "$client_root")"
  read -r version commit <<< "$git_identity"
  synced_at="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  write_path="$(solar_client_settings_write_path "$workspace")"
  read_path="$(solar_client_settings_path "$workspace")"
  if [[ -n "$preserve_synced" && -f "$read_path" ]]; then
    local existing
    existing="$(python3 - <<'PY' "$read_path"
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
    print(data.get("synced_at", ""))
except Exception:
    print("")
PY
)" || existing=""
    if [[ -n "$existing" ]]; then
      synced_at="$existing"
    fi
  fi
  mkdir -p "$workspace/.solar"
  python3 - <<PY "$write_path" "$read_path" "$version" "$commit" "$synced_at" "$profile_json"
import json, os, sys, tempfile

write_path, read_path, version, commit, synced_at, profile_json = sys.argv[1:7]
managed = {
    "scope": "workspace",
    "layout": "solar-client-v1.2",
    "client_version": version,
    "core_version": version,
    "core_commit": commit,
    "governance_seed": f"workspace-AGENTS@{version}",
    "channel": "stable",
    "synced_at": synced_at,
    "core_source": "global",
    "requires_global_client": True,
    "portable_capabilities": [],
}

existing = {}
if os.path.isfile(read_path):
    try:
        with open(read_path, encoding="utf-8") as fh:
            existing = json.load(fh)
    except Exception:
        existing = {}

data = dict(existing)
data.update(managed)
if profile_json:
    profile = json.loads(profile_json)
    if not isinstance(profile, dict):
        raise ValueError("Invalid Client profile")
    data["agents_skill_profile"] = profile
# Global mode is not a snapshot. Drop the portable keys this writer does not own.
for key in ("bundle_path", "bundle_checksum", "snapshot_at", "snapshot_outdated"):
    data.pop(key, None)

os.makedirs(os.path.dirname(write_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=os.path.dirname(write_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    # Test hook: fail after temp write, before commit — legacy must remain.
    if os.environ.get("SOLAR_CLIENT_TEST_FAIL_BEFORE_REPLACE") == "1":
        raise RuntimeError("injected fail before replace")
    os.replace(tmp, write_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise

# Delete legacy only after settings.json is committed.
legacy = os.path.join(os.path.dirname(write_path), "manifest.json")
if os.path.isfile(legacy) and os.path.realpath(legacy) != os.path.realpath(write_path):
    os.unlink(legacy)
PY
}

# Deprecated alias (writes v1.2 settings.json). Prefer solar_client_write_settings_v12.
solar_client_write_manifest_v11() {
  solar_client_write_settings_v12 "$@"
}

solar_client_manifest_core_version() {
  local manifest="$1"
  python3 - <<'PY' "$manifest" 2>/dev/null || echo ""
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
    print(data.get("core_version") or data.get("version") or "")
except Exception:
    print("")
PY
}

solar_client_manifest_core_commit() {
  local manifest="$1"
  python3 - <<'PY' "$manifest" 2>/dev/null || echo ""
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
    print(data.get("core_commit") or "")
except Exception:
    print("")
PY
}

# After sync: align settings core_version/client_version/core_commit with SOLAR_ROOT.
solar_client_bump_manifest_from_install() {
  local workspace="$1"
  local client_root="$2"
  local read_path write_path
  read_path="$(solar_client_settings_path "$workspace")"
  write_path="$(solar_client_settings_write_path "$workspace")"
  [[ -f "$read_path" ]] || return 0
  local version commit
  local git_identity
  git_identity="$(solar_client_git_identity "$client_root")"
  read -r version commit <<< "$git_identity"
  python3 - <<PY "$write_path" "$read_path" "$version" "$commit"
import json, os, sys, tempfile
write_path, read_path, version, commit = sys.argv[1:5]
with open(read_path, encoding="utf-8") as fh:
    data = json.load(fh)
if not isinstance(data, dict):
    raise ValueError(f"Solar workspace settings must be a JSON object: {read_path}")
data["core_version"] = version
data["client_version"] = version
data["core_commit"] = commit
data["scope"] = "workspace"
data["layout"] = "solar-client-v1.2"
if data.get("core_source") != "workspace-snapshot":
    data["core_source"] = "global"
    data["requires_global_client"] = True
os.makedirs(os.path.dirname(write_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=os.path.dirname(write_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, write_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
legacy = os.path.join(os.path.dirname(write_path), "manifest.json")
if os.path.isfile(legacy) and os.path.realpath(legacy) != os.path.realpath(write_path):
    os.unlink(legacy)
PY
}

solar_client_touch_manifest_synced() {
  local workspace="$1"
  local read_path write_path
  read_path="$(solar_client_settings_path "$workspace")"
  write_path="$(solar_client_settings_write_path "$workspace")"
  [[ -f "$read_path" ]] || return 0
  python3 - <<'PY' "$write_path" "$read_path"
import json, os, sys, tempfile
from datetime import datetime, timezone
write_path, read_path = sys.argv[1:3]
with open(read_path, encoding="utf-8") as fh:
    data = json.load(fh)
if not isinstance(data, dict):
    raise ValueError(f"Solar workspace settings must be a JSON object: {read_path}")
data["synced_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
core = data.get("core_version") or data.get("version")
if core:
    data["core_version"] = core
data["scope"] = "workspace"
data["layout"] = "solar-client-v1.2"
os.makedirs(os.path.dirname(write_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=os.path.dirname(write_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, write_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
legacy = os.path.join(os.path.dirname(write_path), "manifest.json")
if os.path.isfile(legacy) and os.path.realpath(legacy) != os.path.realpath(write_path):
    os.unlink(legacy)
PY
}

solar_client_paths_equal() {
  local a b
  a="$(_resolve_abs "$1" 2>/dev/null || echo "$1")"
  b="$(_resolve_abs "$2" 2>/dev/null || echo "$2")"
  [[ "$a" == "$b" ]]
}

solar_client_workspace_layout() {
  local ws="$1"
  if solar_client_settings_exists "$ws"; then
    echo "client"
    return 0
  fi
  if [[ -d "$ws/solar/core" && -f "$ws/solar/core/AGENTS.md" ]]; then
    echo "legacy_solar"
    return 0
  fi
  if [[ -d "$ws/core" && -f "$ws/core/AGENTS.md" ]]; then
    echo "legacy_root"
    return 0
  fi
  return 1
}

# IDE and cache leftovers only. `sun/` and `.env` in the install folder may be the
# user's only copy, so upgrade never lists or removes them.
solar_client_install_prune_denylist() {
  printf '%s\n' .claude .codex .cursor .gemini .vscode .pytest_cache .DS_Store
}

solar_client_list_install_artifacts() {
  local root="$1"
  local name
  while IFS= read -r name; do
    [[ -n "$name" ]] || continue
    if [[ -e "$root/$name" ]]; then
      echo "$root/$name"
    fi
  done < <(solar_client_install_prune_denylist)
}

# True unless a folder holds only links into a core or planet and Solar's record. Caches never count.
solar_client_has_own_files() {
  case "${1##*/}" in .pytest_cache|.DS_Store) return 1 ;; esac
  local found
  # A folder that cannot be read whole may hold them: it is never the one to delete.
  found="$(find "$1/" \( -type f ! -name .solar-managed ! -name .DS_Store \) -print \
    -o -type l ! -lname '*/core/*' ! -lname '*/planets/*' -print 2>/dev/null)" || return 0
  [[ -n "$found" ]]
}

solar_client_prune_install_root() {
  local root="$1"
  local dry_run="${2:-false}"
  local path kept
  kept="$root/.ide-folders.pre-upgrade.$(date +%Y%m%d%H%M%S)"
  while IFS= read -r path; do
    [[ -n "$path" ]] || continue
    if [[ "$dry_run" == true ]]; then
      echo "would remove: $path"
    elif solar_client_has_own_files "$path"; then
      # Personal skills or settings may be here, if this install was once a workspace.
      mkdir -p "$kept"
      chmod 700 "$kept"
      mv "$path" "$kept/"
      echo "OK: moved $path to $kept/"
    else
      rm -rf "$path"
      echo "OK: removed $path"
    fi
  done < <(solar_client_list_install_artifacts "$root")
}

solar_client_print_upgrade_report() {
  local ws="$1"
  local root="$2"
  local layout manifest_layout git_ver git_commit
  layout="$(solar_client_workspace_layout "$ws" 2>/dev/null || echo "unknown")"
  local git_identity
  git_identity="$(solar_client_git_identity "$root")"
  read -r git_ver git_commit <<< "$git_identity"
  manifest_layout=""
  if solar_client_settings_exists "$ws"; then
    manifest_layout="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("layout",""))' "$(solar_client_settings_path "$ws")" 2>/dev/null || true)"
  fi
  echo "Solar Client upgrade"
  echo "  SOLAR_WORKSPACE=$ws"
  echo "  SOLAR_ROOT=$root"
  echo "  workspace_layout=$layout"
  echo "  install_git=$git_ver (${git_commit:0:12})"
  echo "  settings.layout=${manifest_layout:-<none>}"
  if [[ "$git_ver" == v0.8.* ]] || [[ "$git_ver" == v0.9.* ]]; then
    echo "  HINT: update framework repo: cd \"$root\" && git fetch && git checkout v0.10.0"
  fi
  if [[ -f "$ws/.env" ]]; then
    if grep -Eq '^[[:space:]]*(SOLAR_ROUTER_GEMINI_CMD|SOLAR_AI_GEMINI_CMD)=' "$ws/.env"; then
      echo "  WARN: remove SOLAR_ROUTER_GEMINI_CMD / SOLAR_AI_GEMINI_CMD. Do not rename the value in place (e.g. gemini -y is invalid under AGY). Optional: SOLAR_ROUTER_AGY_CMD (the default agy command is used when unset)"
    fi
    if grep -Eiq '^[[:space:]]*(SOLAR_ROUTER_PROVIDER_PRIORITY|SOLAR_AI_PROVIDER_PRIORITY)=.*gemini' "$ws/.env"; then
      echo "  WARN: provider priority lists unsupported gemini — use agy (run solar client update)"
    fi
  fi
}

# Workspace entries that stay at SOLAR_WORKSPACE root (runtime / client metadata).
solar_client_restructure_should_keep() {
  local base="$1"
  case "$base" in
    sun|planets|.solar|solar|scratch|.DS_Store|.pytest_cache) return 0 ;;
    .env|.env.clean|.env.mac) return 0 ;;
    .claude|.codex|.cursor|.gemini|.vscode) return 0 ;;
  esac
  [[ "$base" == .venv* ]] && return 0
  [[ "$base" == *.pre-upgrade.* ]] && return 0
  return 1
}

# True when framework/install artifacts still live at workspace root (not workspace governance).
# Root AGENTS.md from client init is workspace governance and must not count as framework.
solar_client_framework_at_workspace_root() {
  local ws="$1"
  [[ -d "$ws/core" && -f "$ws/core/AGENTS.md" ]] && return 0
  [[ -d "$ws/.git" && ! -d "$ws/solar/.git" ]] && return 0
  [[ -d "$ws/.github" && ! -d "$ws/solar/.github" ]] && return 0
  [[ -f "$ws/CHANGELOG.md" && ! -f "$ws/solar/CHANGELOG.md" ]] && return 0
  return 1
}

solar_client_restructure_complete() {
  local ws="$1"
  [[ -d "$ws/solar/core" && -f "$ws/solar/core/AGENTS.md" ]] \
    && ! solar_client_framework_at_workspace_root "$ws"
}

solar_client_restructure_needed() {
  local ws="$1"
  solar_client_restructure_complete "$ws" && return 1
  solar_client_framework_at_workspace_root "$ws"
}

solar_client_restructure_iter_entries() {
  local ws="$1"
  local entry base
  shopt -s nullglob
  for entry in "$ws"/* "$ws"/.[!.]* "$ws"/..?*; do
    [[ -e "$entry" ]] || continue
    base="$(basename "$entry")"
    solar_client_restructure_should_keep "$base" && continue
    if [[ -e "$ws/solar/$base" ]]; then
      echo "WARN: skip $base (already exists under solar/)" >&2
      continue
    fi
    printf '%s\n' "$entry"
  done
  shopt -u nullglob
}

solar_client_restructure_plan() {
  local ws="$1"
  solar_client_restructure_needed "$ws" || return 1
  echo "mkdir -p $ws/solar"
  local entry
  while IFS= read -r entry; do
    [[ -n "$entry" ]] || continue
    echo "mv $entry $ws/solar/"
  done < <(solar_client_restructure_iter_entries "$ws")
}

# Install snapshots: nested layout (workspace + solar/ child) → $SOLAR_WORKSPACE/backups.
solar_client_backups_dir() {
  local install_root="$1"
  local workspace="${2:-}"
  install_root="$(_resolve_abs "$install_root" 2>/dev/null || echo "$install_root")"
  if [[ -n "$workspace" ]]; then
    workspace="$(_resolve_abs "$workspace" 2>/dev/null || echo "$workspace")"
    if [[ "$install_root" != "$workspace" && "$install_root" == "$workspace/"* ]]; then
      echo "$workspace/backups"
      return 0
    fi
  fi
  echo "$install_root/backups"
}

solar_client_backup_label() {
  local version="$1"
  version="${version#v}"
  version="${version//\//-}"
  echo "${version}-$(date +%Y%m%d-%H%M%S)"
}

solar_client_rotate_backups() {
  local root="$1"
  local keep="${2:-5}"
  local workspace="${3:-}"
  local bdir
  bdir="$(solar_client_backups_dir "$root" "$workspace")"
  [[ -d "$bdir" ]] || return 0
  local count=0
  while IFS= read -r dir; do
    [[ -n "$dir" ]] || continue
    count=$((count + 1))
    if [[ "$count" -gt "$keep" ]]; then
      rm -rf "$dir"
      echo "OK: pruned old backup $dir"
    fi
  done < <(
    find "$bdir" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | while IFS= read -r d; do
      [[ -n "$d" ]] || continue
      if stat -c '%Y' "$d" >/dev/null 2>&1; then
        printf '%s\t%s\n' "$(stat -c '%Y' "$d")" "$d"
      else
        printf '%s\t%s\n' "$(stat -f '%m' "$d" 2>/dev/null || echo 0)" "$d"
      fi
    done | sort -t$'\t' -k1 -rn | cut -f2-
  )
}

solar_client_backup_install_git() {
  local root="$1"
  local version="$2"
  local workspace="${3:-}"
  local label dest
  label="$(solar_client_backup_label "$version")"
  dest="$(solar_client_backups_dir "$root" "$workspace")/$label"
  mkdir -p "$(dirname "$dest")"
  # Full install tree (including .git/objects) for restorable SOLAR_ROOT snapshots.
  rsync -a \
    --exclude 'backups' \
    "$root/" "$dest/"
  echo "$dest"
}

solar_client_backup_install_core() {
  local root="$1"
  local version="$2"
  local workspace="${3:-}"
  local label dest
  label="$(solar_client_backup_label "$version")"
  dest="$(solar_client_backups_dir "$root" "$workspace")/$label/core"
  mkdir -p "$dest"
  if [[ -d "$root/core" ]]; then
    rsync -a "$root/core/" "$dest/"
  fi
  echo "$(solar_client_backups_dir "$root" "$workspace")/$label"
}

solar_client_git_clean() {
  local root="$1"
  git -C "$root" diff --quiet 2>/dev/null && git -C "$root" diff --cached --quiet 2>/dev/null
}

# Fase 2.1: git install — rsync snapshot only with explicit --backup (rollback = git tags).
solar_client_should_rsync_backup_git() {
  local _root="$1"
  local force_backup="${2:-false}"
  [[ "$force_backup" == true ]]
}

solar_client_git_fetch() {
  local root="$1"
  if git -C "$root" remote get-url origin >/dev/null 2>&1; then
    git -C "$root" fetch --tags origin
  else
    git -C "$root" fetch --tags 2>/dev/null || true
  fi
}

solar_client_git_remote_tag_version() {
  local root="$1"
  local ref="${2:-}"
  if [[ -z "$ref" ]]; then
    git -C "$root" describe --tags origin/main 2>/dev/null \
      || git -C "$root" describe --tags origin/master 2>/dev/null \
      || git -C "$root" describe --tags --abbrev=0 2>/dev/null \
      || echo ""
  else
    git -C "$root" describe --tags "$ref" 2>/dev/null || echo "$ref"
  fi
}

solar_client_apply_git_update() {
  local root="$1"
  local tag="${2:-}"
  local yes="${3:-false}"

  if ! git -C "$root" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "ERROR: SOLAR_ROOT is not a git repository: $root" >&2
    return 1
  fi

  if ! solar_client_git_clean "$root"; then
    echo "WARN: SOLAR_ROOT has uncommitted changes"
    if [[ "$yes" != true ]]; then
      echo "ERROR: re-run with --yes to update anyway" >&2
      return 1
    fi
  fi

  solar_client_git_fetch "$root"

  if [[ -n "$tag" ]]; then
    if ! git -C "$root" rev-parse "$tag^{commit}" >/dev/null 2>&1; then
      echo "ERROR: tag/ref not found after fetch: $tag" >&2
      return 1
    fi
    git -C "$root" checkout "$tag"
  else
    echo "ERROR: git update requires an explicit ref (stable release or --ref)" >&2
    return 1
  fi
  return 0
}

solar_client_apply_bundle_update() {
  local root="$1"
  local from_dev="${2:-true}"
  local from_tag="${3:-}"
  local bundle_script="$4"

  local tmpdir
  tmpdir="$(mktemp -d)"

  local -a bundle_args=(--output "$tmpdir" --force)
  if [[ -n "$from_tag" ]]; then
    bundle_args+=(--from-tag "$from_tag")
  else
    bundle_args+=(--from-dev)
  fi

  bash "$bundle_script" "${bundle_args[@]}"
  mkdir -p "$root/core"
  rsync -a --delete \
    --exclude '.venv' --exclude '__pycache__' --exclude 'node_modules' \
    "$tmpdir/core/" "$root/core/"
  rm -rf "$tmpdir"
}

solar_client_manifest_needs_repair() {
  local manifest="$1"
  [[ -f "$manifest" ]] || return 0
  if grep -q '^<<<<<<<' "$manifest" 2>/dev/null; then
    return 0
  fi
  python3 - <<'PY' "$manifest"
import json, sys
path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
except Exception:
    sys.exit(0)  # needs repair
layout = data.get("layout", "")
core = data.get("core_version") or data.get("version") or ""
if layout not in ("solar-client-v1.1", "solar-client-v1.2") or not core:
    sys.exit(0)
sys.exit(1)
PY
}

solar_client_repair_manifest() {
  local workspace="$1"
  local install_root="$2"
  solar_client_write_settings_v12 "$workspace" "$install_root" preserve_synced=1
}

solar_client_manifest_field() {
  local manifest="$1"
  local field="$2"
  python3 - <<'PY' "$manifest" "$field" 2>/dev/null || echo ""
import json, sys
path, field = sys.argv[1:3]
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    val = data.get(field, "")
    if isinstance(val, bool):
        print("true" if val else "false")
    elif isinstance(val, list):
        print(",".join(str(x) for x in val))
    else:
        print(val or "")
except Exception:
    print("")
PY
}

solar_client_manifest_core_source() {
  solar_client_manifest_field "$1" "core_source"
}

# Global install for a portable workspace. The bundle is never that install.
# SOLAR_CLIENT_GLOBAL_INSTALL_OVERRIDE (including empty) skips discovery.
solar_client_portable_update_root() {
  local workspace="${SOLAR_WORKSPACE:-}"
  local root="" candidate
  if [[ -n "${SOLAR_CLIENT_GLOBAL_INSTALL_OVERRIDE+x}" ]]; then
    if [[ -z "${SOLAR_CLIENT_GLOBAL_INSTALL_OVERRIDE}" ]]; then
      return 1
    fi
    root="$(_resolve_abs "$SOLAR_CLIENT_GLOBAL_INSTALL_OVERRIDE")"
    if _resolve_validate_root "$root" \
      && { [[ -z "$workspace" ]] || ! _resolve_is_workspace_bundle_root "$root" "$workspace"; }; then
      printf '%s\n' "$root"
      return 0
    fi
    return 1
  fi
  local -a candidates=()
  [[ -n "${SOLAR_GLOBAL_ROOT:-}" ]] && candidates+=("$SOLAR_GLOBAL_ROOT")
  [[ -n "${SOLAR_ROOT:-}" ]] && candidates+=("$SOLAR_ROOT")
  candidates+=("${HOME}/.local/share/solar" "${HOME}/Solar/solar")
  candidates+=("$(_resolve_abs "$_CLIENT_LIB_SCRIPT_DIR/../../../..")")
  for candidate in "${candidates[@]}"; do
    [[ -n "$candidate" && -d "$candidate" ]] || continue
    root="$(_resolve_abs "$candidate")"
    if [[ -n "$workspace" ]] && _resolve_is_workspace_bundle_root "$root" "$workspace"; then
      continue
    fi
    if _resolve_validate_root "$root"; then
      printf '%s\n' "$root"
      return 0
    fi
  done
  return 1
}

# Back to core_source=global. Settings go through the canonical writer.
# IDE links are republished from the global install before the bundle moves.
# The bundle directory is moved aside, not deleted. Nothing is touched when
# the global install cannot be resolved. If the links cannot be rebuilt, the
# bundle stays and the caller is told to run solar client sync.
solar_client_leave_portable() {
  local workspace="$1"
  local global_root bundle stamp dest
  if ! global_root="$(solar_client_portable_update_root)"; then
    echo "ERROR: leaving portable mode needs the global install, and none was found. Nothing was changed." >&2
    return 1
  fi
  solar_client_write_settings_v12 "$workspace" "$global_root"
  # Settings now say global. Republish IDE links before the bundle moves,
  # so .claude/, .gemini/ and .codex/ stop pointing at .solar/bundle.
  local sync_script="$global_root/core/skills/solar-client/scripts/sync-clients.sh"
  if [[ ! -f "$sync_script" ]]; then
    echo "ERROR: settings are global, but IDE links could not be rebuilt. The bundle was left in place. Run: solar client sync" >&2
    return 1
  fi
  if ! (
    cd "$workspace"
    SOLAR_WORKSPACE="$workspace" \
      SOLAR_ROOT="$global_root" \
      SOLAR_CORE_SOURCE=global \
      SOLAR_CLIENT_GLOBAL_INSTALL_OVERRIDE="$global_root" \
      bash "$sync_script"
  ); then
    echo "ERROR: settings are global, but IDE links could not be rebuilt. The bundle was left in place. Run: solar client sync" >&2
    return 1
  fi
  bundle="$(solar_client_bundle_dir "$workspace")"
  if [[ -d "$bundle" ]]; then
    stamp="$(date -u +%Y%m%dT%H%M%SZ)"
    dest="${bundle}.removed-${stamp}"
    if [[ -e "$dest" ]]; then
      dest="${dest}-$$"
    fi
    mv "$bundle" "$dest"
    echo "Moved bundle aside to $dest"
  fi
  echo "OK: core_source=global ($global_root)"
}

solar_client_bundle_dir() {
  printf '%s/.solar/bundle' "$1"
}

solar_client_bundle_core_dir() {
  printf '%s/core' "$(solar_client_bundle_dir "$1")"
}

solar_client_max_bundle_mb() {
  local from_env="${SOLAR_MAX_BUNDLE_MB:-}"
  if [[ -n "$from_env" && "$from_env" =~ ^[0-9]+$ ]]; then
    echo "$from_env"
    return 0
  fi
  echo "200"
}

solar_client_bundle_size_mb() {
  local bundle_dir="$1"
  [[ -d "$bundle_dir" ]] || { echo "0"; return 0; }
  local bytes
  if du -sk "$bundle_dir" >/dev/null 2>&1; then
    bytes="$(du -sk "$bundle_dir" | awk '{print $1 * 1024}')"
  else
    bytes="$(find "$bundle_dir" -type f -print0 2>/dev/null | xargs -0 stat -f '%z' 2>/dev/null | awk '{s+=$1} END {print s+0}')"
  fi
  python3 - <<PY "$bytes"
import sys
b = int(sys.argv[1] or 0)
print(f"{b / (1024*1024):.2f}")
PY
}

solar_client_check_snapshot_outdated() {
  local workspace="$1"
  local install_root="${2:-}"
  local manifest
  manifest="$(solar_client_settings_path "$workspace")"
  [[ -f "$manifest" ]] || return 1
  [[ "$(solar_client_manifest_core_source "$manifest")" == "workspace-snapshot" ]] || return 1
  local bundle_ver global_ver
  bundle_ver="$(solar_client_manifest_core_version "$manifest")"
  if [[ -n "$install_root" ]] && _resolve_is_workspace_bundle_root "$install_root" "$workspace" 2>/dev/null; then
    install_root=""
  fi
  if [[ -z "$install_root" ]]; then
    install_root="$(solar_global_install_root 2>/dev/null || true)"
  fi
  [[ -n "$install_root" ]] || return 1
  local git_identity
  git_identity="$(solar_client_git_identity "$install_root")"
  read -r global_ver _ <<< "$git_identity"
  [[ -n "$bundle_ver" && -n "$global_ver" && "$bundle_ver" != "$global_ver" && "$global_ver" != dev* ]]
}

solar_client_write_manifest_portable() {
  local workspace="$1"
  local bundle_checksum="$2"
  local capabilities="${3:-}"
  local write_path read_path
  write_path="$(solar_client_settings_write_path "$workspace")"
  read_path="$(solar_client_settings_path "$workspace")"
  local snapshot_at synced_at existing_ver existing_commit global_root
  snapshot_at="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  synced_at="$snapshot_at"
  existing_ver=""
  existing_commit=""
  mkdir -p "$workspace/.solar"
  if [[ -f "$read_path" ]]; then
    synced_at="$(solar_client_manifest_field "$read_path" synced_at)"
    [[ -n "$synced_at" ]] || synced_at="$snapshot_at"
  fi
  if global_root="$(solar_global_install_root 2>/dev/null || true)" && [[ -n "$global_root" ]]; then
    local git_identity
    git_identity="$(solar_client_git_identity "$global_root")"
    read -r existing_ver existing_commit <<< "$git_identity"
  elif [[ -f "$read_path" ]]; then
    existing_ver="$(solar_client_manifest_core_version "$read_path")"
    existing_commit="$(solar_client_manifest_core_commit "$read_path")"
  fi
  python3 - <<PY "$write_path" "$read_path" "$bundle_checksum" "$snapshot_at" "$synced_at" "$existing_ver" "$existing_commit" "$capabilities"
import json, os, sys, tempfile
write_path, read_path, checksum, snapshot_at, synced_at, ver, commit, caps = sys.argv[1:9]
caps_list = [c.strip() for c in caps.split(",") if c.strip()] if caps else []
data = {}
if os.path.isfile(read_path):
    try:
        with open(read_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        pass
data.update({
    "scope": "workspace",
    "layout": "solar-client-v1.2",
    "core_source": "workspace-snapshot",
    "requires_global_client": False,
    "portable_capabilities": caps_list,
    "bundle_path": ".solar/bundle",
    "bundle_checksum": checksum,
    "snapshot_at": snapshot_at,
    "snapshot_outdated": False,
    "synced_at": synced_at,
    "channel": data.get("channel") or "stable",
})
if ver:
    data["core_version"] = ver
    data["client_version"] = ver
if commit:
    data["core_commit"] = commit
os.makedirs(os.path.dirname(write_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=os.path.dirname(write_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, write_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
legacy = os.path.join(os.path.dirname(write_path), "manifest.json")
if os.path.isfile(legacy) and os.path.realpath(legacy) != os.path.realpath(write_path):
    os.unlink(legacy)
PY
}

solar_client_mark_snapshot_outdated() {
  local workspace="$1"
  local outdated="${2:-true}"
  local read_path write_path
  read_path="$(solar_client_settings_path "$workspace")"
  write_path="$(solar_client_settings_write_path "$workspace")"
  [[ -f "$read_path" ]] || return 0
  python3 - <<PY "$write_path" "$read_path" "$outdated"
import json, os, sys, tempfile
write_path, read_path, outdated = sys.argv[1], sys.argv[2], sys.argv[3] == "true"
with open(read_path, encoding="utf-8") as fh:
    data = json.load(fh)
if not isinstance(data, dict):
    raise ValueError(f"Solar workspace settings must be a JSON object: {read_path}")
data["snapshot_outdated"] = outdated
data["scope"] = "workspace"
data["layout"] = "solar-client-v1.2"
os.makedirs(os.path.dirname(write_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=os.path.dirname(write_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, write_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
legacy = os.path.join(os.path.dirname(write_path), "manifest.json")
if os.path.isfile(legacy) and os.path.realpath(legacy) != os.path.realpath(write_path):
    os.unlink(legacy)
PY
}

solar_client_bundle_validate() {
  local workspace="$1"
  local strict="${2:-false}"
  local bundle_dir manifest index checksums
  bundle_dir="$(solar_client_bundle_dir "$workspace")"
  manifest="$(solar_client_settings_path "$workspace")"
  index="$bundle_dir/index.json"
  checksums="$bundle_dir/checksums.sha256"

  [[ -d "$bundle_dir" ]] || { echo "missing bundle directory"; return 1; }
  [[ -f "$index" ]] || { echo "missing index.json"; return 1; }
  [[ -f "$checksums" ]] || { echo "missing checksums.sha256"; return 1; }
  [[ -d "$bundle_dir/core/skills" ]] || { echo "missing bundle core/skills/"; return 1; }

  python3 - <<'PY' "$index" "$checksums" "$bundle_dir" "$strict"
import hashlib, json, os, sys

index_path, sums_path, bundle_dir, strict = sys.argv[1:5]
strict = strict == "true"

with open(index_path, encoding="utf-8") as fh:
    index = json.load(fh)

entries = index.get("files") or index.get("entries") or []
if not entries:
    print("index.json has no file entries")
    sys.exit(1)

expected = {}
if os.path.isfile(sums_path):
    with open(sums_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) == 2:
                expected[parts[1]] = parts[0]

missing = []
bad = []
for item in entries:
    rel = item.get("path") or item.get("rel") or ""
    if not rel:
        continue
    full = os.path.join(bundle_dir, rel)
    if not os.path.isfile(full):
        missing.append(rel)
        continue
    if rel in expected:
        h = hashlib.sha256()
        with open(full, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        if h.hexdigest() != expected[rel]:
            bad.append(rel)

if missing:
    print("missing bundled files: " + ", ".join(missing[:5]))
    sys.exit(1)
if bad:
    print("checksum mismatch: " + ", ".join(bad[:5]))
    sys.exit(1)

if strict:
    for item in entries:
        rel = item.get("path") or item.get("rel") or ""
        base = os.path.basename(rel)
        if base == ".env" or base.endswith(".env") or "/.env" in rel:
            print(f"secret denylist: {rel}")
            sys.exit(1)
PY
}

solar_client_bundle_scan_secrets() {
  local workspace="$1"
  local bundle_dir
  bundle_dir="$(solar_client_bundle_dir "$workspace")"
  [[ -f "$bundle_dir/index.json" ]] || return 0
  python3 - <<'PY' "$bundle_dir/index.json" "$bundle_dir"
import json, os, re, sys
index_path, bundle_dir = sys.argv[1:3]
with open(index_path, encoding="utf-8") as fh:
    entries = json.load(fh).get("files") or []
literal_pat = re.compile(r"sk-(?:ant|proj)-[a-z0-9-]{20,}")
found = []
for item in entries:
    rel = item.get("path") or ""
    if rel.endswith(".env") or "/.env" in rel:
        found.append(rel)
        continue
    full = os.path.join(bundle_dir, rel)
    if not os.path.isfile(full):
        continue
    try:
        with open(full, encoding="utf-8", errors="replace") as fh:
            text = fh.read(65536)
        if literal_pat.search(text):
            found.append(f"{rel}:literal-token")
    except OSError:
        pass
for f in found:
    print(f)
PY
}

solar_client_update_check_report() {
  local install_root="$1"
  local workspace="${2:-}"

  local git_identity
  git_identity="$(solar_client_git_identity "$install_root")"
  read -r gv gc <<< "$git_identity"
  echo "Global Solar Client (SOLAR_ROOT):"
  echo "  path=$install_root"
  echo "  version=$gv commit=${gc:0:12}"

  if [[ -d "$install_root/.git" ]]; then
    solar_client_git_fetch "$install_root" 2>/dev/null || true
    local remote_ver
    remote_ver="$(solar_client_git_remote_tag_version "$install_root" "")"
    if [[ -n "$remote_ver" && "$remote_ver" != "$gv" ]]; then
      echo "  remote_available=$remote_ver"
      echo "  HINT: solar client update --tag $remote_ver"
    fi
  fi

  if [[ -n "$workspace" ]] && solar_client_settings_exists "$workspace"; then
    local mv core_src settings_path
    settings_path="$(solar_client_settings_path "$workspace")"
    mv="$(solar_client_manifest_core_version "$settings_path")"
    core_src="$(solar_client_manifest_core_source "$settings_path")"
    echo "Workspace settings core_version=${mv:-<none>} core_source=${core_src:-global}"
    if [[ "$core_src" == "workspace-snapshot" ]]; then
      if solar_client_check_snapshot_outdated "$workspace" "$install_root"; then
        echo "WARN: workspace bundle snapshot_outdated (global=$gv bundle=$mv) — run: solar client bundle create"
        solar_client_mark_snapshot_outdated "$workspace" true
      fi
    fi
    if [[ -n "$mv" && "$gv" != "$mv" && "$gv" != dev* && "$core_src" == "global" ]]; then
      echo "WARN: global client updated — run: solar client sync"
    fi
    if solar_client_manifest_needs_repair "$settings_path"; then
      echo "WARN: settings may need repair — run: solar client update --repair"
    fi
  elif [[ -n "$workspace" ]]; then
    echo "Workspace settings=<none>"
  fi
}

# LaunchAgent plist path (macOS solar-system supervisor).
solar_client_launchagent_plist_path() {
  printf '%s\n' "${HOME}/Library/LaunchAgents/${SOLAR_SYSTEM_LAUNCHD_LABEL:-com.solar.system}.plist"
}

# Source solar-system helpers from an install root (post-update tree).
solar_client_source_system_lib() {
  local install_root="$1"
  local lib="${install_root}/core/skills/solar-system/scripts/system_lib.sh"
  [[ -f "$lib" ]] || return 1
  # shellcheck source=/dev/null
  source "$lib"
}

# Classify LaunchAgent SOLAR_ROOT vs install_root.
# Prints one token: skipped_os|no_system_lib|absent|<classify tokens from system_lib>
# Test hook: SOLAR_CLIENT_LAUNCHAGENT_STATUS_OVERRIDE forces the returned status.
solar_client_assess_launchagent() {
  local install_root="$1"
  local plist status plist_root

  if [[ -n "${SOLAR_CLIENT_LAUNCHAGENT_STATUS_OVERRIDE:-}" ]]; then
    printf '%s\n' "$SOLAR_CLIENT_LAUNCHAGENT_STATUS_OVERRIDE"
    return 0
  fi

  if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "skipped_os"
    return 0
  fi
  if ! solar_client_source_system_lib "$install_root"; then
    echo "no_system_lib"
    return 0
  fi
  plist="$(solar_client_launchagent_plist_path)"
  if [[ ! -f "$plist" ]]; then
    echo "absent"
    return 0
  fi
  plist_root="$(solar_system_plist_solar_root "$plist" || true)"
  status="$(solar_system_classify_plist_root "$plist_root" "$install_root")"
  printf '%s\n' "$status"
}

# Report / optionally repair LaunchAgent binding after update.
# Args: install_root, reinstall(true|false)
# Returns 0 for read-only report paths; reinstall/install/gateway failures return non-zero.
# Test hooks (optional):
#   SOLAR_CLIENT_LAUNCHAGENT_INSTALL_SCRIPT — override install_launchagent_macos.sh
#   SOLAR_CLIENT_GATEWAY_SETUP_SCRIPT — override setup_transport_gateway.sh
solar_client_report_launchagent_binding() {
  local install_root="$1"
  local reinstall="${2:-false}"
  local status plist plist_root install_script setup_script

  status="$(solar_client_assess_launchagent "$install_root")"
  case "$status" in
    skipped_os)
      return 0
      ;;
    no_system_lib)
      echo "LaunchAgent: skipped (solar-system helpers missing under install)"
      return 0
      ;;
    absent)
      echo "LaunchAgent: not installed (optional on this machine)"
      return 0
      ;;
    ok)
      echo "LaunchAgent: ok (plist SOLAR_ROOT matches install)"
      return 0
      ;;
  esac

  plist="$(solar_client_launchagent_plist_path)"
  plist_root=""
  if [[ -z "${SOLAR_CLIENT_LAUNCHAGENT_STATUS_OVERRIDE:-}" ]] \
    && solar_client_source_system_lib "$install_root"; then
    plist_root="$(solar_system_plist_solar_root "$plist" || true)"
  fi
  install_script="${SOLAR_CLIENT_LAUNCHAGENT_INSTALL_SCRIPT:-${install_root}/core/skills/solar-system/scripts/install_launchagent_macos.sh}"
  setup_script="${SOLAR_CLIENT_GATEWAY_SETUP_SCRIPT:-${install_root}/core/skills/solar-gateway/scripts/setup_transport_gateway.sh}"

  echo "WARN: LaunchAgent SOLAR_ROOT is stale or incomplete (status=$status)"
  echo "  plist:  ${plist_root:-<missing>}"
  echo "  active: $install_root"
  echo "  (solar client update does not rewrite the LaunchAgent by default)"

  if [[ "$reinstall" == true ]]; then
    if [[ ! -f "$install_script" ]]; then
      echo "ERROR: missing $install_script" >&2
      return 1
    fi
    echo "Reinstalling LaunchAgent to embed current SOLAR_ROOT…"
    # Ensure child scripts resolve the post-update install.
    export SOLAR_ROOT="$install_root"
    [[ -n "${SOLAR_WORKSPACE:-}" ]] || export SOLAR_WORKSPACE="$(pwd)"
    bash "$install_script" || return 1
    if [[ -f "$setup_script" ]]; then
      echo "Restarting transport gateway so bridges inherit the new SOLAR_ROOT…"
      if ! bash "$setup_script" --restart; then
        echo "ERROR: LaunchAgent reinstalled but transport gateway restart failed" >&2
        echo "  bash \"$setup_script\" --restart" >&2
        return 1
      fi
      SOLAR_CLIENT_GATEWAY_RESTARTED=true
    fi
    # Clear override so post-repair assess can reflect mocks / real state.
    if [[ -n "${SOLAR_CLIENT_LAUNCHAGENT_STATUS_OVERRIDE:-}" ]]; then
      # Test hook: after successful reinstall, treat binding as repaired.
      unset SOLAR_CLIENT_LAUNCHAGENT_STATUS_OVERRIDE
      echo "OK: LaunchAgent SOLAR_ROOT matches install"
      return 0
    fi
    status="$(solar_client_assess_launchagent "$install_root")"
    if [[ "$status" == "ok" ]]; then
      echo "OK: LaunchAgent SOLAR_ROOT matches install"
      return 0
    fi
    echo "ERROR: LaunchAgent still status=$status after reinstall — run: bash \"$install_root/core/skills/solar-system/scripts/check_orchestrator.sh\"" >&2
    return 1
  fi

  echo "  Fix:"
  echo "    solar client update --reinstall-launchagent"
  echo "  Or:"
  echo "    bash \"$install_script\""
  if [[ -f "$setup_script" ]]; then
    echo "    bash \"$setup_script\" --restart"
  fi
}

# Long-running services of THIS install that are running: "gateway" (transport
# bridges) and "host" (console on :9000). A process counts only if its command
# line holds this install's script path (fixed-string match), so services of
# another Solar install on the machine are never mistaken for ours. "async-supervisor" is the
# resident async-tasks supervisor. A one-shot worker of the previous design is not listed: the
# update waits for it through the drain (and ensure never starts one any more).
# Args: install_root.
# Test hooks: SOLAR_CLIENT_RUNNING_SERVICES_OVERRIDE ("gateway,host", or "none");
# SOLAR_CLIENT_PS_OUTPUT_FILE (file with `ps -axo command=` lines).
solar_client_running_services() {
  local install_root="${1:-${SOLAR_ROOT:-}}"
  local override="${SOLAR_CLIENT_RUNNING_SERVICES_OVERRIDE-__UNSET__}"
  if [[ "$override" != "__UNSET__" ]]; then
    [[ "$override" == "none" ]] || printf '%s\n' "$override" | tr ',' '\n' | sed '/^$/d'
    return 0
  fi
  [[ -n "$install_root" ]] || return 0
  local resolved commands root patterns
  resolved="$(_resolve_abs "$install_root" 2>/dev/null || echo "$install_root")"
  if [[ -n "${SOLAR_CLIENT_PS_OUTPUT_FILE:-}" ]]; then
    commands="$(cat "$SOLAR_CLIENT_PS_OUTPUT_FILE")"
  else
    commands="$(ps -axo command= 2>/dev/null || true)"
  fi
  # Match the install path as given and as resolved (it may be a symlink).
  patterns=()
  for root in "${install_root%/}" "${resolved%/}"; do
    patterns+=(-e "$root/core/skills/solar-gateway/scripts/run_http_webhook_bridge.py")
    patterns+=(-e "$root/core/skills/solar-gateway/scripts/run_websocket_bridge.py")
  done
  if grep -qF "${patterns[@]}" <<<"$commands"; then
    echo gateway
  fi
  if grep -qF -e "${install_root%/}/core/skills/solar-app/scripts/host_server.py" \
      -e "${resolved%/}/core/skills/solar-app/scripts/host_server.py" <<<"$commands"; then
    echo host
  fi
  # The resident async supervisor, identified by this install's script path in its command
  # line (the runtime and process identity it records belong to the supervisor itself).
  if grep -qF -e "${install_root%/}/core/skills/solar-async-tasks/scripts/supervisor.py" \
      -e "${resolved%/}/core/skills/solar-async-tasks/scripts/supervisor.py" <<<"$commands"; then
    echo async-supervisor
  fi
}

# solar_state.py of this install. Tests point SOLAR_CLIENT_STATE_PY at a temp copy.
solar_client_state_py() {
  local install_root="$1"
  printf '%s\n' "${SOLAR_CLIENT_STATE_PY:-${install_root}/core/skills/solar-state/scripts/solar_state.py}"
}

solar_client_settings_workspace_id() {
  local workspace="$1"
  local path
  path="$(solar_client_settings_path "$workspace")"
  [[ -f "$path" ]] || return 0
  solar_client_manifest_field "$path" workspace_id
}

# One key, merged into the existing settings file. Not part of the managed set.
solar_client_settings_set_workspace_id() {
  local workspace="$1"
  local workspace_id="$2"
  local write_path read_path
  write_path="$(solar_client_settings_write_path "$workspace")"
  read_path="$(solar_client_settings_path "$workspace")"
  mkdir -p "$workspace/.solar"
  python3 - <<'PY' "$write_path" "$read_path" "$workspace_id"
import json, os, sys, tempfile
write_path, read_path, workspace_id = sys.argv[1:4]
data = {}
if os.path.isfile(read_path):
    with open(read_path, encoding="utf-8") as fh:
        loaded = json.load(fh)
    if isinstance(loaded, dict):
        data = loaded
data["workspace_id"] = workspace_id
os.makedirs(os.path.dirname(write_path), exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=os.path.dirname(write_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, write_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PY
}

# Claim the runtime for this workspace. Persists a missing settings id after
# a claim that created one. A refused claim writes nothing in settings.
# Args: workspace [rebind true|false] [install_root]
solar_client_claim_workspace() {
  local workspace="$1"
  local rebind="${2:-false}"
  local install_root="${3:-}"
  local state_py settings_id claim_json returned_id
  if [[ -z "$install_root" ]]; then
    install_root="$(solar_client_install_root)"
  fi
  state_py="$(solar_client_state_py "$install_root")"
  settings_id="$(solar_client_settings_workspace_id "$workspace")"
  local -a args=(owner claim --workspace "$workspace")
  if [[ -n "$settings_id" ]]; then
    args+=(--id "$settings_id")
  fi
  if [[ "$rebind" == "true" || "$rebind" == "1" ]]; then
    args+=(--rebind)
  fi
  if ! claim_json="$(python3 "$state_py" "${args[@]}" 2>&1)"; then
    printf '%s\n' "$claim_json" >&2
    return 1
  fi
  returned_id="$(printf '%s' "$claim_json" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("workspace_id",""))')"
  if [[ -z "$settings_id" && -n "$returned_id" ]]; then
    solar_client_settings_set_workspace_id "$workspace" "$returned_id"
  fi
  printf '%s\n' "$claim_json"
}

# Global installs identify a cutover by the commit. Portable installs identify
# it by bundle_checksum. Empty means the shortcut must not apply.
solar_client_cutover_identity() {
  local workspace="$1"
  local install_root="$2"
  local settings source checksum commit
  settings="$(solar_client_settings_path "$workspace")"
  source="$(solar_client_manifest_core_source "$settings")"
  if [[ "$source" == "workspace-snapshot" ]]; then
    checksum="$(solar_client_manifest_field "$settings" bundle_checksum)"
    printf '%s\n' "$checksum"
    return 0
  fi
  local git_identity
  git_identity="$(solar_client_git_identity "$install_root")"
  read -r _ commit <<< "$git_identity"
  if [[ -z "$commit" || "$commit" == "unknown" ]]; then
    printf '\n'
    return 0
  fi
  printf '%s\n' "$commit"
}

# The marker lets a repeated update skip the stop/cutover/start. It counts only when it names
# this code identity AND the schema this code expects: a marker written by an earlier release
# (no schema number, or an older one) never lets the stop, the cutover and the start be skipped.
# Args: runtime identity [install_root]
solar_client_cutover_marker_matches() {
  local runtime="$1"
  local identity="$2"
  local install_root="${3:-${SOLAR_ROOT:-}}"
  local expected=""
  [[ -n "$identity" ]] || return 1
  [[ -f "$runtime/state-cutover.json" ]] || return 1
  [[ -n "$install_root" ]] && expected="$(solar_client_expected_schema "$install_root")"
  python3 - <<'PY' "$runtime/state-cutover.json" "$runtime/STATE_FORMAT" "$identity" "$expected"
import json, sys
marker, fmt_path, identity, expected = sys.argv[1:5]
try:
    data = json.load(open(marker, encoding="utf-8"))
    fmt = open(fmt_path, encoding="utf-8").read().strip()
except Exception:
    sys.exit(1)
if not isinstance(data, dict) or data.get("identity") != identity or fmt != "sqlite":
    sys.exit(1)
if expected and str(data.get("schema_version")) != expected:
    sys.exit(1)
sys.exit(0)
PY
}

# Args: runtime identity [install_root]. Records the code identity and the schema it runs on.
solar_client_write_cutover_marker() {
  local runtime="$1"
  local identity="$2"
  local install_root="${3:-${SOLAR_ROOT:-}}"
  local expected="" code_version=""
  [[ -n "$identity" ]] || return 0
  if [[ -n "$install_root" ]]; then
    expected="$(solar_client_expected_schema "$install_root")"
    local git_identity
    git_identity="$(solar_client_git_identity "$install_root")"
    read -r code_version _ <<< "$git_identity"
  fi
  python3 - <<'PY' "$runtime/state-cutover.json" "$identity" "$expected" "$code_version"
import json, os, sys
dest, identity, schema, code_version = sys.argv[1:5]
payload = {"identity": identity, "format": "sqlite"}
if schema:
    payload["schema_version"] = int(schema)
if code_version:
    payload["code_version"] = code_version
tmp = dest + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(payload, fh)
    fh.write("\n")
os.replace(tmp, dest)
PY
}

# The cutover script and solar-state must be present before anything stops.
# Hooks (SOLAR_CLIENT_CUTOVER_SCRIPT, SOLAR_CLIENT_STATE_PY) stand in for the
# install copies in tests. Without hooks, the skill directory itself must be
# complete. A miss returns before claim and before any stop.
solar_client_cutover_preflight() {
  local install_root="$1"
  local cutover_py state_py skill
  cutover_py="${SOLAR_CLIENT_CUTOVER_SCRIPT:-${install_root}/core/skills/solar-state/scripts/solar_state_cutover.py}"
  state_py="${SOLAR_CLIENT_STATE_PY:-${install_root}/core/skills/solar-state/scripts/solar_state.py}"
  if [[ ! -f "$cutover_py" || ! -f "$state_py" ]]; then
    echo "ERROR: solar-state is not complete in $install_root (cutover script or solar_state.py is missing). Services were not stopped." >&2
    return 1
  fi
  if [[ -z "${SOLAR_CLIENT_CUTOVER_SCRIPT:-}" && -z "${SOLAR_CLIENT_STATE_PY:-}" ]]; then
    skill="${install_root}/core/skills/solar-state"
    if [[ ! -f "$skill/SKILL.md" || ! -f "$skill/scripts/solar_state.py" || ! -f "$skill/scripts/solar_state_cutover.py" ]]; then
      echo "ERROR: solar-state is not complete in $install_root. Services were not stopped." >&2
      return 1
    fi
  fi
  return 0
}

# ---------------------------------------------------------------------------
# Staging: the target version is prepared and checked beside the live install, which stays
# exactly as it is. The update then runs from the staged copy (client_update_staged.sh), so
# the old updater never replaces code before services stop.
# ---------------------------------------------------------------------------

# A staged tree is usable only when its own updater, library and state helpers are there and
# parse. Args: stage_root (the directory that holds core/)
solar_client_validate_staged() {
  local stage_root="$1" file
  for file in core/skills/solar-client/scripts/client_update_staged.sh \
      core/skills/solar-client/scripts/client_lib.sh; do
    if [[ ! -f "$stage_root/$file" ]]; then
      echo "ERROR: the staged version has no $file: it cannot run the update sequence" >&2
      return 1
    fi
    if ! bash -n "$stage_root/$file" 2>/dev/null; then
      echo "ERROR: the staged $file does not parse" >&2
      return 1
    fi
  done
  solar_client_cutover_preflight "$stage_root"
}

# Write the hook that replaces the live code. It runs under the cutover's exclusive lock and
# touches nothing else. Args: hook_path install_root mode target commit stage_root
solar_client_write_apply_hook() {
  local hook="$1" install_root="$2" mode="$3" target="$4" commit="$5" stage_root="$6"
  {
    echo '#!/usr/bin/env bash'
    echo 'set -euo pipefail'
    printf 'INSTALL=%q\nTARGET=%q\nCOMMIT=%q\nSTAGE=%q\n' "$install_root" "$target" "$commit" "$stage_root"
    if [[ "$mode" == git ]]; then
      cat <<'HOOK'
if [[ "$(git -C "$INSTALL" rev-parse -q --verify "$TARGET^{commit}" 2>/dev/null || true)" == "$COMMIT" ]]; then
  git -C "$INSTALL" checkout --quiet "$TARGET"
else
  git -C "$INSTALL" checkout --quiet --detach "$COMMIT"
fi
if [[ "$(git -C "$INSTALL" rev-parse HEAD)" != "$COMMIT" ]]; then
  echo "ERROR: the install is not at the staged commit after the checkout" >&2
  exit 1
fi
HOOK
    else
      cat <<'HOOK'
mkdir -p "$INSTALL/core"
rsync -a --delete --exclude '.venv' --exclude '__pycache__' --exclude 'node_modules' \
  "$STAGE/core/" "$INSTALL/core/"
HOOK
    fi
  } >"$hook"
  chmod +x "$hook"
}

# Prepare the target beside the install. Prints the stage root (the directory that holds core/)
# and writes <staging>/apply-hook.sh. The live install's files are not changed (a git fetch
# only brings refs and objects). Args: install_root mode(git|bundle) target staging yes
#   bundle mode also: bundle_script from_dev(true|false)
solar_client_stage_update() {
  local install_root="$1" mode="$2" target="$3" staging="$4" yes="${5:-false}"
  local bundle_script="${6:-}" from_dev="${7:-true}" stage_root commit
  mkdir -p "$staging"
  if [[ "$mode" == git ]]; then
    if ! git -C "$install_root" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      echo "ERROR: SOLAR_ROOT is not a git repository: $install_root" >&2
      return 1
    fi
    if ! solar_client_git_clean "$install_root"; then
      echo "WARN: SOLAR_ROOT has uncommitted changes" >&2
      if [[ "$yes" != true ]]; then
        echo "ERROR: re-run with --yes to update anyway" >&2
        return 1
      fi
    fi
    if [[ -z "$target" ]]; then
      echo "ERROR: git update requires an explicit ref (stable release or --ref)" >&2
      return 1
    fi
    solar_client_git_fetch "$install_root" >&2
    if ! commit="$(git -C "$install_root" rev-parse "$target^{commit}" 2>/dev/null)"; then
      echo "ERROR: tag/ref not found after fetch: $target" >&2
      return 1
    fi
    stage_root="$staging/tree"
    rm -rf "$stage_root"
    git clone --quiet --shared --no-checkout "$install_root" "$stage_root" >&2
    git -C "$stage_root" checkout --quiet --detach "$commit" >&2
  else
    if [[ ! -f "$bundle_script" ]]; then
      echo "ERROR: bundle script not found: $bundle_script" >&2
      return 1
    fi
    stage_root="$staging/bundle"
    rm -rf "$stage_root"
    local -a bundle_args=(--output "$stage_root" --force)
    if [[ "$from_dev" == true && -z "$target" ]]; then
      bundle_args+=(--from-dev)
    else
      bundle_args+=(--from-tag "$target")
    fi
    bash "$bundle_script" "${bundle_args[@]}" >&2
    commit=""
  fi
  solar_client_validate_staged "$stage_root" || return 1
  solar_client_write_apply_hook "$staging/apply-hook.sh" "$install_root" "$mode" "$target" "$commit" "$stage_root"
  printf '%s\n' "$stage_root"
}

# ---------------------------------------------------------------------------
# Maintenance barrier and update events.
#
# An update holds <runtime>/maintenance.json from before anything stops until the new code,
# the new schema and the services it restarted are verified. It lives outside the schema and
# under the control of the client: every claim of solar-state, and every launcher, refuses to
# start work while it exists. It records the phase, the versions and the services that were
# running, so a crashed update can be resumed (`solar client update --resume`). It is never
# released by age: only the operation that took it, or a person resuming it, releases it.
# ---------------------------------------------------------------------------

solar_client_maintenance_file() {
  printf '%s/maintenance.json\n' "$(solar_runtime_root)"
}

solar_client_update_events_file() {
  printf '%s\n' "${SOLAR_CLIENT_UPDATE_EVENTS_FILE:-$(solar_runtime_root)/update-events.jsonl}"
}

# One line of JSON per phase, in the order they happened. Args: event [key=value ...]
solar_client_update_event() {
  local events
  events="$(solar_client_update_events_file)"
  python3 - "$events" "$@" <<'PY'
import json, os, sys, time
path, event, *pairs = sys.argv[1:]
row = {"event": event, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "pid": os.getppid()}
for pair in pairs:
    key, _, value = pair.partition("=")
    row[key] = value
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(row, sort_keys=True) + "\n")
PY
}

# Take the barrier. Fails (3) when one is already held: an unfinished update is resumed or
# diagnosed, never overwritten.
# Args: operation install_root from_identity to_identity services launchagent_loaded staging apply_hook
solar_client_maintenance_begin() {
  python3 - "$(solar_client_maintenance_file)" "$$" "$@" <<'PY'
import json, os, sys, time
path, pid, op, install, frm, to, services, loaded, staging, hook = sys.argv[1:11]
payload = {"operation": op, "install_root": install, "phase": "maintenance", "from": frm, "to": to,
           "services": [s for s in services.split(",") if s], "launchagent_loaded": loaded == "true",
           "staging": staging, "apply_hook": hook, "updater_pid": int(pid),
           "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
os.makedirs(os.path.dirname(path), exist_ok=True)
try:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
except FileExistsError:
    sys.exit(3)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, sort_keys=True)
    fh.write("\n")
PY
}

# Record how far the operation got. Atomic replace; the barrier stays held.
solar_client_maintenance_phase() {
  python3 - "$(solar_client_maintenance_file)" "$1" <<'PY'
import json, os, sys
path, phase = sys.argv[1:3]
with open(path, encoding="utf-8") as fh:
    data = json.load(fh)
data["phase"] = phase
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(data, fh, sort_keys=True)
    fh.write("\n")
os.replace(tmp, path)
PY
}

# One field of the barrier ("services" joined with commas). Empty when there is none.
solar_client_maintenance_field() {
  python3 - "$(solar_client_maintenance_file)" "$1" <<'PY'
import json, sys
path, field = sys.argv[1:3]
try:
    value = json.load(open(path, encoding="utf-8")).get(field, "")
except Exception:
    value = ""
if isinstance(value, list):
    value = ",".join(str(v) for v in value)
elif isinstance(value, bool):
    value = "true" if value else "false"
print(value)
PY
}

solar_client_maintenance_held() {
  [[ -e "$(solar_client_maintenance_file)" ]]
}

# Release only a barrier this operation took. Args: operation
solar_client_maintenance_release() {
  local file
  file="$(solar_client_maintenance_file)"
  [[ -e "$file" ]] || return 0
  if [[ "$(solar_client_maintenance_field operation)" != "$1" ]]; then
    echo "ERROR: the maintenance barrier belongs to another operation; not releasing it" >&2
    return 1
  fi
  rm -f "$file"
}

# What the barrier says, for a person. Reads only.
solar_client_maintenance_report() {
  solar_client_maintenance_held || return 0
  local file
  file="$(solar_client_maintenance_file)"
  python3 - "$file" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("expected a maintenance object")
except (OSError, ValueError):
    print("Update in progress: the maintenance barrier is unreadable; do not delete it, ask for help")
    raise SystemExit(0)
print(f"Update in progress: phase={data.get('phase')} from={data.get('from')} to={data.get('to')} "
      f"since {data.get('started_at')}")
print("  Claims and launchers are refused until it finishes. Run: solar client update --resume")
PY
  local phase snapshot install_root
  phase="$(solar_client_maintenance_field phase)" || return 0
  if [[ "$phase" == maintenance || "$phase" == ticks-paused ]]; then
    snapshot="$(solar_client_running_snapshot)" || return 0
    if [[ -n "$snapshot" ]]; then
      install_root="$(solar_client_maintenance_field install_root)"
      solar_client_describe_running "${1:-$SOLAR_ROOT}" "$snapshot" "$install_root" false
    fi
  fi
}

# ---------------------------------------------------------------------------
# Draining the async-tasks side before anything is replaced.
# ---------------------------------------------------------------------------

# True (0) while anything of this install's async-tasks (a worker, an executor, the resident
# supervisor) or a tick of the orchestrator is running. Prints what it saw.
# Hooks: SOLAR_CLIENT_ASYNC_BUSY_COMMAND (exit 0 = busy), SOLAR_CLIENT_PS_OUTPUT_FILE.
solar_client_async_busy() {
  local install_root="$1"
  if [[ -n "${SOLAR_CLIENT_ASYNC_BUSY_COMMAND:-}" ]]; then
    bash -c "$SOLAR_CLIENT_ASYNC_BUSY_COMMAND" && { echo "simulated async activity"; return 0; }
    return 1
  fi
  local resolved commands root found=""
  resolved="$(_resolve_abs "$install_root" 2>/dev/null || echo "$install_root")"
  if [[ -n "${SOLAR_CLIENT_PS_OUTPUT_FILE:-}" ]]; then
    commands="$(cat "$SOLAR_CLIENT_PS_OUTPUT_FILE")"
  elif [[ -n "${SOLAR_CLIENT_RUNNING_SERVICES_OVERRIDE-}" ]]; then
    return 1      # services are simulated and no process table was given: nothing to look at
  else
    commands="$(ps -axo pid=,command= 2>/dev/null || true)"
  fi
  for root in "${install_root%/}" "${resolved%/}"; do
    found+="$(grep -F -e "$root/core/skills/solar-async-tasks/scripts/" \
      -e "$root/core/skills/solar-system/scripts/run_orchestrator.sh" <<<"$commands" || true)"
  done
  [[ -n "$found" ]] || return 1
  printf '%s\n' "$found" | head -5
  return 0
}

# What a drain that ran out of time was still waiting for: one line per execution (task, title,
# provider, how long it has been running) and the exact command that cancels it. Reads the JSON
# stop_supervisor.sh printed; the title comes from solar-state. Says nothing when it cannot tell.
# At most five executions are listed, each title cleaned and cut to 80 characters.
# Args: install_root stop_output [cancellation_install_root] [lookup_titles]
solar_client_describe_running() {
  local install_root="$1" stop_output="$2" state_py="" cancel_py runtime
  # The task-field CLI may take a backup. Read-only reports use the supervisor snapshot alone.
  if [[ "${4:-true}" == true ]]; then
    state_py="$(solar_client_state_py "$install_root")"
  fi
  cancel_py="${3:-$install_root}/core/skills/solar-async-tasks/scripts/task_cancel.py"
  runtime="$(solar_runtime_root)" || return 0
  python3 - "$state_py" "$cancel_py" "$stop_output" "$runtime" "${SOLAR_WORKSPACE:-}" <<'PY' || true
import json, shlex, subprocess, sys
from datetime import datetime, timezone

MAX_SHOWN = 5          # more than this and the message would take longer to build than to read
TITLE_LIMIT = 80

state_py, cancel_py, output, runtime, workspace = sys.argv[1:]
try:
    # stop_supervisor.sh puts its JSON object on the last line.
    children = json.loads(output.strip().splitlines()[-1]).get("children") or []
except (ValueError, IndexError, AttributeError):
    children = []
children = [c for c in children if isinstance(c, dict) and c.get("task_id")]
for child in children[:MAX_SHOWN]:
    task_id = child["task_id"]
    title = ""
    if state_py:
        try:
            done = subprocess.run([sys.executable, "-B", state_py, "task", "field", task_id, "title"],
                                  capture_output=True, text=True, timeout=5)
            # solar_state.py prints indented JSON over several lines: read the whole output.
            title = (json.loads(done.stdout).get("value") or "") if done.returncode == 0 else ""
        except (ValueError, AttributeError, OSError, subprocess.SubprocessError):
            pass
    title = "".join(ch if ch.isprintable() else " " for ch in str(title)).strip()
    if len(title) > TITLE_LIMIT:
        title = title[:TITLE_LIMIT - 1] + "…"
    age = ""
    try:
        since = datetime.strptime(child["since"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        seconds = max(0, int((datetime.now(timezone.utc) - since).total_seconds()))
        age = f"running {seconds // 60} min {seconds % 60} s"
    except (KeyError, TypeError, ValueError):
        pass
    bits = [task_id, title, child.get("provider") or "", age]
    print("  ! " + " · ".join(bit for bit in bits if bit))
    command = ["env", f"SOLAR_RUNTIME_ROOT={runtime}"]
    if workspace:
        command.append(f"SOLAR_WORKSPACE={workspace}")
    command.extend(["python3", cancel_py, "-", task_id])
    print(f"  ! request cancellation with: {shlex.join(command)}")
if len(children) > MAX_SHOWN:
    print(f"  ! ... and {len(children) - MAX_SHOWN} more")
PY
}

# Read a supervisor snapshot for display. The drain still verifies the owner and waits under
# the maintenance barrier, since the set of running tasks can change after this read.
solar_client_running_snapshot() {
  local runtime
  runtime="$(solar_runtime_root)" || return 0
  # A status or --check call must not write bytecode into the installation.
  python3 -B - "$runtime" "${SOLAR_WORKSPACE:-}" "$_CLIENT_LIB_SCRIPT_DIR/../../solar-async-tasks/scripts" <<'PY'
import json
import sys
from pathlib import Path

runtime, workspace, scripts = sys.argv[1:]
sys.path.insert(0, scripts)
import supervisor_lib

ctx = supervisor_lib.Context(Path(runtime))
recorded = supervisor_lib.read_json(ctx.identity_file)
if (isinstance(recorded, dict) and recorded.get("state") in ("ready", "draining")
        and recorded.get("workspace") == workspace and recorded.get("runtime") == runtime
        and recorded.get("children")
        and supervisor_lib.matches(recorded.get("pid"), recorded.get("started"))[0] == "alive"):
    print(json.dumps({"children": recorded["children"]}))
PY
}

# The installed updater can still own the output filter. Use its existing visible prefix.
solar_client_warn_running() {
  local snapshot timeout="${SOLAR_CLIENT_DRAIN_TIMEOUT:-0}"
  snapshot="$(solar_client_running_snapshot)" || return 0
  if [[ -n "$snapshot" ]]; then
    if [[ "$timeout" =~ ^[0-9]*[1-9][0-9]*$ ]]; then
      echo "  ! Waiting for active tasks to finish (configured limit: ${timeout}s)."
    else
      echo "  ! Waiting for active tasks to finish."
    fi
    solar_client_describe_running "$1" "$snapshot"
  fi
}

# The one-shot worker has no drain request: the ticks are already paused, so it is waited for.
# The resident supervisor is asked to drain through the stop script shipped with this updater,
# not the one in the live install, which may predate the no-deadline contract. The default wait
# has no deadline; SOLAR_CLIENT_DRAIN_TIMEOUT opts into a bounded wait. No task is killed.
# With an older helper, only the subsequent process polling loop can announce an unbounded wait.
# Args: install_root [timeout_seconds]
solar_client_drain_async() {
  local install_root="$1"
  local timeout="${2:-${SOLAR_CLIENT_DRAIN_TIMEOUT:-0}}"
  local stop_script service seen_supervisor=false waited=0 drain_notice=""
  local updater_stop_script="${_CLIENT_LIB_SCRIPT_DIR}/../../solar-async-tasks/scripts/stop_supervisor.sh"
  if [[ ! "$timeout" =~ ^[0-9]+$ ]]; then
    echo "ERROR: the async drain timeout must be a non-negative whole number of seconds (got: $timeout)." >&2
    return 1
  fi
  if [[ -n "${SOLAR_CLIENT_SUPERVISOR_STOP_SCRIPT:-}" ]]; then
    stop_script="$SOLAR_CLIENT_SUPERVISOR_STOP_SCRIPT"
  elif [[ -f "$updater_stop_script" ]]; then
    stop_script="$updater_stop_script"
  else
    stop_script="${install_root}/core/skills/solar-async-tasks/scripts/stop_supervisor.sh"
  fi
  while IFS= read -r service; do
    [[ "$service" == "async-supervisor" ]] && seen_supervisor=true
  done < <(solar_client_running_services "$install_root")
  solar_client_update_event drain-start "timeout=$timeout" "supervisor=$seen_supervisor"
  if [[ "$timeout" == "0" ]]; then
    drain_notice="Drain: waiting for active executions to finish without a deadline. Press Ctrl-C to pause, cancel the task, then run: solar client update --resume. Set SOLAR_CLIENT_DRAIN_TIMEOUT=<whole seconds> to cap the wait."
  fi
  if [[ "$seen_supervisor" == true ]]; then
    if [[ ! -f "$stop_script" ]]; then
      echo "ERROR: the async supervisor is running and this install has no way to drain it ($stop_script). Nothing was changed." >&2
      solar_client_update_event drain-refused "reason=no_supervisor_stop"
      return 1
    fi
    echo "Drain: asking the async supervisor to finish its executions"
    # Keep the final JSON for diagnostics. The helper streams the wait notice on stderr
    # when it sees executions, including ones published after the initial snapshot.
    local stop_code=0 stop_out="" stop_reason=""
    local -a stop_args=(--drain --timeout "$timeout")
    # Only helpers that declare the option receive it. Installed and overridden
    # helpers may predate it, so keep their original arguments.
    if [[ -n "$drain_notice" ]] && grep -Fxq -- '# Supports --wait-notice' "$stop_script"; then
      stop_args+=(--wait-notice "$drain_notice")
    fi
    stop_out="$(bash "$stop_script" "${stop_args[@]}")" || stop_code=$?
    [[ -n "$stop_out" ]] && printf '%s\n' "$stop_out"
    # If the supervisor announced the wait, do not repeat it for remaining legacy work.
    if [[ "$stop_code" -eq 0 && -n "$drain_notice" && -n "$stop_out" ]] &&
        printf '%s\n' "$stop_out" | python3 -c 'import json, sys; sys.exit(json.loads(sys.stdin.read().splitlines()[-1]).get("wait_notice_shown") is not True)' 2>/dev/null; then
      drain_notice=""
    fi
    if [[ "$stop_code" -ne 0 ]]; then
      stop_reason="$(printf '%s\n' "$stop_out" | python3 -c 'import json, sys; print(json.loads(sys.stdin.read().splitlines()[-1]).get("reason", ""))' 2>/dev/null || true)"
      # stop_supervisor.sh: 1 = still draining at the deadline.
      # 2 = owner cannot be identified or a live candidate did not publish its identity in time
      #     (candidate_start_timeout).
      # 3 = it left but executions with an uncertain owner or a failed cleanup remain blocked.
      # Each needs something different from the person, and none of them replaced anything.
      case "$stop_code" in
        1) echo "ERROR: the async supervisor did not drain: it was still collecting its executions after ${timeout}s. Nothing was replaced and nothing was killed; the maintenance barrier stays. Let them finish (or cancel them) and run: solar client update --resume" >&2
           solar_client_describe_running "$install_root" "$stop_out" >&2
           solar_client_update_event drain-timeout "reason=supervisor" "code=$stop_code" ;;
        2)
           if [[ "$stop_reason" == "candidate_start_timeout" ]]; then
             echo "ERROR: the async supervisor candidate stayed alive without publishing its identity. Nothing was replaced; the maintenance barrier stays. Check the candidate with: bash $(dirname "$stop_script")/check_async_tasks.sh, resolve its process, then run: solar client update --resume" >&2
             solar_client_update_event drain-refused "reason=candidate_start_timeout" "code=$stop_code"
           else
             echo "ERROR: the async supervisor's process could not be identified (the process table did not answer), so it was not asked to stop. Nothing was replaced; the maintenance barrier stays. Check the process table (ps) and the supervisor's identity with: bash $(dirname "$stop_script")/check_async_tasks.sh, then run: solar client update --resume" >&2
             solar_client_update_event drain-refused "reason=${stop_reason:-supervisor_unidentified}" "code=$stop_code"
           fi ;;
        3) echo "ERROR: the async supervisor stopped, but executions with an uncertain owner or a failed cleanup remain blocked (listed above). Nothing was replaced; the maintenance barrier stays. Resolve them (confirm their processes are gone, or fail/cancel the tasks) and run: solar client update --resume" >&2
           solar_client_update_event drain-blocked "reason=blocked_executions" "code=$stop_code" ;;
        *) echo "ERROR: stop_supervisor.sh failed (exit $stop_code). Nothing was replaced; the maintenance barrier stays." >&2
           solar_client_update_event drain-timeout "reason=supervisor" "code=$stop_code" ;;
      esac
      return 1
    fi
  fi
  local started=$SECONDS
  while solar_client_async_busy "$install_root" >/dev/null; do
    if [[ -n "$drain_notice" ]]; then
      printf '%s\n' "$drain_notice"
      drain_notice=""
    fi
    waited=$((SECONDS - started))
    if [[ "$timeout" -gt 0 && "$waited" -ge "$timeout" ]]; then
      echo "ERROR: async-tasks were still running after ${timeout}s:" >&2
      solar_client_async_busy "$install_root" | sed 's/^/  /' >&2 || true
      echo "Nothing was replaced and no work was stopped. The maintenance barrier stays; finish or cancel the work and run: solar client update --resume" >&2
      solar_client_update_event drain-timeout "reason=executions" "waited=$waited"
      return 1
    fi
    sleep "${SOLAR_CLIENT_DRAIN_POLL:-1}"
  done
  waited=$((SECONDS - started))
  solar_client_update_event drain-done "waited=$waited"
  return 0
}

# ---------------------------------------------------------------------------
# Verification after the new code and schema are in place.
# ---------------------------------------------------------------------------

# The schema number the code of this install expects (empty when it cannot be read).
solar_client_expected_schema() {
  local state_py
  state_py="$(solar_client_state_py "$1")"
  [[ -f "$state_py" ]] || return 0
  python3 - "$state_py" <<'PY' 2>/dev/null || true
import importlib.util, sys
spec = importlib.util.spec_from_file_location("solar_state_probe", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules["solar_state_probe"] = module
spec.loader.exec_module(module)
print(module.SCHEMA_VERSION)
PY
}

# Code identity and schema, before anything is started or the barrier lifted. A runtime with
# no state base has nothing to verify. Hook: SOLAR_CLIENT_READINESS_COMMAND (exit 0 = ready).
# Args: install_root expected_identity("version commit" or empty)
solar_client_update_readiness() {
  local install_root="$1" expected="${2:-}" runtime state_py status
  if [[ -n "${SOLAR_CLIENT_READINESS_COMMAND:-}" ]]; then
    bash -c "$SOLAR_CLIENT_READINESS_COMMAND"
    return $?
  fi
  if [[ -n "$expected" ]]; then
    local current
    local git_identity
    git_identity="$(solar_client_git_identity "$install_root")"
    read -r current_ver current_commit <<< "$git_identity"
    current="$current_ver $current_commit"
    if [[ "$current_commit" != unknown && "$current" != "$expected" ]]; then
      echo "ERROR: the installed code is '$current', the update expected '$expected'" >&2
      return 1
    fi
  fi
  runtime="$(solar_runtime_root)"
  [[ -f "$runtime/state.sqlite" ]] || return 0
  state_py="$(solar_client_state_py "$install_root")"
  status="$(python3 "$state_py" --root "$runtime" status 2>&1)" || {
    echo "ERROR: the state is not ready: $status" >&2
    return 1
  }
  if ! python3 -c 'import json,sys
info = json.loads(sys.argv[1])
raise SystemExit(0 if info.get("ready") and info.get("schema") == info.get("expected_schema") else 1)' "$status"; then
    echo "ERROR: the state is not ready for this code: $status" >&2
    return 1
  fi
  return 0
}

# One process drives an update at a time. The barrier says WHAT is in progress and survives a
# crash; this lock says that a process is driving it NOW, for the whole sequence, so a
# `--resume` (or a second update, or a sync) cannot run next to the original. The lock names the
# process and its start time; a lock whose process is gone is taken over, a lock whose owner
# cannot be verified (now, or when it was written) is respected. Exit 3: another process holds it.
solar_client_operation_lock_file() {
  printf '%s/maintenance.lock\n' "$(solar_runtime_root)"
}

solar_client_operation_lock_acquire() {
  python3 - "$(solar_client_operation_lock_file)" "$$" <<'PY'
import json, os, subprocess, sys

path, pid = sys.argv[1], int(sys.argv[2])


def start_of(number):
    """Start time as ps prints it; None when the process is not running; '?' when unknown."""
    try:
        done = subprocess.run(["ps", "-o", "lstart=", "-p", str(number)], capture_output=True,
                              text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "?"
    if done.stdout.strip():
        return done.stdout.strip()
    return None if done.returncode == 1 and not done.stderr.strip() else "?"


def create():
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"pid": pid, "start": start_of(pid)}, fh)
        fh.write("\n")


os.makedirs(os.path.dirname(path), exist_ok=True)
try:
    create()
    sys.exit(0)
except FileExistsError:
    pass
try:
    text = open(path, encoding="utf-8").read()
    owner = json.loads(text)
    owner_pid = int(owner["pid"])
except (OSError, ValueError, KeyError, TypeError):
    print("the operation lock is unreadable", file=sys.stderr)
    sys.exit(3)
alive = start_of(owner_pid)
recorded = owner.get("start")
# A recorded start that is unknown ("?") proves nothing about who the pid is now: while any
# process holds that pid the lock is respected. Only a known, different start (pid reuse) or a
# pid nobody runs lets it go.
if alive == "?" or (alive is not None and (recorded in (None, "?") or alive == recorded)):
    print(f"pid {owner_pid}", file=sys.stderr)
    sys.exit(3)
# The owner is gone (or the pid belongs to another process now): take the lock over. One taker
# at a time: the operating system's file lock on the guard file, held until this process ends. A
# taker that dies releases it by itself, so no guard is ever left behind, and nobody removes a
# guard another taker holds (the guard file is never deleted). The lock is replaced only if it is
# still the one that was judged stale.
import fcntl
guard = path + ".takeover"
guard_fd = os.open(guard, os.O_RDWR | os.O_CREAT, 0o644)
try:
    fcntl.flock(guard_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    print("another process is taking the lock over", file=sys.stderr)
    sys.exit(3)
try:
    if open(path, encoding="utf-8").read() != text:
        sys.exit(3)
    os.unlink(path)
    create()
except (FileExistsError, FileNotFoundError, OSError):
    sys.exit(3)
PY
}

# Release the lock only when this shell owns it.
solar_client_operation_lock_release() {
  python3 - "$(solar_client_operation_lock_file)" "$$" <<'PY'
import json, os, sys
path, pid = sys.argv[1], int(sys.argv[2])
try:
    if json.load(open(path, encoding="utf-8")).get("pid") == pid:
        os.unlink(path)
except (OSError, ValueError, AttributeError):
    pass
PY
}

solar_client_state_cutover() {
  local rc held
  if ! held="$(solar_client_operation_lock_acquire 2>&1)"; then
    echo "ERROR: another update process is driving the runtime (${held:-unknown}). Nothing was changed;" >&2
    echo "       wait for it to end, or run: solar client update --resume once it has stopped." >&2
    return 1
  fi
  _solar_client_state_cutover_locked "$@"
  rc=$?
  solar_client_operation_lock_release
  return "$rc"
}

# Stop what Solar starts, migrate the runtime, then start what was running, all under a
# maintenance barrier. Order: barrier, ticks paused, drain, services stopped, cutover (which
# applies the code first when an apply hook is given), services started, readiness, ticks
# resumed, barrier released. A failure keeps the services stopped and the barrier held.
# restart_mode "never" migrates and leaves everything stopped, the barrier held, until
# `solar client update --resume`. Args: install_root [restart_mode] [apply_hook] [resume]
# (Called through solar_client_state_cutover, which holds the operation lock.)
# Test hooks: SOLAR_CLIENT_CUTOVER_SCRIPT, SOLAR_CLIENT_CUTOVER_ROOT,
# SOLAR_CLIENT_GATEWAY_STOP_SCRIPT, SOLAR_CLIENT_LAUNCHCTL, SOLAR_CLIENT_DRAIN_TIMEOUT,
# SOLAR_CLIENT_ASYNC_BUSY_COMMAND, SOLAR_CLIENT_READINESS_COMMAND and the restart hooks.
_solar_client_state_cutover_locked() {
  local install_root="$1"
  local restart_mode="${2:-auto}"
  local apply_hook="${3:-}"
  local resume="${4:-}"
  local state_skill="solar-state"
  local cutover_py gateway_stop stop_script start_script setup_script
  local services=" " service failed=0 launchagent_was_loaded=false
  local launchagent_label plist operation phase
  cutover_py="${SOLAR_CLIENT_CUTOVER_SCRIPT:-${install_root}/core/skills/${state_skill}/scripts/solar_state_cutover.py}"
  gateway_stop="${SOLAR_CLIENT_GATEWAY_STOP_SCRIPT:-${install_root}/core/skills/solar-gateway/scripts/stop_transport_gateway.sh}"
  stop_script="${SOLAR_CLIENT_HOST_STOP_SCRIPT:-${install_root}/core/skills/solar-app/scripts/stop_host.sh}"
  start_script="${SOLAR_CLIENT_HOST_START_SCRIPT:-${install_root}/core/skills/solar-app/scripts/start_host.sh}"
  setup_script="${SOLAR_CLIENT_GATEWAY_SETUP_SCRIPT:-${install_root}/core/skills/solar-gateway/scripts/setup_transport_gateway.sh}"
  launchagent_label="${SOLAR_SYSTEM_LAUNCHD_LABEL:-com.solar.system}"
  local workspace runtime identity
  workspace="${SOLAR_WORKSPACE:-}"
  if [[ -z "$workspace" ]]; then
    echo "ERROR: SOLAR_WORKSPACE is not set; refusing state cutover" >&2
    return 1
  fi
  if ! solar_client_cutover_preflight "$install_root"; then
    return 1
  fi
  if ! solar_client_claim_workspace "$workspace" false "$install_root" >/dev/null; then
    echo "ERROR: workspace claim refused. Services were not stopped." >&2
    return 1
  fi
  runtime="$(solar_runtime_root)"
  identity="$(solar_client_cutover_identity "$workspace" "$install_root")"
  # The helper of the version being installed runs the cutover, from the staged copy, while the
  # live code is still the old one. Once the code is replaced the live one is the same helper.
  if [[ -z "${SOLAR_CLIENT_CUTOVER_SCRIPT:-}" && -n "${SOLAR_CLIENT_UPDATE_STAGING:-}" \
      && -f "${SOLAR_CLIENT_UPDATE_STAGING}/core/skills/${state_skill}/scripts/solar_state_cutover.py" ]]; then
    cutover_py="${SOLAR_CLIENT_UPDATE_STAGING}/core/skills/${state_skill}/scripts/solar_state_cutover.py"
  fi
  if [[ -z "$apply_hook" && -z "$resume" ]] && solar_client_cutover_marker_matches "$runtime" "$identity" "$install_root"; then
    echo "State: cutover already applied for this install; not stopping services"
    return 0
  fi

  local git_identity
  git_identity="$(solar_client_git_identity "$install_root")"
  read -r target_ver target_commit <<< "$git_identity"
  operation="update-$$-$(date +%s)"
  if [[ -n "$resume" ]]; then
    if ! solar_client_maintenance_held; then
      echo "State: no update is in progress; nothing to resume"
      return 0
    fi
    operation="$(solar_client_maintenance_field operation)"
    phase="$(solar_client_maintenance_field phase)"
    while IFS= read -r service; do
      [[ -n "$service" ]] && services+="$service "
    done < <(solar_client_maintenance_field services | tr ',' '\n')
    [[ "$(solar_client_maintenance_field launchagent_loaded)" == true ]] && launchagent_was_loaded=true
    [[ -n "$apply_hook" ]] || apply_hook="$(solar_client_maintenance_field apply_hook)"
    echo "State: resuming update $operation at phase $phase"
    solar_client_update_event resume "phase=$phase" "operation=$operation"
  else
    while IFS= read -r service; do
      [[ -n "$service" ]] && services+="$service "
    done < <(solar_client_running_services "$install_root")
    if [[ "$(uname -s)" == "Darwin" || -n "${SOLAR_CLIENT_LAUNCHCTL:-}" ]]; then
      if [[ -n "${SOLAR_CLIENT_LAUNCHCTL:-}" ]]; then
        bash "$SOLAR_CLIENT_LAUNCHCTL" print "gui/${UID}/${launchagent_label}" >/dev/null 2>&1 && launchagent_was_loaded=true
      elif launchctl print "gui/${UID}/${launchagent_label}" >/dev/null 2>&1; then
        launchagent_was_loaded=true
      fi
    fi
    if [[ " $services" == *" async-supervisor "* ]]; then
      solar_client_warn_running "$install_root"
    fi
    local from_ver from_commit staging
    git_identity="$(solar_client_git_identity "$install_root")"
    read -r from_ver from_commit <<< "$git_identity"
    staging="${SOLAR_CLIENT_UPDATE_STAGING:-}"
    if ! solar_client_maintenance_begin "$operation" "$install_root" "$from_ver $from_commit" \
        "${SOLAR_CLIENT_UPDATE_TARGET_IDENTITY:-$target_ver $target_commit}" \
        "$(printf '%s' "$services" | xargs | tr ' ' ',')" "$launchagent_was_loaded" "$staging" "$apply_hook"; then
      echo "ERROR: another update holds the maintenance barrier." >&2
      solar_client_maintenance_report >&2 || true
      echo "Nothing was stopped. Resume it with: solar client update --resume" >&2
      return 1
    fi
    echo "State: maintenance barrier taken; claims and launchers are refused until the update ends"
    solar_client_update_event maintenance "operation=$operation" "services=${services# }"
    phase=maintenance
  fi

  # Each step is skipped on a resume that already got past it.
  if [[ "$phase" == maintenance ]]; then
    if [[ "$launchagent_was_loaded" == true ]]; then
      echo "State: pausing LaunchAgent ${launchagent_label}"
      if [[ -n "${SOLAR_CLIENT_LAUNCHCTL:-}" ]]; then
        bash "$SOLAR_CLIENT_LAUNCHCTL" bootout "gui/${UID}/${launchagent_label}" >/dev/null 2>&1 || true
      else
        launchctl bootout "gui/${UID}/${launchagent_label}" >/dev/null 2>&1 || true
      fi
    fi
    solar_client_update_event ticks-paused
    solar_client_maintenance_phase ticks-paused
    phase=ticks-paused
  fi
  if [[ "$phase" == ticks-paused ]]; then
    if [[ -n "$resume" && " $services" == *" async-supervisor "* ]]; then
      solar_client_warn_running "$install_root"
    fi
    if ! solar_client_drain_async "$install_root"; then
      echo "ERROR: the async work did not drain. Nothing was replaced." >&2
      return 1
    fi
    solar_client_maintenance_phase drained
    phase=drained
  fi
  if [[ "$phase" == drained ]]; then
    if [[ "$services" == *" host "* && -f "$stop_script" ]]; then
      echo "State: stopping console"
      bash "$stop_script" || true
    fi
    if [[ "$services" == *" gateway "* && -f "$gateway_stop" ]]; then
      echo "State: stopping transport gateway"
      bash "$gateway_stop" || true
    fi
    solar_client_update_event services-stopped
    solar_client_maintenance_phase stopped
    phase=stopped
  fi

  if [[ "$phase" == stopped || "$phase" == cutover-started ]]; then
    echo "State: migrating the runtime"
    solar_client_maintenance_phase cutover-started
    local -a cutover_args=(migrate)
    if [[ -n "${SOLAR_CLIENT_CUTOVER_ROOT:-}" ]]; then
      cutover_args+=(--root "$SOLAR_CLIENT_CUTOVER_ROOT")
    fi
    cutover_args+=(--events-file "$(solar_client_update_events_file)")
    [[ -n "$apply_hook" ]] && cutover_args+=(--apply-hook "$apply_hook")
    # The helper runs from the staged copy: tell it which install's processes it must wait for.
    if ! SOLAR_STATE_ALLOW_CUTOVER=1 SOLAR_CUTOVER_INSTALL_ROOTS="$install_root" python3 "$cutover_py" "${cutover_args[@]}"; then
      echo "ERROR: state migration failed. Stopped services were not started; the maintenance barrier stays." >&2
      echo "       Evidence: $(solar_client_update_events_file). Backups: $runtime/state-backups/" >&2
      solar_client_update_event cutover-failed
      return 1
    fi
    solar_client_update_event cutover-done
    solar_client_maintenance_phase cutover-done
    phase=cutover-done
  fi

  if [[ "$restart_mode" == "never" ]]; then
    echo "State: migrated. Services and ticks left stopped (--no-restart); the maintenance barrier stays."
    echo "       Start them with: solar client update --resume"
    solar_client_maintenance_phase held-no-restart
    solar_client_update_event held-no-restart
    solar_client_write_cutover_marker "$runtime" "$(solar_client_cutover_identity "$workspace" "$install_root")" "$install_root"
    return 0
  fi

  solar_client_maintenance_phase restarting
  solar_client_update_event restart-start
  # Services first; the ticks come back only after the code and schema were verified.
  if [[ "$services" == *" gateway "* && -f "$setup_script" ]]; then
    echo "State: starting transport gateway"
    bash "$setup_script" --restart || failed=1
  fi
  if [[ "$services" == *" host "* && -f "$start_script" ]]; then
    echo "State: starting console"
    bash "$start_script" || failed=1
  fi
  if [[ "$services" == *" async-supervisor "* ]]; then
    echo "State: the async supervisor is started again by the next tick (ensure), after the release"
  fi
  if [[ "$failed" -eq 0 ]]; then
    solar_client_update_event readiness-check
    if solar_client_update_readiness "$install_root" "${SOLAR_CLIENT_UPDATE_TARGET_IDENTITY:-$(solar_client_maintenance_field to)}"; then
      solar_client_update_event readiness-ok
    else
      failed=1
      solar_client_update_event readiness-failed
    fi
  fi
  if [[ "$failed" -ne 0 ]]; then
    solar_client_maintenance_phase restart-failed
    echo "ERROR: restart or readiness failed. The ticks stay paused and the maintenance barrier stays." >&2
    return 1
  fi
  if [[ "$launchagent_was_loaded" == true ]]; then
    plist="${HOME}/Library/LaunchAgents/${launchagent_label}.plist"
    echo "State: resuming LaunchAgent ${launchagent_label}"
    # The agent was unloaded when the update paused the ticks, so a loaded one now means something
    # loaded it in between: unload it first, or bootstrap fails (error 5) on a healthy system.
    if [[ -n "${SOLAR_CLIENT_LAUNCHCTL:-}" ]]; then
      if bash "$SOLAR_CLIENT_LAUNCHCTL" print "gui/${UID}/${launchagent_label}" >/dev/null 2>&1; then
        bash "$SOLAR_CLIENT_LAUNCHCTL" bootout "gui/${UID}/${launchagent_label}" >/dev/null 2>&1 || true
      fi
      bash "$SOLAR_CLIENT_LAUNCHCTL" bootstrap "gui/${UID}" "$plist" || failed=1
    elif [[ -f "$plist" ]]; then
      if launchctl print "gui/${UID}/${launchagent_label}" >/dev/null 2>&1; then
        launchctl bootout "gui/${UID}/${launchagent_label}" >/dev/null 2>&1 || true
      fi
      launchctl bootstrap "gui/${UID}" "$plist" || failed=1
      launchctl kickstart -k "gui/${UID}/${launchagent_label}" >/dev/null 2>&1 || true
    fi
    solar_client_update_event ticks-resumed
  fi
  if [[ "$failed" -ne 0 ]]; then
    solar_client_maintenance_phase restart-failed
    echo "ERROR: the LaunchAgent could not be resumed. The maintenance barrier stays." >&2
    return 1
  fi
  # The identity of the code that is installed now, not the one the update started from.
  solar_client_write_cutover_marker "$runtime" "$(solar_client_cutover_identity "$workspace" "$install_root")" "$install_root"
  solar_client_update_event release "operation=$operation"
  solar_client_maintenance_release "$operation" || return 1
  echo "State: update verified; maintenance barrier released"
  return 0
}

# After an update, Python services keep the old code in memory until restarted.
# Restart only the services that are already running; never start new ones.
# Args: install_root. Returns non-zero if any restart failed (commands printed).
# Test hooks: SOLAR_CLIENT_GATEWAY_SETUP_SCRIPT, SOLAR_CLIENT_HOST_STOP_SCRIPT,
# SOLAR_CLIENT_HOST_START_SCRIPT.
#
# The published updater calls solar_client_state_cutover after it reloads this
# file. That call migrates before any new process starts. A later caller in the
# same shell sees SOLAR_CLIENT_CUTOVER_DONE and only restarts.
solar_client_restart_running_services() {
  local install_root="$1"
  local setup_script stop_script start_script services service failed=0
  local state_skill="solar-state"
  local cutover_py="${SOLAR_CLIENT_CUTOVER_SCRIPT:-${install_root}/core/skills/${state_skill}/scripts/solar_state_cutover.py}"
  if [[ "${SOLAR_CLIENT_CUTOVER_DONE:-}" != 1 && -f "$cutover_py" ]]; then
    export SOLAR_CLIENT_CUTOVER_DONE=1
    solar_client_state_cutover "$install_root" auto || return 1
    return 0
  fi
  setup_script="${SOLAR_CLIENT_GATEWAY_SETUP_SCRIPT:-${install_root}/core/skills/solar-gateway/scripts/setup_transport_gateway.sh}"
  stop_script="${SOLAR_CLIENT_HOST_STOP_SCRIPT:-${install_root}/core/skills/solar-app/scripts/stop_host.sh}"
  start_script="${SOLAR_CLIENT_HOST_START_SCRIPT:-${install_root}/core/skills/solar-app/scripts/start_host.sh}"
  services="$(solar_client_running_services "$install_root")"
  if [[ -z "$services" ]]; then
    echo "Services: none running; nothing to restart"
    return 0
  fi
  while IFS= read -r service; do
    case "$service" in
      gateway)
        if [[ "${SOLAR_CLIENT_GATEWAY_RESTARTED:-false}" == true ]]; then
          echo "Services: transport gateway already restarted with the LaunchAgent"
          continue
        fi
        echo "Services: restarting transport gateway so it runs the new code…"
        if bash "$setup_script" --restart; then
          echo "OK: transport gateway restarted"
        else
          echo "ERROR: transport gateway restart failed. Run:" >&2
          echo "  bash \"$setup_script\" --restart" >&2
          failed=1
        fi
        ;;
      host)
        echo "Services: restarting console (:9000) so it runs the new code…"
        if bash "$stop_script" && bash "$start_script"; then
          echo "OK: console restarted"
        else
          echo "ERROR: console restart failed. Run:" >&2
          echo "  bash \"$stop_script\" && bash \"$start_script\"" >&2
          failed=1
        fi
        ;;
    esac
  done <<<"$services"
  return "$failed"
}

solar_client_restructure_apply() {
  local ws="$1"
  local dry_run="${2:-false}"
  local backup=""

  if ! solar_client_restructure_needed "$ws"; then
    if solar_client_restructure_complete "$ws"; then
      echo "INFO: restructure skipped (full install already under solar/)"
    else
      echo "INFO: restructure skipped (no framework files at workspace root)"
    fi
    return 0
  fi

  if [[ "$dry_run" == true ]]; then
    solar_client_restructure_plan "$ws" | while read -r line; do
      echo "  would: $line"
    done
    return 0
  fi

  backup="${ws}.pre-upgrade.$(date +%Y%m%d%H%M%S)"
  echo "OK: backup workspace tree at $backup (cp -a; may take a moment)"
  cp -a "$ws" "$backup"

  mkdir -p "$ws/solar"
  local entry base moved=0
  while IFS= read -r entry; do
    [[ -n "$entry" ]] || continue
    base="$(basename "$entry")"
    mv "$entry" "$ws/solar/"
    echo "OK: moved $base -> solar/"
    moved=$((moved + 1))
  done < <(solar_client_restructure_iter_entries "$ws")

  if [[ "$moved" -eq 0 ]]; then
    echo "WARN: restructure found nothing to move (check solar/ for conflicts)" >&2
    return 1
  fi
}

# --- Short update output -------------------------------------------------------------------
# `solar client update` prints a handful of lines; everything else (git, the supervisor drain, the
# gateway and console scripts, the runtime migration and its JSON) goes to a log file. Problems
# are never hidden: ERROR/WARN lines, the way to resume and anything unrecognised in an error
# block reach the terminal. --verbose (or SOLAR_CLIENT_VERBOSE=1) prints everything.

# The layout `solar client init|upgrade|sync` write. Shell code compares against this one name.
SOLAR_CLIENT_LAYOUT_CURRENT="solar-client-v1.2"

solar_client_update_log_path() {
  local runtime="$1" dir
  dir="$runtime/update-logs"
  mkdir -p "$dir" 2>/dev/null || dir="${TMPDIR:-/tmp}"
  printf '%s\n' "$dir/update-$(date +%Y%m%dT%H%M%S)-$$.log"
}

# Keep the last 10 logs (the new one included): the log of a failed update is the first thing
# asked for. Args: the directory that holds the logs (the TMPDIR fallback is rotated too).
solar_client_update_log_rotate() {
  local dir="$1"
  [[ -d "$dir" ]] || return 0
  # shellcheck disable=SC2012
  ls -1t "$dir"/update-*.log 2>/dev/null | sed -n '11,$p' | while IFS= read -r old; do
    rm -f "$old"
  done
}

# Colors: the Solar Console palette (assets/app.css, dark theme), only when the stream is a terminal.
# SOLAR_CLIENT_COLOR=always|never is an explicit choice and wins over everything else; otherwise
# NO_COLOR and TERM=dumb turn them off, and the rest depends on the stream being a terminal.
# Truecolor when COLORTERM says so, else the nearest 256-color index (Terminal.app has no truecolor).
# Args: the file descriptor that will carry the colors (1 or 2).
solar_client_color_enabled() {
  case "${SOLAR_CLIENT_COLOR:-auto}" in always) return 0 ;; never) return 1 ;; esac
  [[ -z "${NO_COLOR:-}" && "${TERM:-}" != dumb ]] || return 1
  [[ -t "$1" ]]
}

# Args: role (brand|ok|warn|err|muted|info|bold). Prints the escape sequence that starts it.
solar_client_sgr() {
  local rgb="" idx=""
  case "$1" in
    brand) rgb="232;163;61";  idx=179 ;;   # --brand #E8A33D
    ok)    rgb="95;191;127";  idx=72 ;;    # --ok    #5FBF7F
    warn)  rgb="255;180;84";  idx=215 ;;   # --warn  #FFB454
    err)   rgb="255;92;77";   idx=203 ;;   # --err   #FF5C4D
    muted) rgb="139;139;150"; idx=245 ;;   # --muted #8B8B96
    info)  rgb="168;196;255"; idx=153 ;;   # --info  #a8c4ff
    bold)  printf '\033[1m'; return 0 ;;
    *) return 0 ;;
  esac
  case "${COLORTERM:-}" in
    *truecolor*|*24bit*) printf '\033[38;2;%sm' "$rgb" ;;
    *) printf '\033[38;5;%sm' "$idx" ;;
  esac
}

# Reads the update output on stdin, writes all of it to the log and prints the short view.
solar_client_update_view() {
  local log="$1" line cur="" tgt="" stopped="" migrated=false in_error=false count
  local -a recent=()   # the last hidden lines: the cause of an error is usually just above it
  local context=true   # off once the follow-up (sync, doctor) starts: its hidden lines are not a cause
  local c_brand="" c_ok="" c_warn="" c_muted="" c_info="" c_off="" e_err="" e_off=""
  if solar_client_color_enabled 1; then
    c_brand="$(solar_client_sgr brand)" c_ok="$(solar_client_sgr ok)" c_warn="$(solar_client_sgr warn)"
    c_muted="$(solar_client_sgr muted)" c_info="$(solar_client_sgr info)" c_off=$'\033[0m'
  fi
  if solar_client_color_enabled 2; then
    e_err="$(solar_client_sgr err)" e_off=$'\033[0m'
  fi
  : > "$log" 2>/dev/null || log=/dev/null
  while IFS= read -r line; do
    printf '%s\n' "$line" >> "$log"
    case "$line" in
      "  current="*) cur="${line#  current=}"; cur="${cur%% *}"; continue ;;
      "  target="*) tgt="${line#  target=}"; tgt="${tgt%% *}"; continue ;;
      "OK: staged and checked"*)
        if [[ -n "$cur" && -n "$tgt" ]]; then
          printf '%s\n' "${c_brand}Solar${c_off} client update  ${c_info}$cur → $tgt${c_off}"
        else
          printf '%s\n' "${c_brand}Solar${c_off} client update"
        fi
        printf '  %s✓%s Target version prepared and checked\n' "$c_ok" "$c_off"
        continue ;;
      "async-tasks supervisor: stopped"*) stopped="${stopped:+$stopped, }supervisor"; continue ;;
      "State: stopping console") stopped="${stopped:+$stopped, }console"; continue ;;
      "State: stopping transport gateway") stopped="${stopped:+$stopped, }gateway"; continue ;;
      "State: migrating the runtime")
        [[ -z "$stopped" ]] || printf '  %s✓%s Services stopped (%s)\n' "$c_ok" "$c_off" "$stopped"
        stopped=""
        continue ;;
      "Legacy subtasks without a derived authorization:"*)
        count="${line#Legacy subtasks without a derived authorization: }"
        count="${count%% *}"
        if [[ "$count" =~ ^[0-9]+$ ]]; then
          printf '  %s!%s %s older subtasks need approval again before they can run\n' "$c_warn" "$c_off" "$count"
        else
          printf '  %s!%s Older subtasks need approval again before they can run\n' "$c_warn" "$c_off"
        fi
        continue ;;
      "State: starting transport gateway"|"State: starting console")
        if [[ "$migrated" == false ]]; then
          printf '  %s✓%s Runtime migrated\n' "$c_ok" "$c_off"
          migrated=true
        fi
        continue ;;
      "Follow-up:"*) context=false; recent=(); continue ;;
      "State: update verified"*)
        if [[ "$migrated" == false ]]; then
          printf '  %s✓%s Runtime migrated\n' "$c_ok" "$c_off"
          migrated=true
        fi
        printf '  %s✓%s Services started and verified\n' "$c_ok" "$c_off"
        continue ;;
      "State: resuming update"*) echo "Resuming the interrupted update (${line#State: resuming update })"; continue ;;
      "State: migrated. Services"*) printf '  %s✓%s Runtime migrated; services left stopped (--no-restart)\n' "$c_ok" "$c_off"; continue ;;
      "OK: update complete"*)
        # "OK: update complete — v1 (abc)" -> "✓ Update complete - v1 (abc)", the version in blue
        count="${line#OK: update complete}"; count="${count# — }"; count="${count# }"
        printf '  %s✓%s Update complete - %s%s%s%s\n' "$c_ok" "$c_off" "$c_info" "${count%% *}" "$c_off" "${count#"${count%% *}"}"
        continue ;;
      "LaunchAgent: "*)
        if [[ "$line" == "LaunchAgent: ok"* ]]; then
          # "LaunchAgent: ok (plist SOLAR_ROOT matches install)": the check already says ok
          printf '  %s✓%s LaunchAgent points to this install\n' "$c_ok" "$c_off"
        else
          # skipped / not installed / a stale binding / nothing after the colon: a warning in the same pattern
          printf '  %s!%s LaunchAgent %s\n' "$c_warn" "$c_off" "${line#LaunchAgent: }"
        fi
        continue ;;
      "ERROR:"*|"WARN"*|"FAIL"*|"fatal:"*|"error:"*|*"command not found"*|*"unbound variable"*|"Update in progress"*|"No update is in progress"*|"  Claims and launchers"*|"Start them with"*|"Services and ticks are stopped"*|*"solar client update --resume"*|"Next:"*|"  ✓"*|"  ✗"*|"  !"*)
        in_error=false
        case "$line" in
          "ERROR:"*|"WARN"*|"FAIL"*|"fatal:"*|"error:"*|*"command not found"*|*"unbound variable"*)
            if [[ ${#recent[@]} -gt 0 ]]; then
              printf '%s\n' "${recent[@]}" >&2
            fi
            recent=()
            in_error=true; printf '%s\n' "${e_err}${line}${e_off}" >&2 ;;
          "  ✓"*) printf '  %s✓%s%s\n' "$c_ok" "$c_off" "${line#  ✓}" ;;
          "  !"*) printf '  %s!%s%s\n' "$c_warn" "$c_off" "${line#  !}" ;;
          "Next:"*) printf '%s\n' "${c_info}Next:${c_off}${line#Next:}" ;;
          *) printf '%s\n' "$line" ;;
        esac
        continue ;;
    esac
    # Indented continuation of an error block keeps the error whole. The lines of the block stay
    # plain on purpose: only the line that starts the error is red.
    if [[ "$in_error" == true && "$line" == " "* ]]; then
      printf '%s\n' "$line" >&2
    else
      in_error=false
      if [[ "$context" == true ]]; then
        recent+=("$line")
        [[ ${#recent[@]} -le 6 ]] || recent=("${recent[@]:1}")
      fi
    fi
  done
  if [[ "$log" != /dev/null ]]; then
    printf '%s\n' "${c_muted}Log: $log${c_off}"
    solar_client_update_log_rotate "$(dirname "$log")"
  fi
}

# True when the staged update entrypoint at $1 understands the option $2. A target older than the
# option rejects it with "Unknown option", so the front updater passes it only when this holds.
solar_client_staged_supports() {
  [[ -f "$1" ]] && grep -q -e "$2" "$1"
}

# True when `solar client upgrade` has something to do: IDE artifacts in the install, an
# obsolete .solar/core in the workspace, or a layout other than the current one.
solar_client_upgrade_needed() {
  local install_root="$1" workspace="$2" settings layout
  if ! solar_client_paths_equal "$install_root" "$workspace"; then
    [[ -n "$(solar_client_list_install_artifacts "$install_root")" ]] && return 0
  fi
  [[ -d "$workspace/.solar/core" ]] && return 0
  settings="$(solar_client_settings_path "$workspace")"
  if [[ -f "$settings" ]]; then
    layout="$(solar_client_manifest_field "$settings" layout)"
    [[ -n "$layout" && "$layout" != "$SOLAR_CLIENT_LAYOUT_CURRENT" ]] && return 0
  fi
  return 1
}
