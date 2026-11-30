"""
MCP tool layer for the AI Bridge (tools prefixed `cubase_`).

All calls share one BridgeClient; blocking bridge work runs in a worker
thread so the MCP event loop stays responsive.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, Callable

from mcp.types import TextContent, Tool

from runtime.ai_bridge import commands as command_table
from runtime.ai_bridge.client import BridgeClient, BridgeError, BridgeNotConnected, BridgeTimeout
from runtime.ai_bridge.ops import BridgeOps, OpError

_CHANNEL = {
    "type": ["string", "integer"],
    "description": "Track name (exact or unique part, any language), 1-based MixConsole position, or 'master' for the main output.",
}
_INSERT = {
    "type": ["string", "integer"],
    "description": "Insert slot number 1-16, the plug-in name (exact or unique part), or 'instrument' for an instrument track's instrument.",
}


def _schema(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


BRIDGE_TOOLS: list[Tool] = [
    Tool(
        name="cubase_bridge_status",
        description=(
            "Checks the AI Bridge link to Cubase (MIDI Remote script 'KIStudio AIBridge' over loopMIDI "
            "ports AIBRIDGE_TO_CUBASE / AIBRIDGE_FROM_CUBASE): script version, command table, track count. "
            "Call first when another cubase_* tool fails. Read-only, zone=green."
        ),
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_list_channels",
        description=(
            "Lists MixConsole channels with full names (any language) and Cubase's own displays: volume "
            "(e.g. '-6.02 dB'), pan, mute, solo, record enable, monitor, selected; plus output channels "
            "(main out = output 1). Up to 64 channels. Read-only, zone=green."
        ),
        inputSchema=_schema({"include_empty": {"type": "boolean", "default": False}}),
    ),
    Tool(
        name="cubase_set_channel",
        description=(
            "Sets channel volume / pan / mute / solo / record enable / monitor / selection on a track or the "
            "main output. volume_db is reached by measuring Cubase's displayed value (precise to ~0.05 dB). "
            "pan: -100 (L) .. 100 (R). Returns before/after as Cubase displays them. "
            "Zone=yellow (mutates DAW state)."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "volume_db": {"type": "number", "description": "Target fader level in dB; <= -120 means -inf."},
            "volume": {"type": "number", "minimum": 0, "maximum": 1, "description": "Raw normalized fader value (alternative to volume_db)."},
            "pan": {"type": "number", "minimum": -100, "maximum": 100},
            "mute": {"type": "boolean"},
            "solo": {"type": "boolean"},
            "record_enable": {"type": "boolean"},
            "monitor": {"type": "boolean"},
            "select": {"type": "boolean", "description": "true selects the track in Cubase."},
        }, ["channel"]),
    ),
    Tool(
        name="cubase_get_meters",
        description=(
            "Snapshot of channel and output meters (Cubase's normalized meter value 0..1, its display, clip flag). "
            "Only meaningful while the project plays. Read-only, zone=green."
        ),
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_list_inserts",
        description=(
            "Lists the insert plug-ins (slot 1-16, name, vendor, on, bypass) of a track or the main output. "
            "Cubase 15.0.20+ reads them directly; on Cubase 14 this selects the track and takes ~2-3 s. Read-only on Cubase 15."
        ),
        inputSchema=_schema({"channel": _CHANNEL}, ["channel"]),
    ),
    Tool(
        name="cubase_get_plugin_params",
        description=(
            "Lists every parameter of one insert plug-in with name, normalized value and Cubase's display text. "
            "Never opens plug-in editors. On Cubase 14 this selects the track first. Read-only on Cubase 15. "
            "query filters by parameter name (instruments can have thousands of parameters)."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL, "insert": _INSERT,
            "query": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 400},
        }, ["channel", "insert"]),
    ),
    Tool(
        name="cubase_set_plugin_param",
        description=(
            "Sets one parameter of an insert plug-in, addressed by parameter name or 1-based index. "
            "Give either value (normalized 0-1) or display: a number in the plug-in's display units "
            "(e.g. 2.5 for '2.50 dB', 1200 for '1200 Hz'; reached by measuring) or a text such as 'On' or 'Low Shelf' "
            "(found by sweeping the parameter once, audible during playback). Never opens plug-in editors. "
            "Zone=yellow (mutates DAW state)."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "insert": _INSERT,
            "param": {"type": ["string", "integer"], "description": "Parameter name (exact or unique part) or 1-based index."},
            "value": {"type": "number", "minimum": 0, "maximum": 1},
            "display": {"type": ["number", "string"]},
        }, ["channel", "insert", "param"]),
    ),
    Tool(
        name="cubase_set_insert_state",
        description="Switches an insert plug-in on/off (on) or bypasses it (bypass). Zone=yellow (mutates DAW state).",
        inputSchema=_schema({
            "channel": _CHANNEL, "insert": _INSERT,
            "on": {"type": "boolean"}, "bypass": {"type": "boolean"},
        }, ["channel", "insert"]),
    ),
    Tool(
        name="cubase_list_plugins",
        description=(
            "Searches the plug-ins installed in Cubase (its plug-in manager: name, vendor, category, format, UID), "
            "e.g. query='reverb', vendor='Valhalla', category='EQ'. Cubase 15.0.20+. Read-only, zone=green."
        ),
        inputSchema=_schema({
            "query": {"type": "string", "default": ""},
            "vendor": {"type": "string"},
            "category": {"type": "string", "description": "Part of the category path, e.g. 'EQ', 'Reverb', 'Dynamics'."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
        }),
    ),
    Tool(
        name="cubase_load_plugin",
        description=(
            "Loads an installed plug-in into an insert slot of a track or the main output (into the first empty "
            "slot unless slot is given), or an instrument into an instrument track (slot='instrument'), through "
            "Cubase's plug-in manager -- no GUI. plugin = exact or unique part of the name (or its UID); vendor "
            "narrows the match. Replacing an occupied slot needs replace=true (its settings are discarded). Then use "
            "cubase_set_plugin_param. Cubase 15.0.20+. Zone=yellow."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "plugin": {"type": "string"},
            "vendor": {"type": "string"},
            "slot": {"type": ["integer", "string"], "description": "1-16, or 'instrument'."},
            "replace": {"type": "boolean", "default": False},
        }, ["channel", "plugin"]),
    ),
    Tool(
        name="cubase_remove_plugin",
        description=(
            "Removes the plug-in from an insert slot (slot number or plug-in name). Its settings are lost, so "
            "confirm=true is required. Cubase 15.0.20+. [DESTRUCTIVE] Zone=red."
        ),
        inputSchema=_schema({
            "channel": _CHANNEL,
            "insert": _INSERT,
            "confirm": {"type": "boolean", "default": False},
        }, ["channel", "insert"]),
    ),
    Tool(
        name="cubase_direct_access",
        description=(
            "Low-level access to Cubase's object tree (Cubase 15.0.20+), for things the other tools do not cover "
            "(channel EQ, strip modules, sends ...). action=tree: objects below obj (default: mixer root) up to "
            "depth; action=params: every parameter of obj (tag, title, value, display); action=call: one "
            "whitelisted direct-access function fn with args (the active mapping is prepended), e.g. "
            "fn='setParameterDisplayValue', args=[obj, tag, '-3 dB']. Zone=yellow when it sets values."
        ),
        inputSchema=_schema({
            "action": {"type": "string", "enum": ["tree", "params", "call"]},
            "obj": {"type": "integer"},
            "depth": {"type": "integer", "minimum": 0, "maximum": 6, "default": 1},
            "fn": {"type": "string"},
            "args": {"type": "array"},
        }, ["action"]),
    ),
    Tool(
        name="cubase_list_projects",
        description=(
            "Open Cubase projects (by window), whether the bridge is online (it only runs in the ACTIVE project) "
            "and any open Cubase dialog with its buttons. Read-only, zone=green. Windows only."
        ),
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_open_project",
        description=(
            "Opens a .cpr (starting Cubase if needed) and answers the opening dialogs (project folder for templates, "
            "'activate new project'). sample_rate: 'ask' (default: stop and report when the project's rate differs "
            "from the audio device), 'adjust' or 'keep'. close_others (default true) closes the other open projects, "
            "because with several open Cubase sends commands to the front window but the bridge to the active one; "
            "their unsaved changes follow others: 'keep_if_unsaved' (leave such a project open), 'save' or 'discard' "
            "([DESTRUCTIVE] discard loses changes). Zone=yellow."
        ),
        inputSchema=_schema({
            "path": {"type": "string"},
            "close_others": {"type": "boolean", "default": True},
            "others": {"type": "string", "enum": ["keep_if_unsaved", "save", "discard"], "default": "keep_if_unsaved"},
            "sample_rate": {"type": "string", "enum": ["ask", "adjust", "keep"], "default": "ask"},
        }, ["path"]),
    ),
    Tool(
        name="cubase_new_project",
        description=(
            "Creates and opens a new empty project <folder>/<name>.cpr (default folder: Documents/Cubase Projects/<name>) "
            "from a blank project (made once from a factory template), or from template=<.cpr path>; saves it once. "
            "Open projects are closed first (listed in the result's closed); their unsaved changes follow others as in "
            "cubase_open_project. Zone=yellow."
        ),
        inputSchema=_schema({
            "name": {"type": "string"},
            "folder": {"type": "string"},
            "template": {"type": "string", "description": "Optional .cpr to start from (its tracks are kept)."},
            "others": {"type": "string", "enum": ["keep_if_unsaved", "save", "discard"], "default": "keep_if_unsaved"},
        }, ["name"]),
    ),
    Tool(
        name="cubase_save_project",
        description="Saves the active project (File > Save) over its file. Zone=yellow.",
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_close_project",
        description=(
            "Closes the active project. With unsaved changes it needs save=true or save=false ([DESTRUCTIVE] false "
            "discards them). Other open projects stay inactive afterwards (bridge offline) until one is opened again. Zone=yellow."
        ),
        inputSchema=_schema({"save": {"type": "boolean"}}),
    ),
    Tool(
        name="cubase_add_track",
        description=(
            "Adds tracks (type audio, audio_mono, instrument, midi, sampler, drum, group, fx, folder, vca, marker, chord, "
            "tempo) with Cubase's default settings and names them (count>1 appends a number). An instrument track "
            "starts empty: load the instrument with cubase_load_plugin slot='instrument'. An FX track starts empty too: "
            "the effect the Add FX Track dialog preselects is removed (Cubase 15; listed in removed_dialog_effects), "
            "so cubase_load_plugin fills slot 1. Zone=yellow."
        ),
        inputSchema=_schema({
            "type": {"type": "string", "enum": ["audio", "audio_mono", "instrument", "midi", "sampler", "drum", "group", "fx",
                                                "folder", "vca", "marker", "chord", "tempo"], "default": "audio"},
            "name": {"type": "string"},
            "count": {"type": "integer", "minimum": 1, "maximum": 16, "default": 1},
        }),
    ),
    Tool(
        name="cubase_rename_track",
        description="Renames a track (any language). Selects it first. Zone=yellow.",
        inputSchema=_schema({"channel": _CHANNEL, "name": {"type": "string"}}, ["channel", "name"]),
    ),
    Tool(
        name="cubase_duplicate_track",
        description="Duplicates a track (events, inserts, settings) and optionally names the copy. Zone=yellow.",
        inputSchema=_schema({"channel": _CHANNEL, "name": {"type": "string"}}, ["channel"]),
    ),
    Tool(
        name="cubase_remove_track",
        description="Removes a track with its events and settings; needs confirm=true. [DESTRUCTIVE] Zone=red.",
        inputSchema=_schema({"channel": _CHANNEL, "confirm": {"type": "boolean", "default": False}}, ["channel"]),
    ),
    Tool(
        name="cubase_answer_dialog",
        description=(
            "Answers an open Cubase dialog by its button caption as listed by cubase_list_projects (e.g. '保存', "
            "'不保存', '激活'), or 'enter' / 'escape' for custom-drawn dialogs. Only when the user's intent is clear. Zone=yellow."
        ),
        inputSchema=_schema({"button": {"type": "string"}, "title": {"type": "string"}}, ["button"]),
    ),
    Tool(
        name="cubase_get_transport",
        description=(
            "Transport state: playing, recording, cycle, metronome, tempo (BPM), play position and cycle "
            "locators as Cubase displays them (with the display format). Read-only, zone=green."
        ),
        inputSchema=_schema({}),
    ),
    Tool(
        name="cubase_set_transport",
        description=(
            "Transport control: action play | stop | cycle_on | cycle_off | metronome_on | metronome_off | "
            "record | record_off; tempo_bpm sets the project tempo; position / cycle_left / cycle_right take a "
            "time string in the format shown by cubase_get_transport. record needs confirm_record=true "
            "([DESTRUCTIVE] can overwrite takes). Zone=yellow."
        ),
        inputSchema=_schema({
            "action": {"type": "string", "enum": ["play", "stop", "cycle_on", "cycle_off", "metronome_on", "metronome_off", "record", "record_off"]},
            "tempo_bpm": {"type": "number", "minimum": 20, "maximum": 300},
            "position": {"type": "string"},
            "cycle_left": {"type": "string"},
            "cycle_right": {"type": "string"},
            "confirm_record": {"type": "boolean", "default": False},
        }),
    ),
    Tool(
        name="cubase_search_commands",
        description=(
            "Searches the Cubase key commands available to cubase_run_command (from this Cubase's Key Commands.xml), "
            "e.g. 'duplicate track', 'render in place', 'export mixdown'. Read-only, zone=green."
        ),
        inputSchema=_schema({
            "query": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
        }, ["query"]),
    ),
    Tool(
        name="cubase_run_command",
        description=(
            "Runs one Cubase key command by name ('Category/Command', e.g. 'Project/Duplicate Tracks'), "
            "without keyboard simulation. Commands that may close, discard or delete (File/*, Delete, Remove, "
            "Save, Quit ...) need confirm=true. Commands that open dialogs still open them. Cubase gives no "
            "completion feedback. Zone=yellow; [DESTRUCTIVE] with confirm."
        ),
        inputSchema=_schema({
            "command": {"type": "string"},
            "confirm": {"type": "boolean", "default": False},
        }, ["command"]),
    ),
]

BRIDGE_TOOL_NAMES = {t.name for t in BRIDGE_TOOLS}

_client: BridgeClient | None = None
_client_lock = threading.Lock()


def _ops() -> BridgeOps:
    global _client
    with _client_lock:
        if _client is None:
            _client = BridgeClient()
        client = _client
    try:
        client.ensure()
    except BridgeError:
        with _client_lock:
            if _client is client:
                client.close()
                _client = None
        raise
    return BridgeOps(client)


PROJECT_TOOLS = {
    "cubase_list_projects", "cubase_open_project", "cubase_new_project", "cubase_save_project", "cubase_close_project",
    "cubase_add_track", "cubase_rename_track", "cubase_duplicate_track", "cubase_remove_track", "cubase_answer_dialog",
}


def _shared_client() -> BridgeClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = BridgeClient()
        return _client


def _run_project(name: str, args: dict[str, Any]) -> Any:
    try:
        from runtime.ai_bridge.project import ProjectOps
    except ImportError as e:  # desktop helpers need Windows (pywin32)
        raise BridgeError(f"project and track management needs Windows: {e}") from e
    client = _shared_client()
    pm = ProjectOps(client)
    with client.lock:
        if name == "cubase_list_projects":
            return pm.list_projects()
        if name == "cubase_open_project":
            return pm.open_project(str(args["path"]), bool(args.get("close_others", True)),
                                   str(args.get("others", "keep_if_unsaved")), str(args.get("sample_rate", "ask")))
        if name == "cubase_new_project":
            return pm.new_project(str(args["name"]), args.get("folder"), args.get("template"),
                                  str(args.get("others", "keep_if_unsaved")))
        if name == "cubase_save_project":
            return pm.save_project()
        if name == "cubase_close_project":
            return pm.close_project(args.get("save"))
        if name == "cubase_add_track":
            return pm.add_track(str(args.get("type", "audio")), args.get("name"), int(args.get("count", 1)))
        if name == "cubase_rename_track":
            return pm.rename_track(args["channel"], str(args["name"]))
        if name == "cubase_duplicate_track":
            return pm.duplicate_track(args["channel"], args.get("name"))
        if name == "cubase_remove_track":
            return pm.remove_track(args["channel"], bool(args.get("confirm", False)))
        if name == "cubase_answer_dialog":
            return pm.answer_dialog(str(args["button"]), args.get("title"))
    raise KeyError(name)


def _guard_commands() -> None:
    """Key commands act on the front project window; refuse while several projects are open."""
    try:
        from runtime.ai_bridge.project import ProjectOps
    except ImportError:  # not on Windows: no window information
        return
    ProjectOps(_shared_client()).guard_single_project()


def _run(name: str, args: dict[str, Any]) -> Any:
    if name in PROJECT_TOOLS:
        return _run_project(name, args)
    if name == "cubase_run_command":
        _guard_commands()
    if name == "cubase_search_commands":
        return {"commands": command_table.search(str(args["query"]), int(args.get("limit", 25)))}
    if name == "cubase_remove_plugin" and not args.get("confirm"):
        raise OpError("removing a plug-in discards its settings; pass confirm=true if the user asked for it")
    ops = _ops()
    with ops.c.lock:
        if name == "cubase_bridge_status":
            return ops.status()
        if name == "cubase_list_channels":
            return ops.list_channels(bool(args.get("include_empty", False)))
        if name == "cubase_set_channel":
            fields = {k: args.get(k) for k in ("volume_db", "volume", "pan", "mute", "solo", "record_enable", "monitor", "select")}
            return ops.set_channel(args["channel"], **fields)
        if name == "cubase_get_meters":
            return ops.meters()
        if name == "cubase_list_inserts":
            return ops.list_inserts(args["channel"])
        if name == "cubase_get_plugin_params":
            return ops.plugin_params(args["channel"], args["insert"], args.get("query"), args.get("limit"))
        if name == "cubase_set_plugin_param":
            return ops.set_plugin_param(args["channel"], args["insert"], args["param"], args.get("value"), args.get("display"))
        if name == "cubase_set_insert_state":
            return ops.set_insert_state(args["channel"], args["insert"], args.get("on"), args.get("bypass"))
        if name == "cubase_list_plugins":
            return ops.list_plugins(str(args.get("query", "")), args.get("vendor"), args.get("category"), int(args.get("limit", 50)))
        if name == "cubase_load_plugin":
            return ops.load_plugin(args["channel"], str(args["plugin"]), args.get("slot"), args.get("vendor"), bool(args.get("replace", False)))
        if name == "cubase_remove_plugin":
            return ops.remove_plugin(args["channel"], args["insert"])
        if name == "cubase_direct_access":
            return ops.direct_access(
                str(args["action"]), obj=args.get("obj"), depth=int(args.get("depth", 1)),
                fn=args.get("fn"), args=args.get("args"),
            )
        if name == "cubase_get_transport":
            return ops.transport()
        if name == "cubase_set_transport":
            return ops.set_transport(
                action=args.get("action"), tempo_bpm=args.get("tempo_bpm"), position=args.get("position"),
                cycle_left=args.get("cycle_left"), cycle_right=args.get("cycle_right"),
                confirm_record=bool(args.get("confirm_record", False)),
            )
        if name == "cubase_run_command":
            return ops.run_command(str(args["command"]), bool(args.get("confirm", False)))
    raise KeyError(name)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()) + time.strftime("%z")


def _verified(observed: Any) -> bool:
    if not isinstance(observed, dict):
        return False
    changes = observed.get("changes")
    if isinstance(changes, dict) and changes:
        return all(isinstance(c, dict) and c.get("ok") for c in changes.values())
    return bool(observed.get("ok", True)) and not observed.get("sent")


def _content(env: dict[str, Any]) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(env, indent=2, ensure_ascii=False))]


async def handle_bridge_tool(name: str, args: dict[str, Any], run: Callable[[str, dict[str, Any]], Any] = _run) -> list[TextContent]:
    env: dict[str, Any] = {"tool": name, "target_daw": "cubase", "source": "ai_bridge", "requested": args or None}
    try:
        observed = await asyncio.to_thread(run, name, args)
        env.update(ok=True, verified=_verified(observed), observed=observed)
    except OpError as e:
        env.update(ok=False, verified=False, error=str(e))
        if e.details is not None:
            env["observed"] = {"details": e.details}
    except (BridgeNotConnected, BridgeTimeout, BridgeError) as e:
        env.update(ok=False, verified=False, error=str(e))
        if getattr(e, "details", None) is not None:
            env["observed"] = {"details": e.details}
    env["timestamp"] = _now_iso()
    return _content(env)
