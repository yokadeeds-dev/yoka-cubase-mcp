"""
High-level Cubase operations over the AI Bridge: mixer, inserts and plug-in
parameters, transport, meters and commands.

Setters report what Cubase displays afterwards, so results describe the
host's state rather than what was sent. Target values given in display units
(dB, pan, plug-in display numbers) are found by measuring: set a value, read
the display Cubase reports, refine.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

from runtime.ai_bridge import commands as command_table
from runtime.ai_bridge.client import BridgeClient, BridgeError, ValueRec
from runtime.ai_bridge.protocol import parse_number, parse_pan

NSLOTS = 16
MAX_PARAM_PAGES = 8
MASTER_ALIASES = {"master", "main", "main out", "stereo out", "output", "master bus", "总线", "主输出"}


class OpError(BridgeError):
    def __init__(self, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.details = details


@dataclass
class ChannelRef:
    g: str  # 'ch' (MixConsole channel) or 'out' (output channel)
    i: int
    name: str

    def label(self) -> dict[str, Any]:
        return {"position": self.i + 1, "kind": "track" if self.g == "ch" else "output", "name": self.name}


def _on(rec: ValueRec | None) -> bool | None:
    return None if rec is None or rec.p is None else rec.p >= 0.5


def _display(rec: ValueRec | None) -> str | None:
    if rec is None or rec.d is None:
        return None
    return f"{rec.d} {rec.u}".strip() if rec.u else rec.d


def _finite(v: float | None) -> bool:
    return v is not None and math.isfinite(v)


class BridgeOps:
    def __init__(self, client: BridgeClient) -> None:
        self.c = client
        self.st = client.state
        self._direct: Any = None

    @property
    def direct(self) -> Any:
        """DirectOps on Cubase 15.0.20+ (direct access available), else None."""
        if not (self.c.hello or {}).get("da"):
            return None
        if self._direct is None:
            from runtime.ai_bridge.direct import DirectOps

            self._direct = DirectOps(self)
        return self._direct

    def _need_direct(self) -> Any:
        if self.direct is None:
            raise OpError("loading and removing plug-ins needs Cubase 15.0.20 or newer (MIDI Remote API 1.3)")
        return self.direct

    # ------------------------------------------------------------ helpers --

    @property
    def nch(self) -> int:
        return int((self.c.hello or {}).get("nch", 64))

    @property
    def nout(self) -> int:
        return int((self.c.hello or {}).get("nout", 4))

    @property
    def npar(self) -> int:
        return int((self.c.hello or {}).get("npar", 64))

    def _set_raw(self, g: str, i: int, k: str, p: float, wait: float = 0.5) -> tuple[ValueRec | None, bool]:
        """Write a normalized value; returns (record, display_updated)."""
        key = (g, i, k)
        s0 = self.st.seq
        self.c.request("set", g=g, i=i, k=k, v=round(min(1.0, max(0.0, float(p))), 6))

        # Cubase sends the display string first and the process value ~10-20 ms
        # later, so wait for the process value before reading the state.
        def echoed() -> bool:
            r = self.st.values.get(key)
            return r is not None and r.pseq > s0

        def displayed() -> bool:
            r = self.st.values.get(key)
            return r is not None and r.dseq > s0

        self.c.wait_for(echoed, wait)
        self.c.wait_for(displayed, 0.08)
        rec = self.st.values.get(key)
        return rec, rec is not None and rec.dseq > s0

    def _seek(
        self, g: str, i: int, k: str, target: float,
        parse: Callable[[str | None], float | None], tol: float, max_iter: int = 16,
    ) -> tuple[float, float | None, int]:
        """Find the normalized value whose display is `target` (safeguarded secant).

        Starts from the current value so the control moves close to its
        destination instead of sweeping its range.
        """
        steps = 0

        def measure(p: float) -> float | None:
            nonlocal steps
            steps += 1
            rec, _ = self._set_raw(g, i, k, p)
            return parse(rec.d) if rec else None

        rec = self.st.value(g, i, k)
        p0 = rec.p if rec and rec.p is not None else 0.5
        v0 = parse(rec.d) if rec else None
        if v0 is None:
            v0 = measure(p0)
        if v0 is None:
            raise OpError(f"the display of {k!r} is not numeric ({_display(rec)!r})")
        if _finite(v0) and abs(v0 - target) <= tol:
            return p0, v0, 0

        step = 0.04 if (not _finite(v0) or v0 < target) else -0.04
        p1 = min(1.0, max(0.0, p0 + step))
        if p1 == p0:
            p1 = min(1.0, max(0.0, p0 - step))
        v1 = measure(p1)
        if v1 is None:
            raise OpError(f"the display of {k!r} stopped being numeric")

        direction = 1.0
        if _finite(v0) and _finite(v1) and v1 != v0:
            direction = 1.0 if (v1 - v0) * (p1 - p0) > 0 else -1.0
        lo, hi = 0.0, 1.0

        def bracket(p: float, v: float) -> None:
            nonlocal lo, hi
            if direction * (v - target) < 0:
                lo = max(lo, p)
            else:
                hi = min(hi, p)

        bracket(p0, v0)
        bracket(p1, v1)
        best = min((abs(v - target), p, v) for p, v in ((p0, v0), (p1, v1)))
        for n in range(max_iter):
            if _finite(v1) and abs(v1 - target) <= tol:
                break
            if hi - lo < 1e-5:
                break
            if n % 3 != 2 and _finite(v0) and _finite(v1) and v1 != v0:
                p2 = p1 - (v1 - target) * (p1 - p0) / (v1 - v0)
            else:
                p2 = (lo + hi) / 2
            if not lo < p2 < hi:
                p2 = (lo + hi) / 2
            p0, v0 = p1, v1
            p1 = p2
            v1 = measure(p1)
            if v1 is None:
                break
            bracket(p1, v1)
            best = min(best, (abs(v1 - target), p1, v1))
        if best[1] != p1:
            measure(best[1])
        return best[1], best[2], steps

    def _scan_text(self, g: str, i: int, k: str, wanted: str, points: int = 33) -> tuple[float, ValueRec | None]:
        """Sweep a discrete parameter to find the value that displays `wanted`."""
        original = self.st.value(g, i, k)
        p_orig = original.p if original and original.p is not None else None
        want = wanted.strip().casefold()
        seen: list[tuple[float, str]] = []
        for n in range(points):
            p = n / (points - 1)
            rec, _ = self._set_raw(g, i, k, p)
            seen.append((p, (rec.d or "") if rec else ""))
        hits = [p for p, d in seen if d.strip().casefold() == want] or [p for p, d in seen if want in d.casefold()]
        if not hits:
            if p_orig is not None:
                self._set_raw(g, i, k, p_orig)
            raise OpError(f"no value displays {wanted!r}", {"seen": sorted({d for _, d in seen})})
        rec, _ = self._set_raw(g, i, k, hits[len(hits) // 2])
        return hits[len(hits) // 2], rec

    # ----------------------------------------------------------- channels --

    def channel(self, g: str, i: int) -> dict[str, Any]:
        vol = self.st.value(g, i, "vol")
        db = parse_number(vol.d) if vol else None
        units = (vol.u or "") if vol else ""
        info: dict[str, Any] = {
            "position": i + 1,
            "kind": "track" if g == "ch" else "output",
            "name": self.st.title(g, i),
            "volume": _display(vol),
            # Cubase 14 reports fader dB as a bare number ("0.00", units ""); MIDI faders differ.
            "volume_db": db if _finite(db) and (not units or "db" in units.lower()) else None,
            "pan": _display(self.st.value(g, i, "pan")),
            "mute": _on(self.st.value(g, i, "mute")),
        }
        if g == "ch":
            info["solo"] = _on(self.st.value(g, i, "solo"))
            info["record_enable"] = _on(self.st.value(g, i, "rec"))
            info["monitor"] = _on(self.st.value(g, i, "mon"))
            info["selected"] = _on(self.st.value(g, i, "sel"))
        return info

    def list_channels(self, include_empty: bool = False) -> dict[str, Any]:
        tracks = [self.channel("ch", i) for i in range(self.nch) if include_empty or self.st.title("ch", i)]
        outputs = [self.channel("out", i) for i in range(self.nout) if include_empty or self.st.title("out", i)]
        if self.direct is not None and tracks:
            try:
                kinds = self.direct.channel_types([("ch", t["position"] - 1) for t in tracks if t["name"]])
                for t in tracks:
                    t["type"] = kinds.get(("ch", t["position"] - 1))
            except BridgeError:
                pass
        result: dict[str, Any] = {
            "tracks": tracks,
            "outputs": outputs,
            "selected_track": self.st.title("sel", 0) or None,
        }
        if all(self.st.title("ch", i) for i in range(self.nch)):
            result["note"] = f"All {self.nch} bank positions are used; channels beyond position {self.nch} are not visible."
        return result

    def resolve(self, spec: Any) -> ChannelRef:
        if isinstance(spec, bool) or spec is None:
            raise OpError("channel is required (name, 1-based position, or 'master')")
        pool = [("ch", i, self.st.title("ch", i)) for i in range(self.nch)]
        pool += [("out", i, self.st.title("out", i)) for i in range(self.nout)]
        pool = [x for x in pool if x[2]]
        if isinstance(spec, str):
            s = spec.strip()
            low = s.casefold()
            exact = [x for x in pool if x[2].casefold() == low]
            if len(exact) == 1:
                return ChannelRef(*exact[0])
            if len(exact) > 1:
                raise OpError(f"several channels are named {s!r}; use the position", [ChannelRef(*x).label() for x in exact])
            if low in MASTER_ALIASES:
                return ChannelRef("out", 0, self.st.title("out", 0) or "Main Out")
            m = re.fullmatch(r"out\s*(\d+)", low)
            if m:
                n = int(m.group(1))
                if not 1 <= n <= self.nout or not self.st.title("out", n - 1):
                    raise OpError(f"no output channel {n}")
                return ChannelRef("out", n - 1, self.st.title("out", n - 1))
            if not s.isdigit():
                part = [x for x in pool if low in x[2].casefold()]
                if len(part) == 1:
                    return ChannelRef(*part[0])
                raise OpError(
                    f"{'several' if part else 'no'} channels match {s!r}",
                    [ChannelRef(*x).label() for x in (part or pool)][:40],
                )
            spec = int(s)
        n = int(spec)
        if not 1 <= n <= self.nch:
            raise OpError(f"position {n} is outside 1..{self.nch}")
        name = self.st.title("ch", n - 1)
        if not name:
            raise OpError(f"no channel at position {n}")
        return ChannelRef("ch", n - 1, name)

    def _set_toggle(self, ref: ChannelRef, key: str, on: bool) -> dict[str, Any]:
        rec0 = self.st.value(ref.g, ref.i, key)
        if _on(rec0) == on:
            return {"ok": True, "was_already": True, "display": _display(rec0)}
        rec, shown = self._set_raw(ref.g, ref.i, key, 1.0 if on else 0.0)
        return {"ok": _on(rec) == on, "display": _display(rec), "confirmed_by_display": shown}

    def _set_volume_db(self, ref: ChannelRef, db: float) -> dict[str, Any]:
        rec = self.st.value(ref.g, ref.i, "vol")
        units = (rec.u or "") if rec else ""
        if units and "db" not in units.lower():
            raise OpError(f"this channel's volume is not in dB (display {_display(rec)!r}); use volume (0-1)")
        if db <= -120:
            rec, shown = self._set_raw(ref.g, ref.i, "vol", 0.0)
            return {"ok": True, "display": _display(rec), "confirmed_by_display": shown}
        p, value, steps = self._seek(ref.g, ref.i, "vol", db, parse_number, tol=0.05)
        rec = self.st.value(ref.g, ref.i, "vol")
        ok = _finite(value) and abs(value - db) <= 0.06
        out = {"ok": ok, "target_db": db, "display": _display(rec), "steps": steps}
        if not ok:
            out["error"] = f"closest reachable value is {_display(rec)}"
        return out

    def _set_pan(self, ref: ChannelRef, pan: float) -> dict[str, Any]:
        pan = max(-100.0, min(100.0, pan))
        rec = self.st.value(ref.g, ref.i, "pan")
        if rec is None or parse_pan(rec.d) is None:
            rec, shown = self._set_raw(ref.g, ref.i, "pan", (pan + 100) / 200)
            return {"ok": shown, "display": _display(rec), "note": "pan display not parseable; set linearly"}
        _, value, steps = self._seek(ref.g, ref.i, "pan", pan, parse_pan, tol=0.6)
        rec = self.st.value(ref.g, ref.i, "pan")
        return {"ok": value is not None and abs(value - pan) <= 1.0, "target": pan, "display": _display(rec), "steps": steps}

    def select(self, ref: ChannelRef) -> dict[str, Any]:
        if ref.g != "ch":
            raise OpError("only MixConsole channels can be selected (not output channels)")
        if _on(self.st.value("ch", ref.i, "sel")) and self.st.title("sel", 0) == ref.name:
            return {"ok": True, "was_already": True, "selected_track": ref.name}
        s0 = self.st.seq
        self._set_raw("ch", ref.i, "sel", 1.0)
        ok = self.c.wait_for(
            lambda: self.st.title("sel", 0) == ref.name and bool(_on(self.st.value("ch", ref.i, "sel"))), 1.5
        )
        self.c.settle(["is", "isp", "sel"], s0, first_ms=150)
        return {"ok": ok, "selected_track": self.st.title("sel", 0) or None}

    def set_channel(self, spec: Any, **fields: Any) -> dict[str, Any]:
        ref = self.resolve(spec)
        before = self.channel(ref.g, ref.i)
        changes: dict[str, Any] = {}
        if fields.get("volume_db") is not None:
            changes["volume_db"] = self._set_volume_db(ref, float(fields["volume_db"]))
        elif fields.get("volume") is not None:
            rec, shown = self._set_raw(ref.g, ref.i, "vol", float(fields["volume"]))
            changes["volume"] = {"ok": True, "display": _display(rec), "confirmed_by_display": shown}
        if fields.get("pan") is not None:
            changes["pan"] = self._set_pan(ref, float(fields["pan"]))
        for field, key in (("mute", "mute"), ("solo", "solo"), ("record_enable", "rec"), ("monitor", "mon")):
            if fields.get(field) is None:
                continue
            if ref.g == "out" and key != "mute":
                changes[field] = {"ok": False, "error": "not available on output channels"}
                continue
            changes[field] = self._set_toggle(ref, key, bool(fields[field]))
        if fields.get("select"):
            changes["select"] = self.select(ref)
        return {"channel": ref.label(), "before": before, "after": self.channel(ref.g, ref.i), "changes": changes}

    # ------------------------------------------------------------- meters --

    def meters(self) -> dict[str, Any]:
        out: dict[str, Any] = {"tracks": [], "outputs": []}
        for chunk in self.c.meters():
            g = chunk["g"]
            for j, (level, clip, shown) in enumerate(chunk["v"]):
                i = chunk["o"] + j
                name = self.st.title(g, i)
                if not name:
                    continue
                entry = {
                    "position": i + 1,
                    "name": name,
                    "level": level,
                    "level_display": shown,
                    "clipped": None if clip is None else clip >= 0.5,
                }
                out["tracks" if g == "ch" else "outputs"].append(entry)
        out["note"] = "level is Cubase's normalized meter value (0..1); play the project to see live levels"
        return out

    # ------------------------------------------------------------ inserts --

    def _viewer(self, spec: Any) -> tuple[str, ChannelRef]:
        ref = self.resolve(spec)
        if ref.g == "out":
            if ref.i != 0:
                raise OpError("insert access is available for the main output (output 1) only")
            return "io", ref
        sel = self.select(ref)
        if not sel["ok"]:
            raise OpError(f"could not select {ref.name!r} in Cubase", sel)
        return "is", ref

    def _plug(self, g: str) -> dict[str, Any]:
        plug = self.st.plugs.get(g) or {}
        return {"name": plug.get("name") or None, "vendor": plug.get("vendor") or None, "format": plug.get("fmt") or None}

    def _goto_slot(self, g: str, slot0: int) -> None:
        s0 = self.st.seq
        self.c.request("act", a=f"{g}_reset")
        if slot0 > 0:
            self.c.request("act", a=f"{g}_next", n=slot0)
        self.c.settle([g, g + "p"], s0, first_ms=180)

    def _slot_info(self, g: str, slot0: int) -> dict[str, Any]:
        plug = self._plug(g)
        if not plug["name"]:
            return {"slot": slot0 + 1, "plugin": None}
        return {
            "slot": slot0 + 1,
            "plugin": plug["name"],
            "vendor": plug["vendor"],
            "on": _on(self.st.value(g, 0, "on")),
            "bypass": _on(self.st.value(g, 0, "byp")),
        }

    def _scan_slots(self, g: str) -> list[dict[str, Any]]:
        slots = []
        for k in range(NSLOTS):
            s0 = self.st.seq
            self.c.request("act", a=f"{g}_reset" if k == 0 else f"{g}_next")
            self.c.settle([g], s0, first_ms=150, quiet_ms=70)
            slots.append(self._slot_info(g, k))
        return slots

    def list_inserts(self, spec: Any) -> dict[str, Any]:
        if self.direct is not None:
            return self.direct.list_inserts(spec)
        g, ref = self._viewer(spec)
        slots = self._scan_slots(g)
        return {"channel": ref.label(), "inserts": [s for s in slots if s["plugin"]], "empty_slots": [s["slot"] for s in slots if not s["plugin"]]}

    def _resolve_insert(self, g: str, ref: ChannelRef, insert: Any) -> int:
        if isinstance(insert, int) or (isinstance(insert, str) and insert.strip().isdigit()):
            n = int(insert)
            if not 1 <= n <= NSLOTS:
                raise OpError(f"insert slot must be 1..{NSLOTS}")
            return n - 1
        want = str(insert).strip().casefold()
        listing = [s for s in self._scan_slots(g) if s["plugin"]]
        exact = [s for s in listing if s["plugin"].casefold() == want]
        part = exact or [s for s in listing if want in s["plugin"].casefold()]
        if len(part) == 1:
            return part[0]["slot"] - 1
        raise OpError(f"{'several' if part else 'no'} inserts match {insert!r}", listing)

    def _load_params(
        self, g: str, slot0: int, stop: Callable[[list[dict[str, Any]]], bool] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        self._goto_slot(g, slot0)
        plug = self._plug(g)
        if not plug["name"]:
            raise OpError(f"insert slot {slot0 + 1} is empty")
        pg = g + "p"
        s0 = self.st.seq
        self.c.request("act", a=f"{pg}_reset")
        self.c.settle([pg], s0, first_ms=150)
        params: list[dict[str, Any]] = []
        for page in range(MAX_PARAM_PAGES):
            if page > 0:
                s0 = self.st.seq
                self.c.request("act", a=f"{pg}_next")
                if not self.c.settle([pg], s0, first_ms=220):
                    break
            named = 0
            for idx in range(self.npar):
                rec = self.st.value(pg, idx, "v")
                name = (rec.vt or "") if rec else ""
                if not name:
                    continue
                named += 1
                params.append({
                    "index": page * self.npar + idx + 1,
                    "name": name,
                    "value": rec.p,
                    "display": _display(rec),
                    "_slot": idx,
                    "_page": page,
                })
            if named < self.npar or (stop and stop(params)):
                break
        return plug, params

    @staticmethod
    def _public(params: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: v for k, v in p.items() if not k.startswith("_")} for p in params]

    def plugin_params(self, spec: Any, insert: Any, query: str | None = None, limit: int | None = None) -> dict[str, Any]:
        if self.direct is not None:
            return self.direct.plugin_params(spec, insert, query, limit)
        g, ref = self._viewer(spec)
        slot0 = self._resolve_insert(g, ref, insert)
        plug, params = self._load_params(g, slot0)
        return {"channel": ref.label(), "slot": slot0 + 1, "plugin": plug, "parameters": self._public(params)}

    @staticmethod
    def _find_param(params: list[dict[str, Any]], param: Any) -> dict[str, Any] | None:
        if isinstance(param, int) or (isinstance(param, str) and param.strip().isdigit()):
            n = int(param)
            return next((p for p in params if p["index"] == n), None)
        want = str(param).strip().casefold()
        exact = [p for p in params if p["name"].casefold() == want]
        if len(exact) == 1:
            return exact[0]
        part = [p for p in params if want in p["name"].casefold()]
        return part[0] if len(part) == 1 else None

    def set_plugin_param(self, spec: Any, insert: Any, param: Any, value: float | None = None, display: Any = None) -> dict[str, Any]:
        if self.direct is not None:
            return self.direct.set_plugin_param(spec, insert, param, value, display)
        if value is None and display is None:
            raise OpError("give value (0-1) or display (number in display units, or text)")
        g, ref = self._viewer(spec)
        slot0 = self._resolve_insert(g, ref, insert)
        plug, params = self._load_params(g, slot0, stop=lambda ps: self._find_param(ps, param) is not None)
        target = self._find_param(params, param)
        if target is None:
            raise OpError(f"parameter {param!r} not found (or ambiguous) on {plug['name']}", [p["name"] for p in params][:80])
        pg, idx = g + "p", target["_slot"]
        before = target["display"]
        if value is not None:
            rec, shown = self._set_raw(pg, idx, "v", float(value))
            result = {"ok": True, "confirmed_by_display": shown}
        else:
            numeric = None
            if isinstance(display, (int, float)) and not isinstance(display, bool):
                numeric = float(display)
            else:
                try:
                    numeric = float(str(display).strip())
                except ValueError:
                    numeric = None
            if numeric is not None:
                _, got, steps = self._seek(pg, idx, "v", numeric, parse_number, tol=max(abs(numeric) * 0.005, 0.005))
                result = {"ok": got is not None and abs(got - numeric) <= max(abs(numeric) * 0.01, 0.01), "steps": steps}
            else:
                self._scan_text(pg, idx, "v", str(display))
                result = {"ok": True}
            rec = self.st.value(pg, idx, "v")
        result.update({
            "channel": ref.label(), "slot": slot0 + 1, "plugin": plug["name"],
            "parameter": target["name"], "index": target["index"],
            "before": before, "after": _display(rec), "value": rec.p if rec else None,
        })
        return result

    def set_insert_state(self, spec: Any, insert: Any, on: bool | None = None, bypass: bool | None = None) -> dict[str, Any]:
        if self.direct is not None:
            return self.direct.set_insert_state(spec, insert, on, bypass)
        g, ref = self._viewer(spec)
        slot0 = self._resolve_insert(g, ref, insert)
        self._goto_slot(g, slot0)
        if not self._plug(g)["name"]:
            raise OpError(f"insert slot {slot0 + 1} is empty")
        changes = {}
        for field, key, wanted in (("on", "on", on), ("bypass", "byp", bypass)):
            if wanted is None:
                continue
            rec0 = self.st.value(g, 0, key)
            if _on(rec0) == wanted:
                changes[field] = {"ok": True, "was_already": True}
                continue
            rec, shown = self._set_raw(g, 0, key, 1.0 if wanted else 0.0)
            changes[field] = {"ok": _on(rec) == wanted, "confirmed_by_display": shown}
        return {"channel": ref.label(), **self._slot_info(g, slot0), "changes": changes}

    # ------------------------------------------- plug-in loading (Cubase 15) --

    def list_plugins(self, query: str = "", vendor: str | None = None, category: str | None = None, limit: int = 50) -> dict[str, Any]:
        return self._need_direct().list_plugins(query, vendor, category, limit)

    def load_plugin(self, spec: Any, plugin: str, slot: Any = None, vendor: str | None = None, replace: bool = False) -> dict[str, Any]:
        return self._need_direct().load_plugin(spec, plugin, slot, vendor, replace)

    def remove_plugin(self, spec: Any, insert: Any) -> dict[str, Any]:
        return self._need_direct().remove_plugin(spec, insert)

    def direct_access(self, action: str, **kw: Any) -> Any:
        return self._need_direct().raw(action, **kw)

    # ---------------------------------------------------------- transport --

    def transport(self) -> dict[str, Any]:
        tr = self.c.request("snap").get("tr") or {}
        flag = lambda k: _on(self.st.value("tr", 0, k))  # noqa: E731
        return {
            "playing": flag("play"),
            "recording": flag("rec"),
            "cycle": flag("cycle"),
            "metronome": flag("metro"),
            "tempo_bpm": tr.get("tempo") if tr.get("tempo") is not None else self.st.tempo,
            "position": tr.get("pos"),
            "position_format": tr.get("posFmt"),
            "secondary_position": tr.get("pos2"),
            "secondary_format": tr.get("pos2Fmt"),
            "cycle_left": tr.get("cycL"),
            "cycle_right": tr.get("cycR"),
        }

    def set_transport(
        self, action: str | None = None, tempo_bpm: float | None = None, position: str | None = None,
        cycle_left: str | None = None, cycle_right: str | None = None, confirm_record: bool = False,
    ) -> dict[str, Any]:
        results: dict[str, Any] = {}
        toggles = {
            "cycle_on": ("cycle", True), "cycle_off": ("cycle", False),
            "metronome_on": ("metro", True), "metronome_off": ("metro", False),
            "record_off": ("rec", False),
        }
        if action == "play":
            self._set_raw("tr", 0, "play", 1.0)
            ok = self.c.wait_for(lambda: bool(_on(self.st.value("tr", 0, "play"))), 1.0)
            results["action"] = {"ok": ok, "action": action}
        elif action == "stop":
            self._set_raw("tr", 0, "stop", 1.0)
            self._set_raw("tr", 0, "stop", 0.0)
            ok = self.c.wait_for(lambda: _on(self.st.value("tr", 0, "play")) is False, 1.0)
            results["action"] = {"ok": ok, "action": action}
        elif action == "record":
            if not confirm_record:
                raise OpError("record can overwrite takes; pass confirm_record=true when the user asked for recording")
            self._set_raw("tr", 0, "rec", 1.0)
            ok = self.c.wait_for(lambda: bool(_on(self.st.value("tr", 0, "rec"))), 1.0)
            results["action"] = {"ok": ok, "action": action}
        elif action in toggles:
            key, wanted = toggles[action]
            if _on(self.st.value("tr", 0, key)) != wanted:
                self._set_raw("tr", 0, key, 1.0 if wanted else 0.0)
            ok = self.c.wait_for(lambda: _on(self.st.value("tr", 0, key)) == wanted, 1.0)
            results["action"] = {"ok": ok, "action": action}
        elif action:
            raise OpError(f"unknown transport action {action!r}")

        if tempo_bpm is not None:
            bpm = float(tempo_bpm)
            s0 = self.st.seq
            self.c.request("tempo", bpm=bpm)
            ok = self.c.wait_for(
                lambda: self.st.tempo_seq > s0 and self.st.tempo is not None and abs(self.st.tempo - bpm) < 0.01, 1.0
            )
            results["tempo"] = {"ok": ok, "target": bpm, "now": self.st.tempo}
        for which, wanted in (("pos", position), ("cycL", cycle_left), ("cycR", cycle_right)):
            if wanted is None:
                continue
            self.c.request("time", which=which, s=str(wanted))
            time.sleep(0.15)
            results[which] = {"requested": wanted}
        results["state"] = self.transport()
        return results

    # ----------------------------------------------------------- commands --

    def run_command(self, name: str, confirm: bool = False) -> dict[str, Any]:
        entry, candidates = command_table.resolve(name)
        if entry is None:
            raise OpError(f"unknown or ambiguous command {name!r}", candidates)
        local_hash = command_table.table()["hash"]
        script_hash = (self.c.hello or {}).get("cmd_hash")
        if script_hash != local_hash:
            raise OpError(
                "the command table in Cubase's script differs from this server's; "
                "run `python -m outputs.generate_ai_bridge --install` and reload MIDI Remote scripts"
            )
        if entry["needs_confirm"] and not confirm:
            raise OpError(f"{entry['name']} can close, discard or delete things; pass confirm=true if the user asked for it", entry)
        self.c.request("cmd", i=entry["index"], h=local_hash)
        return {"command": entry, "sent": True, "note": "Cubase gives no completion feedback for commands"}

    # ------------------------------------------------------------- status --

    def status(self) -> dict[str, Any]:
        hello = self.c.request("hello")
        self.c.hello = hello
        named = [i for i in range(self.nch) if self.st.title("ch", i)]
        return {
            "connected": True,
            "ports": self.c.ports,
            "script_version": hello.get("ver"),
            "commands_in_script": hello.get("ncmd"),
            "command_table_matches": hello.get("cmd_hash") == command_table.table()["hash"],
            "transport_time_ready": bool(hello.get("mapping")),
            "named_tracks": len(named),
            "outputs": [self.st.title("out", i) for i in range(self.nout) if self.st.title("out", i)],
            "selected_track": self.st.title("sel", 0) or None,
            "script_errors": self.st.errors[-5:],
        }
