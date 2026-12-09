"""Board + LoadCase -> ngspice netlist.

Mapping rules (see docs/notes/circuit.md for the full list):
  * nets -> nodes: ground nets (GND, 0, every Supply.ground_net) -> node 0; others sanitised
    to ``n_<name>`` (unique).  `.options rshunt` (default 1e12 ohm) keeps floating nets solvable.
  * resistor/capacitor/inductor from resistance_ohm / capacitance_f / inductance_h or the
    value text ("10k", "100n"); inductor dcr_ohm adds a series resistor; fuse -> resistance_ohm
    (default 10 mOhm).
  * diode/LED/BJT/MOSFET: params spice_model (a .model/.subckt text, or a path to include) and
    spice_subckt (name) are used if given; else the generic models of ``models.py``.
  * regulator_linear: Vout = min(vout_v, Vin - dropout_v) behavioural source, Iin = Iout + Iq.
  * regulator_buck: Vout = vout_v behavioural source, Pin = Pout/efficiency + Vin*Iq.
  * mcu/ic/other with quiescent_a / current_a / power_w and a supply net: current sink.
  * connectors / test points: nothing to model (their pins are already nets).
  * LoadCase.supplies -> V sources; LoadCase.loads -> I / R / constant-power sources.
  * Every pin of an active device (diode, LED, MOSFET, BJT, regulator, IC sink, subckt) gets a
    0 V ammeter so its dissipation is computed exactly as sum(V_pin * I_into_pin).
Anything that cannot be modelled is returned in ``unmodelled`` with the reason.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from ..model import Board, Component, LoadCase
from . import models as M
from .parts import (Params, mosfet_state, infer_kind, is_ground, known_voltages, ground_nets,
                    regulator_roles, regulator_vout, resolve_endpoint, resolve_roles,
                    supply_net_of)


@dataclass
class DeviceRecord:
    ref: str
    kind: str
    model: str                                       # short description of the model used
    terminals: dict[str, tuple[str, str]] = field(default_factory=dict)  # role -> (node, ammeter)
    resistors: list[tuple[str, str, float]] = field(default_factory=list)  # passive (n1, n2, R)
    info: dict = field(default_factory=dict)


@dataclass
class NetlistBuild:
    text: str
    node_of: dict[str, str]                          # net -> node
    devices: dict[str, DeviceRecord]
    unmodelled: list[dict]                           # {"ref", "kind", "reason"}
    supplies: list[dict]                             # {"name", "net", "node", "vsrc", "voltage_v", ...}
    loads: list[dict]                                # {"name", "kind", "n1", "n2", "element"...}
    assumptions: list[str]
    notes: list[str]


def _san(s: str) -> str:
    out = re.sub(r"[^A-Za-z0-9_]", "_", s.replace("+", "p").replace("-", "m"))
    return out or "x"


class _Builder:
    def __init__(self, board: Board, load: LoadCase, options: dict):
        self.b = board
        self.lc = load
        self.opt = options
        self.gnds = ground_nets(board, load, options.get("ground_nets"))
        self.kv = known_voltages(board, load, self.gnds)
        self.node_of: dict[str, str] = {}
        self._used_nodes: set[str] = {"0"}
        self.lines: list[str] = []
        self.models: dict[str, str] = {}
        self.includes: list[str] = []
        self.devices: dict[str, DeviceRecord] = {}
        self.unmodelled: list[dict] = []
        self.supplies: list[dict] = []
        self.loads: list[dict] = []
        self.assumptions: list[str] = []
        self.notes: list[str] = []
        self._names: set[str] = set()
        self.mode = options.get("mode", "full")

    # ------------------------------------------------------------------ helpers
    def node(self, net: str | None, ref: str = "", pin: str = "") -> str:
        if not net:
            n = self._unique(f"nc_{_san(ref)}_{_san(pin)}")
            return n
        if net in self.node_of:
            return self.node_of[net]
        if is_ground(net, self.gnds):
            self.node_of[net] = "0"
            return "0"
        n = self._unique("n_" + _san(net.lstrip("/")))
        self.node_of[net] = n
        return n

    def _unique(self, base: str) -> str:
        n = base.lower()
        i = 1
        while n in self._used_nodes:
            i += 1
            n = f"{base.lower()}_{i}"
        self._used_nodes.add(n)
        return n

    def name(self, letter: str, ref: str, suffix: str = "") -> str:
        base = f"{letter}_{_san(ref)}" + (f"_{_san(suffix)}" if suffix else "")
        n = base
        i = 1
        while n.lower() in self._names:
            i += 1
            n = f"{base}_{i}"
        self._names.add(n.lower())
        return n

    def ammeter(self, ref: str, role: str, ext_node: str) -> tuple[str, str]:
        """Insert a 0 V source ext -> internal node; returns (internal_node, vsource_name)."""
        vname = self.name("Vam", ref, role)
        inner = self._unique(f"i_{_san(ref)}_{_san(role)}")
        self.lines.append(f"{vname} {ext_node} {inner} DC 0")
        return inner, vname.lower()

    def pin_net(self, comp: Component, pin: str) -> str | None:
        return comp.pins.get(pin)

    def tj(self, ref: str) -> float:
        return float(self.lc.temperatures_c.get(ref, self.lc.ambient_c))

    def skip(self, comp: Component, kind: str, reason: str):
        self.unmodelled.append({"ref": comp.ref, "kind": kind, "reason": reason})

    def add_model_text(self, comp: Component, text: str) -> None:
        t = str(text).strip()
        if "\n" not in t and os.path.isfile(t):
            if t not in self.includes:
                self.includes.append(t)
        else:
            key = f"__user_{comp.ref}"
            self.models[key] = t

    @staticmethod
    def model_name_from(text: str) -> str | None:
        m = re.search(r"^\s*\.model\s+(\S+)", str(text), re.IGNORECASE | re.MULTILINE)
        return m.group(1) if m else None

    # ------------------------------------------------------------------ components
    def add_component(self, comp: Component) -> None:
        kind = infer_kind(comp)
        p = Params.of(comp, self.lc)
        if p.get("spice_subckt"):
            return self.add_subckt(comp, kind, p)
        fn = {
            "resistor": self.add_resistor, "fuse": self.add_resistor,
            "capacitor": self.add_capacitor, "inductor": self.add_inductor,
            "diode": self.add_diode, "led": self.add_diode, "mosfet": self.add_mosfet,
            "bjt": self.add_bjt, "regulator_linear": self.add_regulator,
            "regulator_buck": self.add_regulator, "mcu": self.add_sink, "ic": self.add_sink,
            "other": self.add_sink, "connector": None,
        }.get(kind, self.add_sink)
        if fn is None:
            return
        fn(comp, kind, p)

    def two_pins(self, comp: Component, kind: str):
        r = resolve_roles(comp, ["1", "2"], kind)
        if not r:
            return None
        return self.node(comp.pins[r["1"]], comp.ref, r["1"]), self.node(comp.pins[r["2"]], comp.ref, r["2"])

    def add_resistor(self, comp, kind, p):
        nodes = self.two_pins(comp, kind)
        r = p.get("resistance_ohm")
        r = float(r) if r is not None else M.parse_value(comp.value)
        if r is None and kind == "fuse":
            r = M.DEFAULT_FUSE_R
            self.assumptions.append(f"{comp.ref}: fuse resistance not given, assumed {r*1e3:g} mOhm")
        if nodes is None or r is None:
            return self.skip(comp, kind, "needs 2 pins and resistance_ohm / a parsable value")
        if r <= 0:
            r = 1e-6
        if nodes[0] == nodes[1]:
            return
        self.lines.append(f"{self.name('R', comp.ref)} {nodes[0]} {nodes[1]} {r:.9g}")
        self.devices[comp.ref] = DeviceRecord(comp.ref, kind, f"R={r:g}", resistors=[(nodes[0], nodes[1], r)])

    def add_capacitor(self, comp, kind, p):
        nodes = self.two_pins(comp, kind)
        c = p.get("capacitance_f")
        c = float(c) if c is not None else M.parse_value(comp.value)
        if nodes is None or c is None:
            return self.skip(comp, kind, "needs 2 pins and capacitance_f / a parsable value")
        if nodes[0] == nodes[1]:
            return
        ic = f" IC={p['ic_v']}" if "ic_v" in p else ""
        self.lines.append(f"{self.name('C', comp.ref)} {nodes[0]} {nodes[1]} {c:.9g}{ic}")
        self.devices[comp.ref] = DeviceRecord(comp.ref, kind, f"C={c:g}")

    def add_inductor(self, comp, kind, p):
        nodes = self.two_pins(comp, kind)
        l = p.get("inductance_h")
        l = float(l) if l is not None else M.parse_value(comp.value)
        if nodes is None or l is None:
            return self.skip(comp, kind, "needs 2 pins and inductance_h / a parsable value")
        if nodes[0] == nodes[1]:
            return
        dcr = float(p.get("dcr_ohm", 0.0))
        rec = DeviceRecord(comp.ref, kind, f"L={l:g} DCR={dcr:g}")
        a, b = nodes
        if dcr > 0:
            mid = self._unique(f"i_{_san(comp.ref)}_dcr")
            self.lines.append(f"{self.name('R', comp.ref, 'dcr')} {a} {mid} {dcr:.9g}")
            rec.resistors.append((a, mid, dcr))
            a = mid
        ic = f" IC={p['ic_a']}" if "ic_a" in p else ""
        self.lines.append(f"{self.name('L', comp.ref)} {a} {b} {l:.9g}{ic}")
        self.devices[comp.ref] = rec

    def add_diode(self, comp, kind, p):
        r = resolve_roles(comp, ["A", "K"], kind)
        if not r or r["A"] not in comp.pins or r["K"] not in comp.pins:
            return self.skip(comp, kind, "cannot identify anode/cathode pins (give params pinmap)")
        a = self.node(comp.pins[r["A"]], comp.ref, r["A"])
        k = self.node(comp.pins[r["K"]], comp.ref, r["K"])
        if p.get("spice_model"):
            self.add_model_text(comp, p["spice_model"])
            mname = self.model_name_from(p["spice_model"]) or p.get("spice_model_name")
            if not mname:
                return self.skip(comp, kind, "spice_model given but no .model name found")
            desc = f"user model {mname}"
        else:
            mname = f"D_{_san(comp.ref)}"
            self.models[mname] = M.diode_model_card(mname, p, led=(kind == "led"))
            dp = M.diode_params(p, kind == "led")
            desc = (f"Shockley IS={dp['is']:.3e} N={dp['n']:g} RS={dp['rs']:g}" +
                    (f" (fitted to Vf={dp['vf']:g} V @ {dp['i_test']:g} A)" if dp["fitted"] else
                     " (generic 1N4148-like)"))
        ia, va = self.ammeter(comp.ref, "A", a)
        ik, vk = self.ammeter(comp.ref, "K", k)
        self.lines.append(f"{self.name('D', comp.ref)} {ia} {ik} {mname} TEMP={self.tj(comp.ref):g}")
        self.devices[comp.ref] = DeviceRecord(comp.ref, kind, desc,
                                              terminals={"A": (a, va), "K": (k, vk)})

    def add_mosfet(self, comp, kind, p):
        r = resolve_roles(comp, ["D", "G", "S"], kind)
        if not r or any(r[x] not in comp.pins for x in "DGS"):
            return self.skip(comp, kind, "cannot identify D/G/S pins (give params pinmap)")
        d = self.node(comp.pins[r["D"]], comp.ref, r["D"])
        g = self.node(comp.pins[r["G"]], comp.ref, r["G"])
        s = self.node(comp.pins[r["S"]], comp.ref, r["S"])
        pch = str(p.get("polarity", p.get("channel", "n"))).lower().startswith("p")
        tj = self.tj(comp.ref)
        model_kind = (self.opt.get("mosfet_model") or p.get("mosfet_model") or "switch").lower()
        if p.get("spice_model"):
            model_kind = "user"
        rec = DeviceRecord(comp.ref, kind, "")
        idd, vd = self.ammeter(comp.ref, "D", d)
        iss, vs = self.ammeter(comp.ref, "S", s)
        rec.terminals = {"D": (d, vd), "S": (s, vs)}
        if model_kind == "switch":
            state = mosfet_state(comp, self.lc, self.opt)
            if "rds_on_ohm" not in p:
                self.assumptions.append(f"{comp.ref}: rds_on_ohm missing, assumed 10 mOhm")
            rds = M.rds_on_at(p, tj)
            rval = rds if state == "on" else float(p.get("r_off_ohm", M.DEFAULT_R_OFF))
            self.lines.append(f"{self.name('R', comp.ref, 'ds')} {idd} {iss} {rval:.9g}")
            self.models["DBODY_GENERIC"] = M.BODY_DIODE_CARD
            if pch:
                self.lines.append(f"{self.name('D', comp.ref, 'body')} {idd} {iss} DBODY_GENERIC")
            else:
                self.lines.append(f"{self.name('D', comp.ref, 'body')} {iss} {idd} DBODY_GENERIC")
            rec.model = (f"switch {state}: R={rval:.4g} ohm (Rds(on) {rds:.4g} ohm at Tj={tj:g} degC)"
                         f" + body diode")
            rec.info = {"state": state, "rds_on_ohm_at_tj": rds, "tj_c": tj}
        else:
            ig, vg = self.ammeter(comp.ref, "G", g)
            rec.terminals["G"] = (g, vg)
            if model_kind == "user":
                self.add_model_text(comp, p["spice_model"])
                mname = self.model_name_from(p["spice_model"]) or p.get("spice_model_name")
                if not mname:
                    return self.skip(comp, kind, "spice_model given but no .model name found")
                rec.model = f"user model {mname}"
            else:
                mname = f"M_{_san(comp.ref)}"
                self.models[mname] = M.mosfet_level1_card(mname, p, tj, pch)
                rec.model = f"level-1 fitted to Rds(on)={M.rds_on_at(p, tj):.4g} ohm at Tj={tj:g}"
            self.lines.append(f"{self.name('M', comp.ref)} {idd} {ig} {iss} {iss} {mname}")
        self.devices[comp.ref] = rec

    def add_bjt(self, comp, kind, p):
        r = resolve_roles(comp, ["C", "B", "E"], kind)
        if not r or any(r[x] not in comp.pins for x in "CBE"):
            return self.skip(comp, kind, "cannot identify C/B/E pins (give params pinmap)")
        nodes = {x: self.node(comp.pins[r[x]], comp.ref, r[x]) for x in "CBE"}
        pnp = str(p.get("polarity", "npn")).lower().startswith("p")
        if p.get("spice_model"):
            self.add_model_text(comp, p["spice_model"])
            mname = self.model_name_from(p["spice_model"]) or p.get("spice_model_name")
            if not mname:
                return self.skip(comp, kind, "spice_model given but no .model name found")
            desc = f"user model {mname}"
        else:
            mname = "QPNP_GENERIC" if pnp else "QNPN_GENERIC"
            self.models[mname] = M.bjt_card(mname, pnp)
            desc = "generic 2N3906-like" if pnp else "generic 2N3904-like"
        rec = DeviceRecord(comp.ref, kind, desc)
        inner = {}
        for x in "CBE":
            inner[x], vn = self.ammeter(comp.ref, x, nodes[x])
            rec.terminals[x] = (nodes[x], vn)
        self.lines.append(f"{self.name('Q', comp.ref)} {inner['C']} {inner['B']} {inner['E']} {mname} "
                          f"TEMP={self.tj(comp.ref):g}")
        self.devices[comp.ref] = rec

    def add_regulator(self, comp, kind, p):
        roles = regulator_roles(comp, self.gnds, self.kv)
        vout = regulator_vout(comp)
        if roles is None or vout is None:
            return self.skip(comp, kind, "needs vout_v and identifiable in/out/gnd (pinmap or net names)")
        n = {r: self.node(roles[r], comp.ref, r) for r in ("in", "out", "gnd")}
        rec = DeviceRecord(comp.ref, kind, "")
        inner = {}
        for r in ("in", "out", "gnd"):
            inner[r], vn = self.ammeter(comp.ref, r, n[r])
            rec.terminals[r] = (n[r], vn)
        iq = float(p.get("quiescent_a", 0.0))
        out_v = rec.terminals["out"][1]
        vin = f"V({inner['in']},{inner['gnd']})"
        # I(Vam_out) = current from the out net into the regulator; output current = -that
        iout = f"(-I({out_v}))"
        if kind == "regulator_linear":
            do = float(p.get("dropout_v", 0.0))
            self.lines.append(f"{self.name('B', comp.ref, 'out')} {inner['out']} {inner['gnd']} "
                              f"V=min({vout:g}, max({vin}-{do:g}, 0))")
            self.lines.append(f"{self.name('B', comp.ref, 'in')} {inner['in']} {inner['gnd']} "
                              f"I=max({iout},0)+{iq:g}")
            rec.model = f"linear: Vout=min({vout:g}, Vin-{do:g}), Iin=Iout+{iq:g}"
        else:
            eff = float(p.get("efficiency", 0.9))
            if "efficiency" not in p:
                self.assumptions.append(f"{comp.ref}: buck efficiency not given, assumed 90 %")
            self.lines.append(f"{self.name('B', comp.ref, 'out')} {inner['out']} {inner['gnd']} V={vout:g}")
            self.lines.append(f"{self.name('B', comp.ref, 'in')} {inner['in']} {inner['gnd']} "
                              f"I=max({vout:g}*{iout},0)/{eff:g}/max({vin},0.5)+{iq:g}")
            rec.model = f"buck: Vout={vout:g}, Pin=Pout/{eff:g} + Vin*{iq:g}"
        rec.info = {"vout_v": vout, "quiescent_a": iq, "nets": roles}
        self.devices[comp.ref] = rec

    def add_sink(self, comp, kind, p):
        """ICs / MCUs / anything with a fixed current or power draw from its supply."""
        if self.mode == "idle":
            cur = p.get("quiescent_a", p.get("idle_current_a"))
            pw = p.get("idle_power_w")
        else:
            cur = p.get("current_a", p.get("quiescent_a"))
            pw = p.get("power_w") if cur is None else None
        if cur is None and pw is None:
            if kind in ("other",) and not comp.pins:
                return
            return self.skip(comp, kind, "no electrical model: give current_a/quiescent_a/power_w "
                                         "(or spice_subckt)")
        sup = supply_net_of(comp, self.gnds, self.kv)
        gnd = next((n for n in comp.pins.values() if n and is_ground(n, self.gnds)), None)
        if sup is None:
            return self.skip(comp, kind, "cannot identify its supply net (give params supply_net)")
        a = self.node(sup)
        g = self.node(gnd) if gnd else "0"
        ia, va = self.ammeter(comp.ref, "vdd", a)
        rec = DeviceRecord(comp.ref, kind, "", terminals={"vdd": (a, va)})
        if g != "0":
            ig, vg = self.ammeter(comp.ref, "gnd", g)
            rec.terminals["gnd"] = (g, vg)
        else:
            ig = "0"
        if cur is not None:
            self.lines.append(f"{self.name('I', comp.ref)} {ia} {ig} DC {float(cur):.9g}")
            rec.model = f"current sink {float(cur):g} A from {sup}"
        else:
            self.lines.append(f"{self.name('B', comp.ref)} {ia} {ig} "
                              f"I={float(pw):g}*V({ia},{ig})/max(V({ia},{ig})*V({ia},{ig}),0.01)")
            rec.model = f"constant power {float(pw):g} W from {sup}"
        self.devices[comp.ref] = rec

    def add_subckt(self, comp, kind, p):
        name = p["spice_subckt"]
        if p.get("spice_model"):
            self.add_model_text(comp, p["spice_model"])
        order = p.get("subckt_pins") or sorted(comp.pins, key=lambda s: (not str(s).isdigit(), int(s) if str(s).isdigit() else 0, str(s)))
        rec = DeviceRecord(comp.ref, kind, f"user subckt {name}")
        nodes = []
        for pin in order:
            pin = str(pin)
            ext = self.node(comp.pins.get(pin), comp.ref, pin)
            inner, vn = self.ammeter(comp.ref, pin, ext)
            rec.terminals[pin] = (ext, vn)
            nodes.append(inner)
        self.lines.append(f"{self.name('X', comp.ref)} {' '.join(nodes)} {name}")
        self.devices[comp.ref] = rec

    # ------------------------------------------------------------------ load case
    def add_supplies(self):
        for i, s in enumerate(self.lc.supplies):
            net = resolve_endpoint(self.b, s.at) if s.at else s.net
            gnet = resolve_endpoint(self.b, s.ground_at) if s.ground_at else s.ground_net
            net = net or s.net
            if s.at and net != s.net:
                self.notes.append(f"supply {s.net} applied at {s.at} (net {net})")
            pos = self.node(net)
            neg = self.node(gnet or "GND") if gnet else "0"
            vname = self.name("Vsup", str(i), _san(s.net))
            self.lines.append(f"{vname} {pos} {neg} DC {s.voltage_v:g}")
            self.supplies.append({"name": vname.lower(), "net": s.net, "node": pos,
                                  "voltage_v": float(s.voltage_v),
                                  "current_limit_a": s.current_limit_a})

    def add_loads(self):
        for i, ld in enumerate(self.lc.loads):
            a_net = resolve_endpoint(self.b, ld.source)
            b_net = resolve_endpoint(self.b, ld.sink)
            if a_net is None or b_net is None:
                self.unmodelled.append({"ref": f"load:{ld.name}", "kind": "load",
                                        "reason": f"cannot resolve endpoints {ld.source}/{ld.sink}"})
                continue
            a, b = self.node(a_net), self.node(b_net)
            if self.mode == "idle":
                self.notes.append(f"load {ld.name} disconnected (idle mode)")
                continue
            ia, vam = self.ammeter(f"load{i}", "src", a)
            info = {"name": ld.name, "n1": a, "n2": b, "source_net": a_net, "sink_net": b_net,
                    "ammeter": vam}
            a = ia
            if ld.current_a is not None:
                el = self.name("Iload", str(i), ld.name)
                self.lines.append(f"{el} {a} {b} DC {ld.current_a:.9g}")
                info.update(kind="current", element=el.lower(), value=ld.current_a)
            elif ld.resistance_ohm is not None:
                el = self.name("Rload", str(i), ld.name)
                self.lines.append(f"{el} {a} {b} {ld.resistance_ohm:.9g}")
                info.update(kind="resistance", element=el.lower(), value=ld.resistance_ohm)
            elif ld.power_w is not None:
                el = self.name("Bload", str(i), ld.name)
                self.lines.append(f"{el} {a} {b} I={ld.power_w:g}*V({a},{b})/max(V({a},{b})*V({a},{b}),0.01)")
                info.update(kind="power", element=el.lower(), value=ld.power_w)
            else:
                continue
            self.loads.append(info)


def build_netlist(board: Board, load: LoadCase, options: dict | None = None,
                  analysis: str = ".op") -> NetlistBuild:
    opt = dict(options or {})
    bl = _Builder(board, load, opt)
    for c in board.components:
        try:
            bl.add_component(c)
        except (ValueError, TypeError, KeyError) as e:
            bl.skip(c, infer_kind(c), f"bad parameters: {e}")
    bl.add_supplies()
    bl.add_loads()
    head = [f"* boardsim netlist for {board.name} / load case {load.name}",
            f".options TNOM=25 rshunt={float(opt.get('rshunt', 1e12)):g}"
            + (" " + opt["spice_options"] if opt.get("spice_options") else ""),
            f".temp {load.ambient_c:g}"]
    for inc in bl.includes:
        head.append(f'.include "{inc}"')
    body = head + sorted(set(bl.models.values()), key=str) + bl.lines + [analysis, ".end", ""]
    bl.assumptions.insert(0, "ngspice TNOM=25 degC; circuit temperature = ambient; per-device "
                             "TEMP = load.temperatures_c where known")
    return NetlistBuild(text="\n".join(body), node_of=bl.node_of, devices=bl.devices,
                        unmodelled=bl.unmodelled, supplies=bl.supplies, loads=bl.loads,
                        assumptions=bl.assumptions, notes=bl.notes)
