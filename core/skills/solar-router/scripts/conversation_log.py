#!/usr/bin/env python3
"""Append a turn to the conversation log the router keeps per chat.

The router reads `<runtime>/conversations/<session>.jsonl` to give a reply its context. Anything else
that talks to the same chat (a question Solar sent, a reply the gateway handled itself) writes here
too, so the exchange reads as one conversation. The path and the id cleaning must stay equal to the
router's own; a test checks it.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

_PATHS = Path(__file__).resolve().parents[2] / "solar-paths" / "scripts"
if str(_PATHS) not in sys.path:
    sys.path.insert(0, str(_PATHS))
import solar_runtime  # noqa: E402


def sanitize_id(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", value.strip())
    return cleaned[:120] if cleaned else "unknown"


def runtime_root() -> Path:
    raw = os.getenv("SOLAR_ROUTER_RUNTIME_DIR") or os.getenv("SOLAR_RUNTIME_DIR") or ""
    if raw:
        path = Path(raw)
        return path if path.is_absolute() else Path(os.environ.get("SOLAR_WORKSPACE", ".")) / path
    return solar_runtime.runtime_dir("router")


def session_id(channel: str, conversation: str) -> str:
    """The router's session key for a chat: `channel:conversation`, with `%` and `:` escaped."""
    return f"{channel}:{conversation.replace('%', '%25').replace(':', '%3A')}"


def conversation_file(session: str) -> Path:
    return runtime_root() / "conversations" / f"{sanitize_id(session)}.jsonl"


def append(channel: str, conversation: str, role: str, text: str) -> None:
    """Best effort: a turn that cannot be logged never fails what was already sent or decided."""
    try:
        path = conversation_file(session_id(channel, conversation))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"role": role, "text": text}, ensure_ascii=True) + "\n")
    except OSError:
        pass
