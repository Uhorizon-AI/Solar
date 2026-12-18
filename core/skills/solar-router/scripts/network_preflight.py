#!/usr/bin/env python3
"""GitHub network preflight: can each client's shell reach GitHub under Solar's sandbox?

Static (reads each client's own settings, no model call, never writes). Exit 1 when a
client is `blocked`, so a recurring task that needs `gh` is not found failing the next
morning. `--json` prints the rows. A live proof is the one-shot task of the same name.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cli_permissions import available_providers  # noqa: E402
from providers.base import SOLAR_WORKSPACE  # noqa: E402

ICON = {"ok": "✅", "blocked": "❌", "unknown": "❔"}


def rows(only=None, home=None, workspace=None) -> list[dict]:
    home = Path(home) if home else Path.home()
    workspace = Path(workspace) if workspace else Path(SOLAR_WORKSPACE)
    return [{"provider": p.name, **p.static_network_check(home, workspace)} for p in available_providers(only)]


def render(found: list[dict]) -> str:
    lines = []
    for r in found:
        lines.append(f"  {ICON[r['status']]} {r['provider']}: {r['detail']}")
        if r["status"] != "ok" and r["where"]:
            lines.append(f"      fix/where: {r['where']}")
    return "\n".join(lines) or "  (no client installed)"


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    found = rows(only=[a for a in argv if not a.startswith("-")] or None)
    print(json.dumps(found, indent=2) if "--json" in argv else render(found))
    return 1 if any(r["status"] == "blocked" for r in found) else 0


if __name__ == "__main__":
    raise SystemExit(main())
