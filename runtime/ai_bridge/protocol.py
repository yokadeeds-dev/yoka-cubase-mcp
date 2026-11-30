"""
SysEx framing and display-string parsing for the AI Bridge.

Frame (both directions): F0 7D 4B 42 <ASCII JSON> F7. 0x7D is the
non-commercial manufacturer ID; "KB" tags the bridge. JSON is ASCII-only
(non-ASCII characters travel as \\uXXXX escapes), so every byte is 7-bit.
"""

from __future__ import annotations

import json
import math
import os
import re
from typing import Any

HEADER = (0x7D, 0x4B, 0x42)

PORT_TO_CUBASE = os.environ.get("AIBRIDGE_PORT_TO_CUBASE", "AIBRIDGE_TO_CUBASE")
PORT_FROM_CUBASE = os.environ.get("AIBRIDGE_PORT_FROM_CUBASE", "AIBRIDGE_FROM_CUBASE")


def encode(obj: dict[str, Any]) -> tuple[int, ...]:
    """SysEx data bytes (without F0/F7) for one request."""
    text = json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
    return HEADER + tuple(text.encode("ascii"))


def decode(data: Any) -> dict[str, Any] | None:
    """Parse SysEx data (with or without F0/F7); None if it is not a bridge frame."""
    raw = list(data)
    if raw and raw[0] == 0xF0:
        raw = raw[1:]
    if raw and raw[-1] == 0xF7:
        raw = raw[:-1]
    if tuple(raw[:3]) != HEADER:
        return None
    try:
        obj = json.loads(bytes(raw[3:]).decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


_NUMBER = re.compile(r"[-+−]?\d+(?:[.,]\d+)?")
_MINUS_INF = ("-∞", "−∞", "-inf", "-oo", "-∞ dB")


def parse_number(display: str | None) -> float | None:
    """First number in a display string ('-6.02', '1,5 kHz'); -inf for '-∞'."""
    if display is None:
        return None
    s = display.strip()
    if not s:
        return None
    low = s.lower()
    if low.startswith(_MINUS_INF) or low in ("off", "-inf"):
        return -math.inf
    m = _NUMBER.search(s)
    if not m:
        return None
    return float(m.group(0).replace("−", "-").replace(",", "."))


def parse_pan(display: str | None) -> float | None:
    """Pan display to -100 (hard left) .. +100 (hard right). 'C' is 0."""
    if display is None:
        return None
    s = display.strip().upper().replace(" ", "")
    if s in ("C", "<C>", "CENTER", "0"):
        return 0.0
    m = re.fullmatch(r"([LR])(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)([LR])", s)
    if m:
        side = m.group(1) or m.group(4)
        amount = float(m.group(2) or m.group(3))
        return -amount if side == "L" else amount
    n = parse_number(s)
    return n if n is not None and math.isfinite(n) else None
