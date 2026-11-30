"""
Generate the AI Bridge MIDI Remote script for Cubase 14.

Reads the user's Cubase key-command list (Key Commands.xml, which names every
command Cubase knows), writes the command table used by both sides and renders
runtime/ai_bridge/script_template.js into runtime/midi_remote/kistudio_aibridge.js.

    python -m outputs.generate_ai_bridge                 # regenerate
    python -m outputs.generate_ai_bridge --install       # regenerate + copy into Cubase
    python -m outputs.generate_ai_bridge --key-commands "C:/.../Key Commands.xml"
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "runtime" / "ai_bridge" / "script_template.js"
COMMANDS_JSON = REPO / "runtime" / "ai_bridge" / "cubase_commands.json"
SCRIPT_OUT = REPO / "runtime" / "midi_remote" / "kistudio_aibridge.js"

DEFAULT_KEY_COMMANDS = Path(os.environ.get("APPDATA", "")) / "Steinberg" / "Cubase 14_64" / "Key Commands.xml"
INSTALL_DIR = (
    Path(os.environ.get("USERPROFILE", "")) / "Documents" / "Steinberg" / "Cubase"
    / "MIDI Remote" / "Driver Scripts" / "Local" / "kistudio" / "aibridge"
)
INSTALL_NAME = "kistudio_aibridge.js"

# Categories that are not offered as commands: persistent preference toggles,
# offline plug-in processing (opens dialogs, rewrites audio) and remote/VR helpers.
EXCLUDED_CATEGORIES = {
    "Preferences",
    "Process Plug-in",
    "Help",
    "Hub",
    "HeadTracking",
    "VRPlayerRemote",
    "VST Connect SE",
    "Game Audio Connect",
}

_XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}


def _read_key_commands(path: Path) -> ET.Element:
    raw = path.read_text(encoding="utf-8")
    # Cubase writes HTML named entities (e.g. &middot;) that plain XML rejects.
    raw = re.sub(
        r"&([a-zA-Z][a-zA-Z0-9]*);",
        lambda m: m.group(0) if m.group(1) in _XML_ENTITIES else html.unescape(m.group(0)),
        raw,
    )
    return ET.fromstring(raw)


def load_commands(path: Path) -> list[list[str]]:
    root = _read_key_commands(path)
    categories = root.find("list[@name='Categories']")
    if categories is None:
        raise ValueError(f"{path}: no <list name='Categories'>")
    commands: list[list[str]] = []
    seen: set[tuple[str, str]] = set()
    for item in categories.findall("item"):
        name_el = item.find("string[@name='Name']")
        if name_el is None:
            continue
        category = name_el.get("value", "")
        if category in EXCLUDED_CATEGORIES:
            continue
        cmd_list = item.find("list[@name='Commands']")
        if cmd_list is None:
            continue
        for cmd in cmd_list.findall("item"):
            cmd_name_el = cmd.find("string[@name='Name']")
            if cmd_name_el is None:
                continue
            command = cmd_name_el.get("value", "")
            # Non-ASCII names here are mojibake of localized preset names; the
            # exact internal spelling is unknown, so they are left out.
            if not command or not command.isascii() or not category.isascii():
                continue
            key = (category, command)
            if key in seen:
                continue
            seen.add(key)
            commands.append([category, command])
    return commands


def command_hash(commands: list[list[str]]) -> str:
    blob = json.dumps(commands, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(blob).hexdigest()[:16]


def render_script(commands: list[list[str]], digest: str, source: str) -> str:
    template = TEMPLATE.read_text(encoding="utf-8")
    table = json.dumps(commands, ensure_ascii=True, separators=(",", ":"))
    # One command per line keeps the generated file diffable.
    table = table.replace("],[", "],\n    [").replace("[[", "[\n    [", 1)
    if table.endswith("]]"):
        table = table[:-1] + "\n]"
    out = template
    for token, value in (
        ("@@COMMANDS@@", table),
        ("@@COMMAND_HASH@@", digest),
        ("@@COMMAND_COUNT@@", str(len(commands))),
        ("@@COMMAND_SOURCE@@", source),
    ):
        if token not in out:
            raise ValueError(f"template token {token} missing")
        out = out.replace(token, value)
    return out


def generate(key_commands: Path) -> dict:
    commands = load_commands(key_commands)
    digest = command_hash(commands)
    source = key_commands.name
    COMMANDS_JSON.write_text(
        json.dumps(
            {"source": source, "hash": digest, "count": len(commands), "commands": commands},
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    SCRIPT_OUT.write_text(render_script(commands, digest, source), encoding="utf-8")
    return {"commands": len(commands), "hash": digest, "script": str(SCRIPT_OUT), "table": str(COMMANDS_JSON)}


def install() -> Path:
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    target = INSTALL_DIR / INSTALL_NAME
    shutil.copyfile(SCRIPT_OUT, target)
    return target


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key-commands", type=Path, default=DEFAULT_KEY_COMMANDS)
    ap.add_argument("--install", action="store_true", help="copy the script into Cubase's MIDI Remote Local folder")
    args = ap.parse_args(argv)
    if not args.key_commands.is_file():
        print(f"Key Commands.xml not found: {args.key_commands}", file=sys.stderr)
        return 1
    info = generate(args.key_commands)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if args.install:
        print(f"installed: {install()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
