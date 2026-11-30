"""
Selftest for runtime/ai_bridge against a simulated Cubase.

FakeCubase speaks the same SysEx protocol as kistudio_aibridge.js and, like
Cubase, only reports values that actually changed. Covers framing, state
cache, channel resolution, dB/pan seeking, inserts and parameter paging,
transport, commands and the MCP tool layer -- without MIDI ports.

    python -m tests.selftests.ai_bridge_selftest
"""

from __future__ import annotations

import asyncio
import json
import math
import queue
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.ai_bridge import commands as command_table  # noqa: E402
from runtime.ai_bridge import protocol  # noqa: E402
from runtime.ai_bridge.client import BridgeClient, BridgeTimeout  # noqa: E402
from runtime.ai_bridge.ops import BridgeOps, OpError  # noqa: E402
from runtime.ai_bridge.tools import handle_bridge_tool  # noqa: E402

NCH, NOUT, NPAR = 64, 4, 64


# ------------------------------------------------------------ fake host --

class Param:
    def __init__(self, name: str, kind: str, p: float = 0.5, options: list[str] | None = None) -> None:
        self.name, self.kind, self.p, self.options = name, kind, p, options or []

    def display(self) -> tuple[str, str]:
        if self.kind == "gain":
            return f"{-24 + 48 * self.p:.2f}", "dB"
        if self.kind == "freq":
            return f"{20 * (1000 ** self.p):.0f}", "Hz"
        if self.kind == "type":
            return self.options[min(len(self.options) - 1, int(self.p * len(self.options)))], ""
        return ("On" if self.p >= 0.5 else "Off"), ""


class Plugin:
    def __init__(self, name: str, vendor: str, params: list[Param]) -> None:
        self.name, self.vendor, self.params = name, vendor, params
        self.on, self.byp = 1.0, 0.0


def eq_plugin() -> Plugin:
    params = [Param("Gain 1", "gain"), Param("Freq 1", "freq", 0.3),
              Param("Type 1", "type", 0.0, ["Low Shelf", "Peak", "High Shelf"]), Param("Band 1 On", "switch", 1.0)]
    params += [Param(f"Aux {n}", "gain") for n in range(66)]          # 70 params -> two banks
    return Plugin("Frequency", "Steinberg Media Technologies", params)


class FakeCubase:
    """Mimics kistudio_aibridge.js + the host values it binds."""

    def __init__(self, da: bool = False) -> None:
        self.tracks = ["Bass", "钢琴 Piano", "Drums"]
        self.direct = FakeDirect(self) if da else None
        self.outs = ["Stereo Out"]
        self.v: dict[tuple[str, int, str], float] = {}
        for i in range(len(self.tracks)):
            for k, p in (("vol", 0.708), ("pan", 0.5), ("mute", 0), ("solo", 0), ("rec", 0), ("mon", 0), ("sel", 0), ("vu", 0.2), ("clip", 0)):
                self.v[("ch", i, k)] = p
        for k, p in (("vol", 0.708), ("pan", 0.5), ("mute", 0), ("vu", 0.4), ("clip", 0)):
            self.v[("out", 0, k)] = p
        self.v.update({("tr", 0, "play"): 0, ("tr", 0, "stop"): 0, ("tr", 0, "rec"): 0, ("tr", 0, "cycle"): 0, ("tr", 0, "metro"): 0})
        self.inserts = {0: [eq_plugin(), None, Plugin("Compressor", "Steinberg", [Param("Threshold", "gain")])] + [None] * 13,
                        1: [None] * 16, 2: [None] * 16}
        self.master_inserts = [Plugin("Maximizer", "Steinberg", [Param("Output", "gain")])] + [None] * 15
        self.selected = 0
        self.v[("ch", 0, "sel")] = 1
        self.pos = {"is": 0, "io": 0}
        self.bank = {"is": 0, "io": 0}
        self.tempo = 120.0
        self.fired: list[int] = []
        self.on_command = None
        self.inbox: "queue.Queue[tuple[int, ...] | None]" = queue.Queue()
        self.deliver = None
        self.view_cache: dict = {}
        threading.Thread(target=self._loop, daemon=True).start()

    # transport factory protocol
    def __call__(self, on_data):
        self.deliver = on_data
        self.ports = {"to_cubase": "fake", "from_cubase": "fake"}
        return self

    def send(self, data: tuple[int, ...]) -> None:
        self.inbox.put(data)

    def close(self) -> None:
        pass

    # helpers
    def emit(self, obj: dict) -> None:
        text = json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
        self.deliver((0xF0,) + protocol.HEADER + tuple(text.encode("ascii")) + (0xF7,))

    def display(self, g: str, i: int, k: str, p: float) -> tuple[str, str]:
        if k == "vol":
            return ("-∞" if p <= 0 else f"{40 * math.log10(p) + 6:.2f}"), "dB"
        if k == "pan":
            x = round((p - 0.5) * 200)
            return ("C" if x == 0 else (f"L{-x}" if x < 0 else f"R{x}")), ""
        return ("On" if p >= 0.5 else "Off"), ""

    def view(self, g: str):
        slots = self.inserts.setdefault(self.selected, [None] * 16) if g == "is" else self.master_inserts
        return slots[self.pos[g]]

    def view_state(self, g: str) -> dict:
        plug = self.view(g)
        state = {"plug": (plug.name, plug.vendor) if plug else ("", ""),
                 "on": plug.on if plug else 0.0, "byp": plug.byp if plug else 0.0}
        params = plug.params[self.bank[g] * NPAR:(self.bank[g] + 1) * NPAR] if plug else []
        for idx in range(NPAR):
            if idx < len(params):
                d, u = params[idx].display()
                state[idx] = (params[idx].name, round(params[idx].p, 6), d, u)
            else:
                state[idx] = ("", 0.0, "", "")
        return state

    def refresh_view(self, g: str, old: dict) -> None:
        new = self.view_state(g)
        if new["plug"] != old["plug"]:
            self.emit({"t": "plug", "g": g, "name": new["plug"][0], "vendor": new["plug"][1], "ver": "1", "fmt": "VST3"})
        for k in ("on", "byp"):
            if new[k] != old[k]:
                d = "On" if new[k] >= 0.5 else "Off"
                self.emit({"t": "v", "g": g, "i": 0, "k": k, "c": "p", "p": new[k], "d": d, "u": "", "ot": "", "vt": k})
        for idx in range(NPAR):
            if new[idx] != old[idx]:
                name, p, d, u = new[idx]
                self.emit({"t": "v", "g": g + "p", "i": idx, "k": "v", "c": "t", "p": p, "d": d, "u": u, "ot": "", "vt": name})

    def value_event(self, g: str, i: int, k: str, cause: str) -> dict:
        p = self.v[(g, i, k)]
        d, u = self.display(g, i, k, p)
        return {"t": "v", "g": g, "i": i, "k": k, "c": cause, "p": round(p, 6), "d": d, "u": u, "ot": "", "vt": k}

    def set_value(self, g: str, i: int, k: str, p: float) -> None:
        if g in ("isp", "iop"):
            vg = g[:2]
            old = self.view_state(vg)
            plug = self.view(vg)
            if plug and self.bank[vg] * NPAR + i < len(plug.params):
                plug.params[self.bank[vg] * NPAR + i].p = p
            self.refresh_view(vg, old)
            return
        if g in ("is", "io"):
            old = self.view_state(g)
            plug = self.view(g)
            if plug:
                setattr(plug, k, p)
            self.refresh_view(g, old)
            return
        if k == "sel" and g == "ch" and p >= 0.5:
            old = self.view_state("is")
            prev = self.selected
            self.selected = i
            self.v[("ch", prev, "sel")] = 0
            self.emit(self.value_event("ch", prev, "sel", "p"))
            self.v[("ch", i, "sel")] = 1
            self.emit(self.value_event("ch", i, "sel", "p"))
            self.emit({"t": "title", "g": "sel", "i": 0, "name": self.tracks[i]})
            self.refresh_view("is", old)
            return
        if g == "tr" and k == "stop":
            if p >= 0.5:
                self.v[("tr", 0, "play")] = 0
                self.emit(self.value_event("tr", 0, "play", "p"))
            return
        before = self.display(g, i, k, self.v[(g, i, k)])
        self.v[(g, i, k)] = p
        self.emit(self.value_event(g, i, k, "p"))
        if self.display(g, i, k, p) != before:
            self.emit(self.value_event(g, i, k, "d"))

    def handle(self, req: dict) -> None:
        op, rid = req["op"], req["id"]
        ack = {"t": "ack", "id": rid, "ok": True}
        if self.direct is not None and self.direct.handle(req):
            return
        if op == "hello":
            ack.update(ver="1.2.0", nch=NCH, nout=NOUT, npar=NPAR, cmd_hash=command_table.table()["hash"],
                       ncmd=command_table.table()["count"], mapping=True, da=self.direct is not None)
            self.emit(ack)
        elif op == "dump":
            self.emit(ack)
            for i, name in enumerate(self.tracks):
                self.emit({"t": "title", "g": "ch", "i": i, "name": name})
                for k in ("vol", "pan", "mute", "solo", "rec", "mon", "sel"):
                    self.emit(self.value_event("ch", i, k, "d"))
            self.emit({"t": "title", "g": "out", "i": 0, "name": "Stereo Out"})
            for k in ("vol", "pan", "mute"):
                self.emit(self.value_event("out", 0, k, "d"))
            self.emit({"t": "title", "g": "sel", "i": 0, "name": self.tracks[self.selected]})
            for k in ("play", "rec", "cycle", "metro"):
                self.emit(self.value_event("tr", 0, k, "d"))
            self.emit({"t": "tempo", "g": "tr", "bpm": self.tempo})
            for g in ("is", "io"):
                blank = {"plug": ("", ""), "on": -1, "byp": -1, **{n: None for n in range(NPAR)}}
                self.refresh_view(g, blank)
            self.emit({"t": "dump_end", "id": rid})
        elif op == "set":
            self.emit(ack)
            self.set_value(req["g"], req["i"], req["k"], float(req["v"]))
        elif op == "act":
            a = req["a"]
            n = req.get("n", 1)
            g = a[:2]
            old = self.view_state(g) if g in ("is", "io") else None
            for _ in range(n):
                if a.endswith("p_reset"):
                    self.bank[g] = 0
                elif a.endswith("p_next"):
                    plug = self.view(g)
                    if plug and (self.bank[g] + 1) * NPAR < len(plug.params):
                        self.bank[g] += 1
                elif a.endswith("_reset"):
                    self.pos[g], self.bank[g] = 0, 0
                elif a.endswith("_next"):
                    self.pos[g], self.bank[g] = min(15, self.pos[g] + 1), 0
            self.emit(ack)
            if old is not None:
                self.refresh_view(g, old)
        elif op == "cmd":
            if req["h"] != command_table.table()["hash"]:
                self.emit({"t": "ack", "id": rid, "ok": False, "err": "command table mismatch"})
                return
            self.fired.append(req["i"])
            self.emit(ack)
            if self.on_command:
                category, command = command_table.table()["commands"][req["i"]]
                self.on_command(f"{category}/{command}")
        elif op == "tempo":
            self.emit(ack)
            self.tempo = float(req["bpm"])
            self.emit({"t": "tempo", "g": "tr", "bpm": self.tempo})
        elif op == "time":
            self.emit(ack)
        elif op == "snap":
            ack["tr"] = {"tempo": self.tempo, "pos": "1. 1. 1.   0", "posFmt": "Bars+Beats", "cycL": "1. 1. 1.   0", "cycR": "5. 1. 1.   0"}
            self.emit(ack)
        elif op == "meters":
            self.emit(ack)
            for g, count in (("ch", NCH), ("out", NOUT)):
                for o in range(0, count, 16):
                    vals = [[self.v.get((g, i, "vu")), self.v.get((g, i, "clip")), "-12.0"] for i in range(o, min(o + 16, count))]
                    self.emit({"t": "meters", "id": rid, "g": g, "o": o, "v": vals})
            self.emit({"t": "meters_end", "id": rid})
        else:
            self.emit({"t": "ack", "id": rid, "ok": False, "err": f"unknown op {op}"})

    def _loop(self) -> None:
        while True:
            data = self.inbox.get()
            if data is None:
                return
            req = protocol.decode(data)
            if req is not None:
                self.handle(req)


# ------------------------------------------------- fake direct access (C15) --

class FParam:
    def __init__(self, tag: int, title: str, kind: str, p: float = 0.5, options: list[str] | None = None) -> None:
        self.tag, self.title, self.kind, self.p, self.options = tag, title, kind, p, options or []

    def display(self) -> tuple[str, str]:
        if self.kind == "gain":                      # accepts display text, like StudioEQ
            return f"{-24 + 48 * self.p:.1f} dB", ""
        if self.kind == "pct":                       # ignores display text, like Valhalla
            return f"{100 * self.p:.2f} % ", ""
        idx = min(len(self.options) - 1, int(self.p * len(self.options)))
        return self.options[idx], ""


CATALOG = [
    {"name": "StudioEQ", "vendor": "Steinberg Media Technologies", "uid": "A" * 32, "sub": "Fx|EQ", "fmt": "VST 3.7", "path": "/EQ"},
    {"name": "Frequency", "vendor": "Steinberg Media Technologies", "uid": "B" * 32, "sub": "Fx|EQ", "fmt": "VST 3.7", "path": "/EQ"},
    {"name": "PAZ- Frequency Mono", "vendor": "Waves", "uid": "C" * 32, "sub": "Fx|Analyzer", "fmt": "VST 3.6", "path": "/Analyzer"},
    {"name": "ValhallaRoom", "vendor": "Valhalla DSP, LLC", "uid": "D" * 32, "sub": "Fx|Reverb", "fmt": "VST 3.6", "path": "/Reverb"},
]
MIDI_CATALOG = [{"name": "Arpache 5", "vendor": "Steinberg Media Technologies", "uid": "E" * 32, "sub": "MIDI", "fmt": "VST 3.7", "path": "/"}]


def plugin_params(uid: str) -> list[FParam]:
    if uid == "D" * 32:
        return [FParam(1, "mix", "pct", 1.0), FParam(2, "decay", "pct", 0.2)]
    return [FParam(10, "Gain 1", "gain"), FParam(11, "Type 1", "type", 0.0, ["Shelf", "Peak", "Cut"])]


class FakeDirect:
    """The Cubase 15 object tree, parameters and plug-in manager behind the 'da*' ops."""

    def __init__(self, cubase: "FakeCubase") -> None:
        self.cubase = cubase
        self.nodes: dict[int, dict] = {199: {"uname": "VST Mixer", "tname": "VST Mixer", "title": "VST Mixer", "children": []}}
        self.instances: dict[int, dict] = {}     # slot id -> {uid, name, id, params, edited}
        self.slot_kind: dict[int, str] = {}
        self.next_obj = 5000
        for i, name in enumerate(cubase.tracks):
            kind = "MidiChannel" if name == "Drums" else "AudioChannel"
            self._channel(500 + i * 100, kind, name)
        self._channel(9000, "OutputChannel", "Stereo Out")  # tracks added later take 500 + i * 100

    def _channel(self, cid: int, kind: str, title: str) -> None:
        self.nodes[cid] = {"uname": kind, "tname": kind, "title": title, "children": [cid + 1]}
        self.nodes[199]["children"].append(cid)
        self.nodes[cid + 1] = {"uname": "inserts" if kind == "MidiChannel" else "Inserts", "tname": "Inserts", "title": "Inserts",
                               "children": list(range(cid + 2, cid + 18))}
        for n in range(16):
            sid = cid + 2 + n
            self.nodes[sid] = {"uname": "Slot" if n == 0 else f"Slot {n + 1}", "tname": "Slot", "title": str(n + 1), "children": []}
            self.slot_kind[sid] = kind

    def rid(self, ref: str) -> int:
        g, i = ref.split(":")
        return 9000 if g == "out" else 500 + int(i) * 100

    def _children(self, obj: int) -> list[int]:
        if obj in self.slot_kind:
            inst = self.instances.get(obj)
            return [inst["id"]] if inst else []
        return self.nodes[obj]["children"] if obj in self.nodes else []

    def _row(self, obj: int, parent: int, depth: int) -> dict:
        inst = next((v for v in self.instances.values() if v["id"] == obj), None)
        if inst:
            return {"id": obj, "parent": parent, "depth": depth, "uname": f"{inst['uid']}-0", "tname": "", "title": inst["name"],
                    "nchild": 0, "npar": len(inst["params"])}
        node = self.nodes[obj]
        return {"id": obj, "parent": parent, "depth": depth, "uname": node["uname"], "tname": node["tname"], "title": node["title"],
                "nchild": len(self._children(obj)), "npar": 8 if obj in self.slot_kind else 0}

    def _params(self, obj: int) -> list[FParam]:
        if obj in self.slot_kind:
            inst = self.instances.get(obj)
            slot = self.nodes[obj]
            slot.setdefault("flags", {4098: 1.0, 4102: 0.0})
            name = inst["name"] if inst else "无效果"
            return [FParam(4098, "开", "flag", slot["flags"][4098]), FParam(4101, "编辑", "flag", 0.0),
                    FParam(4102, "旁通", "flag", slot["flags"][4102]), FParam(4125, "效果类型", "name", 0.0, [name])]
        inst = next(v for v in self.instances.values() if v["id"] == obj)
        return inst["params"]

    def _param(self, obj: int, tag: int) -> FParam:
        return next(p for p in self._params(obj) if p.tag == tag)

    def _display(self, p: FParam) -> str:
        if p.kind == "flag":
            return "开" if p.p >= 0.5 else "关"
        return p.display()[0]

    def tree(self, obj: int, depth: int) -> list[dict]:
        out, queue = [self._row(obj, -1, 0)], [(obj, 0)]
        while queue:
            cur, d = queue.pop(0)
            if d >= depth:
                continue
            for child in self._children(cur):
                out.append(self._row(child, cur, d + 1))
                queue.append((child, d + 1))
        return out

    def params(self, obj: int) -> list[dict]:
        return [{"index": n, "tag": p.tag, "title": p.title, "p": p.p, "d": self._display(p), "u": "",
                 "type": "continuous" if p.kind in ("gain", "pct") else "discrete", "auto": True}
                for n, p in enumerate(self._params(obj))]

    def catalog(self, slot: int) -> list[dict]:
        return [dict(e, coll=0, collName="Default") for e in (MIDI_CATALOG if self.slot_kind[slot] == "MidiChannel" else CATALOG)]

    def scan(self, obj: int, tag: int) -> list[dict]:
        p = self._param(obj, tag)
        original, out, last = p.p, [], None
        for n in range(129):
            p.p = n / 128
            text = self._display(p)
            if text != last:
                out.append({"p": p.p, "d": text})
                last = text
        p.p = original
        return out

    def _edited(self, obj: int) -> None:
        for inst in self.instances.values():
            if inst["id"] == obj:
                inst["edited"] = True

    def call(self, fn: str, a: list):
        if fn == "getParameterTagByIndex":
            return self._params(a[0])[a[1]].tag
        if fn == "getParameterProcessValue":
            return self._param(a[0], a[1]).p
        if fn == "getParameterDisplayValue":
            return self._display(self._param(a[0], a[1]))
        if fn == "getParameterDisplayUnits":
            return ""
        if fn == "getParameterTitle":
            return self._param(a[0], a[1]).title
        if fn == "getNumberOfChildObjects":
            return len(self._children(a[0]))
        if fn == "getBaseObjectID":
            return 199
        if fn == "setParameterProcessValue":
            obj, tag, v = a
            if obj in self.slot_kind:
                self.nodes[obj].setdefault("flags", {4098: 1.0, 4102: 0.0})[tag] = float(v)
            else:
                self._param(obj, tag).p = float(v)
                self._edited(obj)
            return None
        if fn == "setParameterDisplayValue":
            p = self._param(a[0], a[1])
            number = protocol.parse_number(a[2])
            if p.kind == "gain" and number is not None:
                p.p = min(1.0, max(0.0, (number + 24) / 48))
                self._edited(a[0])
            return None
        if fn == "convertParameterPlainToProcessValue":
            p = self._param(a[0], a[1])
            return (a[2] + 24) / 48 if p.kind == "gain" else a[2]
        if fn == "pm.trySetSlotPlugin":
            slot, uid, _dont_ask = a
            entry = next((e for e in self.catalog(slot) if e["uid"] == uid), None)
            if entry is None:
                return False
            self.next_obj += 1
            self.instances[slot] = {"uid": uid, "name": entry["name"], "id": self.next_obj, "params": plugin_params(uid), "edited": False}
            return True
        if fn == "pm.resetSlotPlugin":
            inst = self.instances.get(a[0])
            if inst and inst["edited"]:
                raise RuntimeError("would open the Discard/Keep dialog")
            self.instances.pop(a[0], None)
            return None
        raise RuntimeError(f"fake has no {fn}")

    def handle(self, req: dict) -> bool:
        op, rid = req["op"], req["id"]
        emit = self.cubase.emit
        try:
            if op == "rid":
                emit({"t": "ack", "id": rid, "ok": True, "rid": self.rid(req["ref"])})
            elif op == "da":
                emit({"t": "ack", "id": rid, "ok": True, "r": self.call(req["fn"], req.get("a") or [])})
            elif op in ("datree", "dapar", "daplug", "dascan"):
                rows = {"datree": lambda: self.tree(req.get("obj", 199), req.get("depth", 1)),
                        "dapar": lambda: self.params(req["obj"]),
                        "daplug": lambda: self.catalog(req["slot"]),
                        "dascan": lambda: self.scan(req["obj"], req["tag"])}[op]()
                emit({"t": "ack", "id": rid, "ok": True, "n": len(rows)})
                for r in rows:
                    emit({"t": "row", "id": rid, "r": r})
                emit({"t": "rows_end", "id": rid, "n": len(rows)})
            else:
                return False
        except RuntimeError as e:
            emit({"t": "ack", "id": rid, "ok": False, "err": str(e)})
        return True


# ------------------------------------------------------------ fake desktop --

class FakeDialog:
    def __init__(self, hwnd: int, title: str, buttons: dict[str, int] | None = None, standard: bool = False) -> None:
        self.hwnd, self.title, self.buttons, self.standard, self.edits = hwnd, title, buttons or {}, standard, []

    def describe(self) -> dict:
        return {"hwnd": self.hwnd, "title": self.title, "standard": self.standard, "buttons": list(self.buttons)}


class FakeDesk:
    """Window side of Cubase: Add Track dialog, in-place rename editor, project windows."""

    PROJECT_WINDOW_WORDS = ("工程 - ",)
    SELECT_FOLDER = ("选择文件夹",)
    SAMPLE_RATE_ADJUST = ("调整工程设置",)
    SAMPLE_RATE_KEEP = ("允许不同采样率",)
    ADD_KINDS = {"AddTrack/Audio": "Audio", "AddTrack/FX Channel": "FX", "AddTrack/Instrument": "Instrument"}

    def __init__(self, cubase: FakeCubase) -> None:
        self.cubase = cubase
        self.projects = ["AIBridge_Test"]
        self.dialog: FakeDialog | None = None
        self.edit_text: str | None = None
        self.counter = 0
        cubase.on_command = self.command

    # cubase side -------------------------------------------------------
    def _set_tracks(self, tracks: list[str], selected: int) -> None:
        cb = self.cubase
        old = list(cb.tracks)
        cb.tracks = tracks
        for i in range(max(len(old), len(tracks))):
            name = tracks[i] if i < len(tracks) else ""
            for k in ("vol", "pan", "mute", "solo", "rec", "mon", "sel"):
                cb.v.setdefault(("ch", i, k), 0.7 if k == "vol" else 0.0)
            if i >= len(old) or old[i] != name:
                cb.emit({"t": "title", "g": "ch", "i": i, "name": name})
        if tracks:
            cb.set_value("ch", selected, "sel", 1.0)

    def command(self, name: str) -> None:
        cb = self.cubase
        if name in self.ADD_KINDS:
            self.dialog = FakeDialog(4242, "添加轨道")
            self._pending_kind = self.ADD_KINDS[name]
        elif name == "Edit/Rename First Selected Track":
            self.edit_text = cb.tracks[cb.selected]
        elif name == "Project/Remove Selected Tracks":
            tracks = [t for n, t in enumerate(cb.tracks) if n != cb.selected]
            self._set_tracks(tracks, 0)
        elif name == "Project/Duplicate Tracks":
            tracks = list(cb.tracks)
            tracks.insert(cb.selected + 1, cb.tracks[cb.selected] + " 2")
            self._set_tracks(tracks, cb.selected + 1)

    # desktop API used by ProjectOps --------------------------------------
    def project_windows(self) -> list[str]:
        return list(self.projects)

    def top_windows(self) -> list:
        return [(1000 + n, f"Cubase Pro 工程 - {p}", "Steinberg") for n, p in enumerate(self.projects)]

    def dialogs(self) -> list:
        return [self.dialog] if self.dialog else []

    def find_button(self, d, *captions):
        return next((d.buttons[c] for c in captions if c in d.buttons), None)

    def click(self, hwnd) -> None:
        self.dialog = None

    def press(self, hwnd: int, vk: int) -> None:
        if self.dialog and hwnd == self.dialog.hwnd and vk == 0x0D:
            self.dialog = None
            self.counter += 1
            cb = self.cubase
            tracks = list(cb.tracks) + [f"{self._pending_kind} {self.counter:02d}"]
            if cb.direct is not None:
                cid = 500 + (len(tracks) - 1) * 100
                cb.direct._channel(cid, "FxChannel" if self._pending_kind == "FX" else "AudioChannel", tracks[-1])
                if self._pending_kind == "FX":
                    # Like Cubase: the Add FX Track dialog loads the effect it preselects into slot 1.
                    cb.direct.next_obj += 1
                    cb.direct.instances[cid + 2] = {"uid": "F" * 32, "name": "REVerence", "id": cb.direct.next_obj,
                                                    "params": [], "edited": False}
            self._set_tracks(tracks, len(tracks) - 1)
        elif hwnd == 77 and vk == 0x0D and self.edit_text is not None:
            cb = self.cubase
            tracks = list(cb.tracks)
            tracks[cb.selected] = self.edit_text
            self.edit_text = None
            self._set_tracks(tracks, cb.selected)
            cb.emit({"t": "title", "g": "sel", "i": 0, "name": tracks[cb.selected]})

    def in_place_edit(self, project_hwnd=None):
        return 77 if self.edit_text is not None else None

    def set_text(self, hwnd: int, text: str) -> str:
        self.edit_text = text
        return text

    def wait_for(self, predicate, timeout, poll=0.05):
        deadline = time.monotonic() + timeout
        while True:
            value = predicate()
            if value or time.monotonic() > deadline:
                return value
            time.sleep(poll)

    def close_window(self, hwnd: int) -> None:
        n = hwnd - 1000  # project windows, see top_windows (no unsaved changes in this fake)
        if 0 <= n < len(self.projects):
            self.projects.pop(n)

    def launch_with(self, path: str) -> None:
        self.projects.append(Path(path).stem)


# ----------------------------------------------------------------- tests --

def make(da: bool = False) -> tuple[FakeCubase, BridgeOps]:
    fake = FakeCubase(da=da)
    client = BridgeClient(transport_factory=fake)
    client.ensure()
    return fake, BridgeOps(client)


def test_protocol() -> None:
    frame = protocol.encode({"op": "x", "name": "钢琴"})
    assert all(b < 0x80 for b in frame)
    assert protocol.decode((0xF0,) + frame + (0xF7,)) == {"op": "x", "name": "钢琴"}
    assert protocol.decode((0xF0, 0x41, 0x10, 0xF7)) is None
    assert protocol.parse_number("-6.02") == -6.02 and protocol.parse_number("1,5 kHz") == 1.5
    assert protocol.parse_number("-∞") == -math.inf
    assert protocol.parse_pan("C") == 0 and protocol.parse_pan("L30") == -30 and protocol.parse_pan("25R") == 25
    print("  protocol OK")


def test_channels() -> None:
    _, ops = make()
    lst = ops.list_channels()
    assert [t["name"] for t in lst["tracks"]] == ["Bass", "钢琴 Piano", "Drums"], lst
    assert lst["outputs"][0]["name"] == "Stereo Out" and lst["selected_track"] == "Bass"
    assert lst["tracks"][0]["volume"] == "-0.00 dB" or lst["tracks"][0]["volume_db"] is not None
    assert ops.resolve("bass").i == 0 and ops.resolve("钢琴").i == 1 and ops.resolve(3).i == 2
    assert ops.resolve("master").g == "out" and ops.resolve("Stereo Out").g == "out"
    for bad in ("nothing", 9):
        try:
            ops.resolve(bad)
        except OpError:
            pass
        else:
            raise AssertionError(f"resolve({bad!r}) should fail")
    print("  channels + resolve OK")


def test_volume_pan_toggles() -> None:
    fake, ops = make()
    r = ops.set_channel("Bass", volume_db=-6)
    vol = r["changes"]["volume_db"]
    assert vol["ok"], r
    assert abs(40 * math.log10(fake.v[("ch", 0, "vol")]) + 6 - -6) <= 0.06
    assert vol["steps"] <= 12, vol
    r = ops.set_channel("master", volume_db=-6)
    assert r["changes"]["volume_db"]["ok"] and r["after"]["volume"].startswith("-6.0"), r
    r = ops.set_channel("Drums", volume_db=-144)
    assert fake.v[("ch", 2, "vol")] == 0 and r["after"]["volume"] == "-∞ dB", r
    r = ops.set_channel(2, pan=-30)
    assert r["changes"]["pan"]["ok"] and r["after"]["pan"] == "L30", r
    r = ops.set_channel("Bass", mute=True)
    assert r["changes"]["mute"]["ok"] and r["after"]["mute"] is True
    r = ops.set_channel("Bass", mute=True)
    assert r["changes"]["mute"].get("was_already")
    r = ops.set_channel("master", solo=True)
    assert r["changes"]["solo"]["ok"] is False
    print("  volume/pan/toggles OK")


def test_select_and_inserts() -> None:
    fake, ops = make()
    r = ops.set_channel("钢琴 Piano", select=True)
    assert r["changes"]["select"]["ok"] and fake.selected == 1
    ins = ops.list_inserts("Bass")
    assert fake.selected == 0
    assert [(s["slot"], s["plugin"]) for s in ins["inserts"]] == [(1, "Frequency"), (3, "Compressor")], ins
    assert 2 in ins["empty_slots"] and len(ins["empty_slots"]) == 14
    m = ops.list_inserts("master")
    assert m["inserts"][0]["plugin"] == "Maximizer"
    print("  select + inserts OK")


def test_plugin_params() -> None:
    fake, ops = make()
    pr = ops.plugin_params("Bass", 1)
    names = [p["name"] for p in pr["parameters"]]
    assert len(names) == 70 and names[0] == "Gain 1" and names[-1] == "Aux 65", len(names)
    r = ops.set_plugin_param("Bass", "Frequency", "Gain 1", display=2.5)
    assert r["ok"] and r["after"] == "2.50 dB", r
    r = ops.set_plugin_param("Bass", 1, "Freq 1", display="1200")
    assert r["ok"] and abs(float(r["after"].split()[0]) - 1200) <= 12, r
    r = ops.set_plugin_param("Bass", 1, "Type 1", display="High Shelf")
    assert r["after"] == "High Shelf", r
    r = ops.set_plugin_param("Bass", 1, 70, value=1.0)
    assert r["parameter"] == "Aux 65" and r["after"] == "24.00 dB", r
    r = ops.set_plugin_param("master", "Maximizer", "Output", display=-1)
    assert r["ok"] and r["after"] == "-1.00 dB", r
    try:
        ops.set_plugin_param("Bass", 2, "Gain", value=0.5)
    except OpError as e:
        assert "empty" in str(e)
    else:
        raise AssertionError("empty slot should fail")
    r = ops.set_insert_state("Bass", "Compressor", bypass=True)
    assert r["changes"]["bypass"]["ok"] and r["bypass"] is True, r
    print("  plugin params OK")


def test_transport_and_commands() -> None:
    fake, ops = make()
    r = ops.set_transport(action="play")
    assert r["action"]["ok"] and r["state"]["playing"] is True
    r = ops.set_transport(action="stop", tempo_bpm=128)
    assert r["action"]["ok"] and r["tempo"]["ok"] and r["state"]["tempo_bpm"] == 128
    try:
        ops.set_transport(action="record")
    except OpError:
        pass
    else:
        raise AssertionError("record without confirm must fail")
    assert ops.transport()["position_format"] == "Bars+Beats"
    r = ops.run_command("Project/Duplicate Tracks")
    assert fake.fired[-1] == r["command"]["index"]
    try:
        ops.run_command("File/Save")
    except OpError as e:
        assert "confirm" in str(e)
    else:
        raise AssertionError("File/Save needs confirm")
    ops.c.hello["cmd_hash"] = "stale"
    try:
        ops.run_command("Project/Duplicate Tracks")
    except OpError as e:
        assert "differs" in str(e)
    else:
        raise AssertionError("stale script table must be refused")
    assert command_table.search("render in place")
    met = ops.meters()
    assert [t["name"] for t in met["tracks"]] == ["Bass", "钢琴 Piano", "Drums"] and met["outputs"][0]["level"] == 0.4
    print("  transport + commands + meters OK")


def test_direct_plugins() -> None:
    fake, ops = make(da=True)
    assert ops.direct is not None
    found = ops.list_plugins("valhalla")
    assert found["total_installed"] == 4 and [p["name"] for p in found["plugins"]] == ["ValhallaRoom"]
    assert len(ops.list_plugins(category="EQ")["plugins"]) == 2
    r = ops.load_plugin("Bass", "StudioEQ")
    assert r["ok"] and r["slot"] == 1 and r["vendor"].startswith("Steinberg"), r
    r = ops.load_plugin("Bass", "ValhallaRoom")
    assert r["ok"] and r["slot"] == 2, r
    for bad, needle in ((lambda: ops.load_plugin("Bass", "Frequency", slot=1), "replace=true"),
                        (lambda: ops.load_plugin("Bass", "Freq"), "several"),
                        (lambda: ops.load_plugin("Drums", "StudioEQ"), "MidiChannel")):
        try:
            bad()
        except OpError as e:
            assert needle in str(e), str(e)
        else:
            raise AssertionError(f"expected an error mentioning {needle}")
    assert ops.load_plugin("Bass", "Frequency", slot=1, replace=True)["replaced"] == "StudioEQ"
    ins = ops.list_inserts("Bass")
    assert [(s["slot"], s["plugin"], s["on"], s["bypass"]) for s in ins["inserts"]] == [(1, "Frequency", True, False), (2, "ValhallaRoom", True, False)]
    params = ops.plugin_params("Bass", "ValhallaRoom")["parameters"]
    assert [p["name"] for p in params] == ["mix", "decay"] and params[0]["display"] == "100.00 %"
    r = ops.set_plugin_param("Bass", "Frequency", "Gain 1", display="-4.5 dB")
    assert r["ok"] and r["method"] == "display_text" and r["after"] == "-4.5 dB", r
    r = ops.set_plugin_param("Bass", "ValhallaRoom", "mix", display=25)
    assert r["ok"] and r["method"] == "bisect" and r["after"].startswith("25.0"), r
    r = ops.set_plugin_param("Bass", 1, "Type 1", display="Cut")
    assert r["ok"] and r["method"] == "sweep" and r["after"] == "Cut", r
    try:
        ops.set_plugin_param("Bass", 1, "Type 1", display="Notch")
    except OpError as e:
        assert e.details["available"] == ["Shelf", "Peak", "Cut"], e.details
    else:
        raise AssertionError("unknown option must fail")
    r = ops.set_insert_state("Bass", "ValhallaRoom", bypass=True)
    assert r["bypass"] is True and r["changes"]["bypass"]["ok"]
    # ValhallaRoom was edited: a plain reset would open Cubase's Discard/Keep dialog (the fake refuses it).
    r = ops.remove_plugin("Bass", "ValhallaRoom")
    assert r["ok"] and r["removed"] == "ValhallaRoom", r
    assert [s["plugin"] for s in ops.list_inserts("Bass")["inserts"]] == ["Frequency"]
    assert ops.list_inserts("master")["empty_slots"] == list(range(1, 17))
    env = json.loads(asyncio.run(handle_bridge_tool("cubase_remove_plugin", {"channel": "Bass", "insert": 1}))[0].text)
    assert env["ok"] is False and "confirm" in env["error"]
    print("  direct access (Cubase 15 plug-in loading) OK")


def test_tracks() -> None:
    from runtime.ai_bridge.project import ProjectError, ProjectOps

    fake = FakeCubase()
    desk = FakeDesk(fake)
    client = BridgeClient(transport_factory=fake)
    pm = ProjectOps(client, desk=desk)
    r = pm.add_track("audio", "人声 Vocal")
    assert r["ok"] and r["added"][0]["name"] == "人声 Vocal" and r["added"][0]["position"] == 4, r
    r = pm.add_track("fx", "Reverb", count=2)
    assert [a["name"] for a in r["added"]] == ["Reverb 1", "Reverb 2"], r
    assert all("Cubase 14" in a["note"] for a in r["added"]), r  # no direct access: the dialog's effect stays
    assert pm.rename_track("Reverb 2", "Delay")["name"] == "Delay"
    r = pm.duplicate_track("Bass", "Bass DI")
    assert r["copy"] == "Bass DI" and fake.tracks[1] == "Bass DI", (r, fake.tracks)
    try:
        pm.remove_track("Bass DI")
    except ProjectError as e:
        assert "confirm" in str(e)
    else:
        raise AssertionError("remove without confirm must fail")
    r = pm.remove_track("Bass DI", confirm=True)
    assert "Bass DI" not in r["tracks"] and "Bass DI" not in fake.tracks, r
    desk.projects.append("Other")
    try:
        pm.add_track("audio")
    except ProjectError as e:
        assert "2 projects are open" in str(e) and e.details["open_projects"] == ["AIBridge_Test", "Other"]
    else:
        raise AssertionError("several open projects must block command-based track operations")
    print("  tracks (add / rename / duplicate / remove / several-projects guard) OK")


def test_fx_track_starts_empty() -> None:
    from runtime.ai_bridge.project import ProjectOps

    fake = FakeCubase(da=True)
    pm = ProjectOps(BridgeClient(transport_factory=fake), desk=FakeDesk(fake))
    r = pm.add_track("fx", "混响")
    entry = r["added"][0]
    assert r["ok"] and entry["name"] == "混响" and entry["position"] == 4, r
    assert entry["removed_dialog_effects"] == ["REVerence (slot 1)"] and "note" not in entry, r
    ops = BridgeOps(pm.c)
    assert ops.list_inserts("混响")["inserts"] == [], ops.list_inserts("混响")
    assert ops.load_plugin("混响", "ValhallaRoom")["slot"] == 1
    r = pm.add_track("audio", "人声")
    assert "removed_dialog_effects" not in r["added"][0], r  # only FX tracks are touched
    print("  FX track starts empty (dialog effect removed) OK")


def test_new_project_reports_closed() -> None:
    import tempfile

    from runtime.ai_bridge.project import ProjectOps

    fake = FakeCubase()
    desk = FakeDesk(fake)
    pm = ProjectOps(BridgeClient(transport_factory=fake), desk=desk)
    with tempfile.TemporaryDirectory() as tmp:
        template = Path(tmp) / "template.cpr"
        template.write_bytes(b"cpr")
        r = pm.new_project("测试曲01", folder=str(Path(tmp) / "测试曲01"), template=str(template))
        assert (Path(tmp) / "测试曲01" / "测试曲01.cpr").is_file()
    assert r["closed"] == [{"project": "AIBridge_Test", "closed": True, "unsaved_changes": None}], r
    assert r["steps"][0] == "closed: AIBridge_Test" and r["open_projects"] == ["测试曲01"], r
    print("  new project lists the projects it closed OK")


def test_reload_and_timeout() -> None:
    fake, ops = make()
    fake.tracks.append("Strings")
    fake.v.update({("ch", 3, k): 0 for k in ("vol", "pan", "mute", "solo", "rec", "mon", "sel")})
    fake.emit({"t": "online", "ver": "1.0.0"})
    ops.c.ensure()
    assert ops.resolve("Strings").i == 3
    silent = BridgeClient(transport_factory=lambda on_data: type("T", (), {"send": lambda s, d: None, "close": lambda s: None})())
    try:
        silent.ensure()
    except BridgeTimeout as e:
        assert "did not answer" in str(e)
    else:
        raise AssertionError("silent script must time out")
    print("  reload + timeout OK")


def test_tool_layer() -> None:
    env = json.loads(asyncio.run(handle_bridge_tool("cubase_search_commands", {"query": "duplicate tracks"}))[0].text)
    assert env["ok"] and any(c["name"] == "Project/Duplicate Tracks" for c in env["observed"]["commands"])

    def failing(name, args):
        raise OpError("nope", {"x": 1})

    env = json.loads(asyncio.run(handle_bridge_tool("cubase_list_channels", {}, run=failing))[0].text)
    assert env["ok"] is False and env["error"] == "nope" and env["observed"]["details"] == {"x": 1}
    import runtime.mcp.server as server
    names = {t.name for t in server.TOOLS}
    assert {"cubase_set_channel", "cubase_set_plugin_param", "cubase_run_command"} <= names
    print(f"  tool layer OK ({len(server.TOOLS)} tools in server)")


def main() -> int:
    print("ai_bridge selftest")
    for t in (test_protocol, test_channels, test_volume_pan_toggles, test_select_and_inserts,
              test_plugin_params, test_transport_and_commands, test_direct_plugins, test_tracks,
              test_fx_track_starts_empty, test_new_project_reports_closed, test_reload_and_timeout, test_tool_layer):
        t()
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
