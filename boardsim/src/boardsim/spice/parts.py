"""Part classification, pin-role resolution and net helpers shared by Circuit and Power.

Nothing here needs ngspice.  Pin roles (e.g. a MOSFET's D/G/S) are resolved in this order:
  1. ``params["pinmap"]`` = {role: pin}, e.g. {"G": "1", "S": "2", "D": "3"}
  2. pins whose *name* is the role (``Component.pins`` keys such as "D", "G", "S", "VIN")
  3. package defaults (documented per kind below), KiCad conventions:
       MOSFET: TO-220/TO-247/TO-252(DPAK)/TO-263(D2PAK)/TO-251 -> 1=G 2=D 3=S;
               anything else (SOT-23 "Q_NMOS_GSD") -> 1=G 2=S 3=D;
               8-pin power packages (SO-8, PowerPAK, DFN) -> 1-3=S, 4=G, 5-8=D
       BJT:    SOT-23 KiCad "Q_NPN_BEC" -> 1=B 2=E 3=C; TO-92 -> 1=E 2=B 3=C
       Diode/LED: KiCad -> 1=K (cathode) 2=A (anode)
       Two-terminal passives: the two pins in sorted order.
  4. Regulators: by net names (ground net -> gnd; supply / highest-voltage net -> in; net whose
     voltage (from its name, e.g. "+3V3") matches vout_v -> out).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..model import Board, Component, LoadCase
from .models import parse_value

KINDS = ("resistor", "capacitor", "inductor", "diode", "mosfet", "bjt", "regulator_linear",
         "regulator_buck", "mcu", "ic", "connector", "led", "fuse", "other")

_GROUND_NAMES = {"gnd", "0", "ground"}

ROLE_ALIASES = {
    "D": ("D", "DRAIN"), "G": ("G", "GATE"), "S": ("S", "SOURCE"),
    "C": ("C", "COLLECTOR"), "B": ("B", "BASE"), "E": ("E", "EMITTER"),
    "A": ("A", "ANODE", "+"), "K": ("K", "CATHODE", "-"),
    "in": ("VIN", "IN", "VI", "VCC_IN", "PVIN"),
    "out": ("VOUT", "OUT", "VO", "OUTPUT"),
    "gnd": ("GND", "VSS", "GND/ADJ", "PGND", "AGND", "EP", "PAD"),
}


def norm_net(net: str) -> str:
    return (net or "").strip().lstrip("/")


def ground_nets(board: Board, load: LoadCase, extra: list[str] | None = None) -> set[str]:
    g = {n for n in board.nets if norm_net(n).lower() in _GROUND_NAMES}
    g |= {s.ground_net for s in load.supplies if s.ground_net}
    for x in extra or []:
        g.add(x)
    if not board.nets:
        g.add("GND")
    return g


def is_ground(net: str, gnds: set[str]) -> bool:
    return net in gnds or norm_net(net).lower() in _GROUND_NAMES or norm_net(net) in {
        norm_net(x) for x in gnds}


def net_voltage_from_name(net: str) -> float | None:
    """'+12V' -> 12, '3V3' -> 3.3, '+5V_USB' -> 5, '-12V' -> -12, 'VBUS' -> 5; else None."""
    s = norm_net(net).upper()
    if s == "VBUS":
        return 5.0
    m = re.search(r"(?:^|[^A-Z0-9.])?([+-]?)(\d+)V(\d+)", s)
    if m and re.search(r"\d+V\d+", s):
        v = float(f"{m.group(2)}.{m.group(3)}")
        return -v if m.group(1) == "-" else v
    m = re.search(r"([+-]?)(\d+(?:\.\d+)?)V(?![A-Z0-9])", s)
    if m:
        v = float(m.group(2))
        return -v if m.group(1) == "-" else v
    return None


def infer_kind(comp: Component) -> str:
    k = comp.params.get("kind")
    if k:
        return str(k).lower()
    p = comp.params
    ref = re.match(r"[A-Za-z]+", comp.ref or "")
    pre = ref.group(0).upper() if ref else ""
    if "rds_on_ohm" in p:
        return "mosfet"
    if pre in ("R", "RV", "RN", "RS"):
        return "resistor"
    if pre == "C":
        return "capacitor"
    if pre in ("L", "FB"):
        return "inductor"
    if pre in ("LED",):
        return "led"
    if pre == "D":
        return "led" if "LED" in (comp.value or "").upper() else "diode"
    if pre in ("J", "P", "CN", "X", "TP", "H", "MH", "SW", "BT"):
        return "connector"
    if pre == "F":
        return "fuse"
    if pre == "Q":
        return "other"
    if pre in ("U", "IC"):
        return "ic"
    return "other"


def resolve_roles(comp: Component, roles: list[str], kind: str) -> dict[str, str] | None:
    """{role: pin} or None if the roles cannot be determined."""
    pm = comp.params.get("pinmap")
    if isinstance(pm, dict) and all(r in pm for r in roles):
        return {r: str(pm[r]) for r in roles}
    by_name = {str(p).upper(): p for p in comp.pins}
    found = {}
    for r in roles:
        for alias in ROLE_ALIASES.get(r, (r,)):
            if alias.upper() in by_name:
                found[r] = by_name[alias.upper()]
                break
    if len(found) == len(roles):
        return found
    pins = sorted(comp.pins, key=_pin_sort_key)
    pkg = f"{comp.params.get('package', '')} {comp.footprint}".upper()
    if kind == "mosfet":
        if len(pins) >= 8 and all(str(i) in comp.pins for i in range(1, 9)):
            return {"G": "4", "S": "1", "D": "5"}
        if all(str(i) in comp.pins for i in (1, 2, 3)):
            if re.search(r"TO-?220|TO-?247|TO-?252|TO-?263|DPAK|TO-?251|IPAK|TO-?3P", pkg):
                return {"G": "1", "D": "2", "S": "3"}
            return {"G": "1", "S": "2", "D": "3"}
        return None
    if kind == "bjt":
        if all(str(i) in comp.pins for i in (1, 2, 3)):
            if "TO-92" in pkg or "TO92" in pkg:
                return {"E": "1", "B": "2", "C": "3"}
            return {"B": "1", "E": "2", "C": "3"}
        return None
    if kind in ("diode", "led"):
        if "1" in comp.pins and "2" in comp.pins:
            return {"K": "1", "A": "2"}
        return None
    if len(roles) == 2 and len(pins) == 2:
        return {roles[0]: pins[0], roles[1]: pins[1]}
    return None


def _pin_sort_key(p: str):
    s = str(p)
    return (0, int(s), "") if s.isdigit() else (1, 0, s)


def regulator_vout(comp: Component) -> float | None:
    p = comp.params
    for k in ("vout_v", "output_v", "voltage_v"):
        if k in p:
            return float(p[k])
    m = re.search(r"(\d+)V(\d+)", comp.value or "")
    if m:
        return float(f"{m.group(1)}.{m.group(2)}")
    m = re.search(r"-(\d+(?:\.\d+)?)\s*V?$", comp.value or "")
    if m:
        return float(m.group(1))
    return None


def regulator_roles(comp: Component, gnds: set[str], known_v: dict[str, float]) -> dict | None:
    """{in: net, out: net, gnd: net} for a regulator, or None."""
    r = resolve_roles(comp, ["in", "out", "gnd"], "regulator")
    if r and all(pin in comp.pins for pin in r.values()):
        return {role: comp.pins[pin] for role, pin in r.items()}
    nets = [n for n in dict.fromkeys(comp.pins.values()) if n]
    gnd = next((n for n in nets if is_ground(n, gnds)), None)
    if r is None:
        r = {}
    if "gnd" in (comp.params.get("pinmap") or {}):
        gnd = comp.pins.get(str(comp.params["pinmap"]["gnd"]), gnd)
    others = [n for n in nets if n != gnd]
    vout = regulator_vout(comp)

    def volt(n):
        return known_v.get(n, net_voltage_from_name(n))

    out = None
    if vout is not None:
        cands = [n for n in others if volt(n) is not None and abs(volt(n) - vout) <= 0.05 * abs(vout) + 0.01]
        if cands:
            out = cands[0]
    rest = [n for n in others if n != out and volt(n) is not None]
    inn = max(rest, key=lambda n: volt(n), default=None)
    if out is None and len(others) == 2 and inn is not None:
        out = next(n for n in others if n != inn)
    if gnd is None or inn is None or out is None:
        return None
    return {"in": inn, "out": out, "gnd": gnd}


def supply_net_of(comp: Component, gnds: set[str], known_v: dict[str, float]) -> str | None:
    """Supply rail of an IC/MCU: params supply_net, else its power-looking net."""
    if comp.params.get("supply_net"):
        return comp.params["supply_net"]
    counts: dict[str, int] = {}
    for pin, net in comp.pins.items():
        if not net or is_ground(net, gnds):
            continue
        v = known_v.get(net, net_voltage_from_name(net))
        if v is None or v <= 0:
            if not re.search(r"^(VCC|VDD|V\+|VIN|VBAT|VSYS)", norm_net(net).upper()):
                continue
        counts[net] = counts.get(net, 0) + 1
    if not counts:
        return None
    return max(counts, key=lambda n: (counts[n], known_v.get(n, net_voltage_from_name(n)) or 0))


def resolve_endpoint(board: Board, ep: str) -> str | None:
    """'J2.1' -> net of pin 1 of J2; a net name -> itself."""
    if ep in board.nets or not board.components:
        return ep
    if "." in ep:
        ref, _, pin = ep.rpartition(".")
        for c in board.components:
            if c.ref == ref:
                return c.pins.get(pin)
    return ep


def known_voltages(board: Board, load: LoadCase, gnds: set[str]) -> dict[str, float]:
    """Net voltages known without solving: ground, supplies, regulator outputs, load.net_voltages_v."""
    kv: dict[str, float] = {}
    for g in gnds:
        kv[g] = 0.0
    kv.update({k: float(v) for k, v in load.net_voltages_v.items()})
    for s in load.supplies:
        net = resolve_endpoint(board, s.at) if s.at else s.net
        kv[net or s.net] = float(s.voltage_v)
        kv[s.net] = float(s.voltage_v)
    for c in board.components:
        if infer_kind(c) in ("regulator_linear", "regulator_buck"):
            vout = regulator_vout(c)
            roles = regulator_roles(c, gnds, kv)
            if roles and vout is not None:
                kv.setdefault(roles["out"], vout)
    return kv


@dataclass
class Params:
    """Params merged with load-case overrides (overrides win)."""
    @staticmethod
    def of(comp: Component, load: LoadCase) -> dict:
        p = dict(comp.params)
        p.update(load.overrides.get(comp.ref, {}))
        return p


def component_value(comp: Component, key: str, load: LoadCase) -> float | None:
    p = Params.of(comp, load)
    if key in p:
        return float(p[key])
    if key in ("resistance_ohm", "capacitance_f", "inductance_h"):
        return parse_value(comp.value)
    return None


def mosfet_state(comp: Component, load: LoadCase, options: dict | None) -> str:
    """'on'/'off' for a MOSFET modelled as a switch.

    Precedence: load.overrides[ref]["state"] > options["mosfet_states"][ref] >
    params["state"] (full mode) / params["idle_state"] (idle mode, default "off") > "on".
    """
    opt = options or {}
    ov = load.overrides.get(comp.ref, {})
    if "state" in ov:
        return str(ov["state"]).lower()
    st = (opt.get("mosfet_states") or {}).get(comp.ref)
    if st:
        return str(st).lower()
    if opt.get("mode", "full") == "idle":
        return str(comp.params.get("idle_state", "off")).lower()
    return str(comp.params.get("state", "on")).lower()
