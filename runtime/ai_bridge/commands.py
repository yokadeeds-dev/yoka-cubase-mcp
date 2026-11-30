"""
Cubase command table shared with the bridge script (generated from the
user's Key Commands.xml by outputs/generate_ai_bridge.py).
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

TABLE = Path(__file__).resolve().parent / "cubase_commands.json"

# Commands that close, discard or delete things need confirm=true.
_DANGER_CATEGORIES = {"File"}
_DANGER_WORDS = re.compile(
    r"\b(quit|exit|close|revert|delete|remove|erase|clear|cut|save|cleanup|replace|new project)\b",
    re.IGNORECASE,
)


@lru_cache(maxsize=1)
def table() -> dict[str, Any]:
    return json.loads(TABLE.read_text(encoding="utf-8"))


def is_dangerous(category: str, command: str) -> bool:
    return category in _DANGER_CATEGORIES or bool(_DANGER_WORDS.search(command))


def _entry(index: int) -> dict[str, Any]:
    category, command = table()["commands"][index]
    return {
        "index": index,
        "name": f"{category}/{command}",
        "category": category,
        "command": command,
        "needs_confirm": is_dangerous(category, command),
    }


def search(query: str, limit: int = 25) -> list[dict[str, Any]]:
    terms = [t for t in query.casefold().split() if t]
    hits = []
    for index, (category, command) in enumerate(table()["commands"]):
        hay = f"{category}/{command}".casefold()
        if all(t in hay for t in terms):
            hits.append(_entry(index))
            if len(hits) >= limit:
                break
    return hits


def resolve(name: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Exact 'Category/Command' (case-insensitive), else a unique command name.

    Returns (entry, []) on success or (None, candidates) when ambiguous/unknown.
    """
    wanted = name.strip().casefold()
    commands = table()["commands"]
    for index, (category, command) in enumerate(commands):
        if f"{category}/{command}".casefold() == wanted:
            return _entry(index), []
    by_name = [i for i, (_, command) in enumerate(commands) if command.casefold() == wanted]
    if len(by_name) == 1:
        return _entry(by_name[0]), []
    if by_name:
        return None, [_entry(i) for i in by_name]
    return None, search(name, limit=10)
