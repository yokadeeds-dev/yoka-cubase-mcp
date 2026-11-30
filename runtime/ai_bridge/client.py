"""
Ports, state cache and request/response for the AI Bridge.

The Cubase script pushes every value/title change it sees; BridgeState keeps
the latest of each, stamped with a global sequence number, so callers can
wait for "something changed after I sent X" without polling Cubase.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from runtime.ai_bridge import protocol

SETUP_HINT = (
    "Setup: create two loopMIDI ports named {to} and {frm}, install the script with "
    "`python -m outputs.generate_ai_bridge --install`, then enable 'KIStudio AIBridge' "
    "in Cubase (Studio > MIDI Remote Manager, or reload scripts)."
)


class BridgeError(RuntimeError):
    pass


class BridgeNotConnected(BridgeError):
    pass


class BridgeTimeout(BridgeError):
    pass


def setup_hint() -> str:
    return SETUP_HINT.format(to=protocol.PORT_TO_CUBASE, frm=protocol.PORT_FROM_CUBASE)


@dataclass
class ValueRec:
    p: float | None = None
    d: str | None = None
    u: str | None = None
    ot: str | None = None
    vt: str | None = None
    seq: int = 0
    pseq: int = 0
    dseq: int = 0
    tseq: int = 0


class BridgeState:
    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.seq = 0
        self.values: dict[tuple[str, int, str], ValueRec] = {}
        self.titles: dict[tuple[str, int], str] = {}
        self.title_seq: dict[tuple[str, int], int] = {}
        self.plugs: dict[str, dict[str, Any]] = {}
        self.pbanks: dict[str, str] = {}
        self.tempo: float | None = None
        self.tempo_seq = 0
        self.times: dict[str, dict[str, Any]] = {}
        self.acks: dict[int, dict[str, Any]] = {}
        self.chunks: dict[int, list[dict[str, Any]]] = {}
        self.ends: dict[int, str] = {}
        self.group_seq: dict[str, int] = {}
        self.group_time: dict[str, float] = {}
        self.online_seq = 0
        self.errors: list[str] = []

    def value(self, g: str, i: int, k: str) -> ValueRec | None:
        return self.values.get((g, i, k))

    def title(self, g: str, i: int) -> str:
        return self.titles.get((g, i), "")

    def _touch(self, g: str | None) -> None:
        if g:
            self.group_seq[g] = self.seq
            self.group_time[g] = time.monotonic()

    def apply(self, ev: dict[str, Any]) -> None:
        with self.cond:
            self.seq += 1
            t = ev.get("t")
            g = ev.get("g")
            if t == "v":
                rec = self.values.setdefault((g, int(ev["i"]), ev["k"]), ValueRec())
                rec.p, rec.d, rec.u = ev.get("p"), ev.get("d"), ev.get("u")
                rec.ot, rec.vt = ev.get("ot"), ev.get("vt")
                rec.seq = self.seq
                cause = ev.get("c")
                if cause == "p":
                    rec.pseq = self.seq
                elif cause == "d":
                    rec.dseq = self.seq
                elif cause == "t":
                    rec.tseq = self.seq
                self._touch(g)
            elif t == "title":
                key = (g, int(ev["i"]))
                self.titles[key] = ev.get("name") or ""
                self.title_seq[key] = self.seq
                self._touch(g)
            elif t == "plug":
                self.plugs[g] = {k: ev.get(k) for k in ("name", "vendor", "ver", "fmt")} | {"seq": self.seq}
                self._touch(g)
            elif t == "pbank":
                self.pbanks[g] = ev.get("title") or ""
                self._touch(g)
            elif t == "tempo":
                self.tempo = ev.get("bpm")
                self.tempo_seq = self.seq
                self._touch("tr")
            elif t == "time":
                self.times[ev.get("which")] = {"s": ev.get("s"), "fmt": ev.get("fmt"), "seq": self.seq}
                self._touch("tr")
            elif t == "ack":
                self.acks[int(ev.get("id", -1))] = ev
            elif t == "meters":
                self.chunks.setdefault(int(ev["id"]), []).append(ev)
            elif t == "row":
                self.chunks.setdefault(int(ev["id"]), []).append(ev.get("r"))
            elif t in ("dump_end", "meters_end", "rows_end"):
                self.ends[int(ev.get("id", -1))] = t
            elif t == "online":
                self.online_seq = self.seq
            elif t == "err":
                self.errors.append(str(ev.get("err")))
            self.cond.notify_all()


def _resolve_port(requested: str, available: list[str]) -> str:
    names = [n for n in available if n]
    if requested in names:
        return requested
    low = requested.lower()
    for pick in (
        [n for n in names if n.lower().startswith(low)],
        [n for n in names if low in n.lower()],
    ):
        if len(pick) == 1:
            return pick[0]
        if len(pick) > 1:
            raise BridgeNotConnected(f"several MIDI ports match {requested!r}: {pick}")
    raise BridgeNotConnected(f"MIDI port {requested!r} not found (available: {names}). {setup_hint()}")


class MidoTransport:
    def __init__(self, on_data: Callable[[Any], None]) -> None:
        import mido

        self._mido = mido
        out_name = _resolve_port(protocol.PORT_TO_CUBASE, mido.get_output_names())
        in_name = _resolve_port(protocol.PORT_FROM_CUBASE, mido.get_input_names())
        self._out = mido.open_output(out_name)
        try:
            self._in = mido.open_input(in_name, callback=lambda msg: msg.type == "sysex" and on_data(msg.data))
        except Exception:
            self._out.close()
            raise
        self.ports = {"to_cubase": out_name, "from_cubase": in_name}

    def send(self, data: tuple[int, ...]) -> None:
        self._out.send(self._mido.Message("sysex", data=data))

    def close(self) -> None:
        for port in (self._in, self._out):
            try:
                port.close()
            except Exception:
                pass


class BridgeClient:
    """One connection to the Cubase script. High-level callers hold `lock`."""

    def __init__(self, transport_factory: Callable[[Callable[[Any], None]], Any] | None = None) -> None:
        self.state = BridgeState()
        self._factory = transport_factory or MidoTransport
        self._transport: Any = None
        # Several clients (MCP server, test scripts) may share the ports; random
        # id ranges keep their acks apart.
        self._next_id = random.randrange(1, 1 << 30)
        self._id_lock = threading.Lock()
        self._synced_online = -1
        self.hello: dict[str, Any] | None = None
        self.lock = threading.RLock()

    # ---------------------------------------------------------- connection --

    def _on_data(self, data: Any) -> None:
        ev = protocol.decode(data)
        if ev is not None:
            self.state.apply(ev)

    @property
    def ports(self) -> dict[str, str]:
        return getattr(self._transport, "ports", {})

    def ensure(self) -> None:
        """Open ports, greet the script and load its cached state (once per script start)."""
        if self._transport is None:
            self._transport = self._factory(self._on_data)
            try:
                self.hello = self.request("hello", timeout=1.5)
            except BridgeTimeout:
                self.close()
                raise BridgeTimeout(
                    "The Cubase script did not answer. Is Cubase running and 'KIStudio AIBridge' "
                    f"active in the MIDI Remote Manager? {setup_hint()}"
                ) from None
            self._synced_online = -1
        if self._synced_online < self.state.online_seq or self._synced_online < 0:
            marker = self.state.online_seq
            if self._synced_online >= 0:
                # The script restarted (reload / new version): its capabilities may differ.
                self.hello = self.request("hello", timeout=1.5)
            self.dump()
            self._synced_online = max(marker, 0)

    def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
        self._transport = None

    def reset_state(self) -> None:
        """Forget everything cached (after switching projects) and reload it on the next ensure()."""
        self.close()
        self.state = BridgeState()
        self.hello = None
        self._synced_online = -1

    # ------------------------------------------------------------ requests --

    def send(self, op: str, **fields: Any) -> int:
        if self._transport is None:
            raise BridgeNotConnected("bridge is not connected")
        with self._id_lock:
            rid = self._next_id
            self._next_id += 1
        self._transport.send(protocol.encode({"op": op, "id": rid, **fields}))
        return rid

    def request(self, op: str, timeout: float = 1.0, **fields: Any) -> dict[str, Any]:
        rid = self.send(op, **fields)
        st = self.state
        with st.cond:
            if not st.cond.wait_for(lambda: rid in st.acks, timeout):
                raise BridgeTimeout(f"no answer from Cubase for {op!r}")
            ack = st.acks.pop(rid)
        if not ack.get("ok"):
            raise BridgeError(f"Cubase script rejected {op!r}: {ack.get('err')}")
        return ack

    def wait_for(self, pred: Callable[[], bool], timeout: float) -> bool:
        with self.state.cond:
            return self.state.cond.wait_for(pred, timeout)

    def dump(self, groups: list[str] | None = None, timeout: float = 6.0) -> None:
        fields = {"g": groups} if groups else {}
        rid = self.request("dump", **fields)["id"]
        st = self.state
        if not self.wait_for(lambda: st.ends.get(rid) == "dump_end", timeout):
            raise BridgeTimeout("state dump from Cubase did not finish")
        with st.cond:
            st.ends.pop(rid, None)

    def meters(self, timeout: float = 2.0) -> list[dict[str, Any]]:
        rid = self.request("meters")["id"]
        st = self.state
        if not self.wait_for(lambda: st.ends.get(rid) == "meters_end", timeout):
            raise BridgeTimeout("meter snapshot from Cubase did not finish")
        with st.cond:
            st.ends.pop(rid, None)
            return st.chunks.pop(rid, [])

    def rows(self, op: str, timeout: float = 4.0, **fields: Any) -> list[Any]:
        """Request answered with a stream of 'row' events (direct-access listings)."""
        rid = self.request(op, **fields)["id"]
        st = self.state
        if not self.wait_for(lambda: st.ends.get(rid) == "rows_end", timeout):
            raise BridgeTimeout(f"listing {op!r} from Cubase did not finish")
        with st.cond:
            st.ends.pop(rid, None)
            return st.chunks.pop(rid, [])

    def settle(
        self,
        groups: list[str],
        since_seq: int,
        first_ms: int = 200,
        quiet_ms: int = 90,
        max_ms: int = 1200,
    ) -> bool:
        """Wait until events in `groups` (newer than since_seq) stop arriving.

        Returns False if nothing arrived within first_ms (the host had nothing to
        change), True once the groups were quiet for quiet_ms after a change.
        """
        st = self.state
        start = time.monotonic()
        deadline = start + max_ms / 1000
        with st.cond:
            while True:
                now = time.monotonic()
                times = [st.group_time[g] for g in groups if st.group_seq.get(g, 0) > since_seq]
                if not times:
                    if now - start >= first_ms / 1000:
                        return False
                    wait = start + first_ms / 1000 - now
                else:
                    newest = max(times)
                    if now - newest >= quiet_ms / 1000 or now >= deadline:
                        return True
                    wait = newest + quiet_ms / 1000 - now
                st.cond.wait(max(0.005, min(wait, deadline - now)))
