"""Power: fast analytic power budget (no SPICE).

    run(board, load, options) -> SimResult(sim="power")

Method (details and limits in docs/notes/power.md):
  1. Rails = nets with a known voltage: supplies, regulator outputs (vout_v), ground (0 V)
     and load.net_voltages_v.
  2. Consumers draw current from a rail: LoadCase loads, ICs/MCUs (current_a in full mode,
     quiescent_a in idle mode, or power_w), regulators (their input current), LED/diode +
     resistor chains (solved with the same Shockley model the Circuit sim uses).
  3. A consumer whose positive (negative) end is not a rail (ground) is routed to the nearest
     rail (ground) through "series" parts - resistors, fuses, inductors, ON MOSFETs, diodes -
     by breadth-first search; every part on the route carries the consumer's current.
     Resistive / constant-power loads include the series resistance of their route.
  4. Per-part loss:
        resistor/fuse/inductor  I^2 R (I from override current_a, route, or dV of known nets)
        MOSFET    I^2 * Rds(on)(Tj) * duty + 0.5*V*I*(t_rise+t_fall)*f_sw
                  Rds(on)(Tj) = rds_on_ohm*(1 + rds_on_tc*(Tj-25)), tc default 0.005/degC,
                  Tj = load.temperatures_c[ref] or ambient
        linear regulator  (Vin-Vout)*Iout + Vin*Iq
        buck regulator    Pout*(1/eta - 1) + Vin*Iq
        MCU/IC            I*V (current_a / quiescent_a) or power_w
        LED/diode         Vf(I)*I (Shockley, fitted to vf_v)
        fixed             power_w
  5. Supply input power per rail = V * total current drawn; efficiency = load power / input.

options:
  mode       "full" (default) | "idle"  (idle: loads off, ICs at quiescent_a, MOSFETs idle_state)
  duty       {ref: duty 0..1} for MOSFETs (default 1, or params/overrides "duty")
  switching  {ref: {"f_sw_hz", "t_rise_s", "t_fall_s", "v_v"}} (or same keys in params)
  mosfet_states {ref: "on"|"off"}
"""
from __future__ import annotations

import math
import time
from collections import deque

from ..model import Board, Component, Finding, LoadCase, SimResult
from ..spice import models as M
from ..spice.parts import (Params, ground_nets, infer_kind, is_ground, known_voltages,
                           mosfet_state, regulator_roles, regulator_vout, resolve_endpoint,
                           resolve_roles, supply_net_of)

SERIES_KINDS = ("resistor", "fuse", "inductor", "mosfet", "diode", "led")


# ---------------------------------------------------------------- limits (shared with Circuit)

def limit_findings(board: Board, load: LoadCase, dissipation: dict[str, float],
                   currents: dict[str, float] | None = None) -> list[Finding]:
    """Parts over their known power / current / rough junction-temperature limits."""
    out: list[Finding] = []
    currents = currents or {}
    for c in board.components:
        p = Params.of(c, load)
        pw = dissipation.get(c.ref)
        rating = p.get("power_rating_w", p.get("max_power_w"))
        if pw is not None and rating:
            rating = float(rating)
            if pw > rating:
                out.append(Finding("error", c.ref, "dissipation exceeds the part's power rating",
                                   value=pw, limit=rating, unit="W"))
            elif pw > 0.8 * rating:
                out.append(Finding("warning", c.ref, "dissipation above 80 % of the power rating",
                                   value=pw, limit=rating, unit="W"))
        cr = p.get("current_rating_a")
        if cr:
            i = max((abs(v) for k, v in currents.items()
                     if k == c.ref or k.startswith(c.ref + ".")), default=None)
            if i is not None and i > float(cr):
                out.append(Finding("error", c.ref, "current exceeds the part's current rating",
                                   value=i, limit=float(cr), unit="A"))
        tja = p.get("theta_ja_c_w")
        tjm = p.get("tj_max_c")
        if pw and tja and tjm:
            tj = load.ambient_c + pw * float(tja)
            if tj > float(tjm):
                out.append(Finding("warning", c.ref,
                                   f"rough junction estimate Ta + P*thetaJA = {tj:.0f} degC exceeds "
                                   f"Tj max (run Heat for a real number)", value=tj,
                                   limit=float(tjm), unit="degC"))
    return out


# ---------------------------------------------------------------- the budget

class _Budget:
    def __init__(self, board: Board, load: LoadCase, opt: dict):
        self.b = board
        self.lc = load
        self.opt = opt
        self.mode = opt.get("mode", "full")
        self.gnds = ground_nets(board, load, opt.get("ground_nets"))
        self.kv = known_voltages(board, load, self.gnds)
        self.kind = {c.ref: infer_kind(c) for c in board.components}
        self.p = {c.ref: Params.of(c, load) for c in board.components}
        self.current: dict[str, float] = {}       # current through series parts
        self.diss: dict[str, float] = {}
        self.how: dict[str, str] = {}
        self.consumers: list[dict] = []          # {"who", "net", "i"}
        self.load_power: dict[str, float] = {}
        self.undetermined: list[str] = []
        self.warnings: list[Finding] = []
        self.assumptions: list[str] = []
        self._edges = self._series_edges()

    # ---- graph of series parts: net -> [(other_net, ref)]
    def _two_nets(self, c: Component) -> tuple[str, str] | None:
        k = self.kind[c.ref]
        if k == "mosfet":
            r = resolve_roles(c, ["D", "G", "S"], k)
            if not r or mosfet_state(c, self.lc, self.opt) != "on":
                return None
            return c.pins.get(r["D"]), c.pins.get(r["S"])
        if k in ("diode", "led"):
            r = resolve_roles(c, ["A", "K"], k)
            return (c.pins.get(r["A"]), c.pins.get(r["K"])) if r else None
        r = resolve_roles(c, ["1", "2"], k)
        return (c.pins[r["1"]], c.pins[r["2"]]) if r else None

    def _series_edges(self) -> dict[str, list[tuple[str, str]]]:
        e: dict[str, list[tuple[str, str]]] = {}
        for c in self.b.components:
            if self.kind[c.ref] not in SERIES_KINDS:
                continue
            nets = self._two_nets(c)
            if not nets or not nets[0] or not nets[1] or nets[0] == nets[1]:
                continue
            e.setdefault(nets[0], []).append((nets[1], c.ref))
            e.setdefault(nets[1], []).append((nets[0], c.ref))
        return e

    def is_rail(self, net: str) -> bool:
        return net in self.kv and not is_ground(net, self.gnds)

    def route(self, net: str, to_ground: bool, avoid: set[str] = frozenset()):
        """(end_net, [refs]) shortest series route from `net` to a rail / ground, else None."""
        def done(n):
            return is_ground(n, self.gnds) if to_ground else self.is_rail(n)
        if done(net):
            return net, []
        seen = {net}
        q = deque([(net, [])])
        while q:
            n, path = q.popleft()
            for other, ref in self._edges.get(n, []):
                if ref in avoid or other in seen or ref in path:
                    continue
                if done(other):
                    return other, path + [ref]
                # never route through a different rail / ground
                if self.is_rail(other) or is_ground(other, self.gnds):
                    continue
                seen.add(other)
                q.append((other, path + [ref]))
        return None

    def series_r(self, refs: list[str]) -> float:
        tot = 0.0
        for r in refs:
            k = self.kind[r]
            p = self.p[r]
            if k == "mosfet":
                tot += M.rds_on_at(p, self.tj(r))
            elif k in ("resistor", "fuse"):
                tot += self.resistance(r) or 0.0
            elif k == "inductor":
                tot += float(p.get("dcr_ohm", 0.0))
        return tot

    def resistance(self, ref: str) -> float | None:
        p = self.p[ref]
        if "resistance_ohm" in p:
            return float(p["resistance_ohm"])
        v = M.parse_value(self.b.component(ref).value)
        if v is None and self.kind[ref] == "fuse":
            return M.DEFAULT_FUSE_R
        return v

    def tj(self, ref: str) -> float:
        return float(self.lc.temperatures_c.get(ref, self.lc.ambient_c))

    def carry(self, refs: list[str], i: float):
        for r in refs:
            self.current[r] = self.current.get(r, 0.0) + i

    # ---- consumers
    def add_consumer(self, who: str, pos: str, neg: str | None, i: float) -> str | None:
        """Route a current i from pos to neg; returns the rail it is drawn from."""
        up = self.route(pos, to_ground=False)
        if up is None:
            self.warnings.append(Finding("warning", who, f"cannot find which rail feeds net "
                                         f"{pos}; its current is not in the supply totals"))
            return None
        rail, path_up = up
        self.carry(path_up, i)
        if neg is not None and not is_ground(neg, self.gnds):
            dn = self.route(neg, to_ground=True, avoid=set(path_up))
            if dn is None:
                self.warnings.append(Finding("warning", who, f"no path from {neg} to ground found"))
            else:
                self.carry(dn[1], i)
        self.consumers.append({"who": who, "net": rail, "i": i})
        return rail

    def loads(self):
        if self.mode == "idle":
            return
        for ld in self.lc.loads:
            a = resolve_endpoint(self.b, ld.source)
            k = resolve_endpoint(self.b, ld.sink)
            if a is None or k is None:
                self.warnings.append(Finding("warning", f"load {ld.name}",
                                             "cannot resolve the load endpoints"))
                continue
            up = self.route(a, False)
            dn = self.route(k, True, avoid=set(up[1]) if up else set())
            if up is None or dn is None:
                self.warnings.append(Finding("warning", f"load {ld.name}", "cannot route the "
                                             "load to a rail and to ground; not counted"))
                continue
            v = self.kv[up[0]] - self.kv.get(dn[0], 0.0)
            rs = self.series_r(up[1] + dn[1])
            if ld.current_a is not None:
                i = float(ld.current_a)
            elif ld.resistance_ohm is not None:
                i = v / (float(ld.resistance_ohm) + rs)
            elif ld.power_w is not None:
                pw = float(ld.power_w)
                if rs > 0:
                    disc = v * v - 4 * rs * pw
                    i = (v - math.sqrt(max(disc, 0.0))) / (2 * rs)
                else:
                    i = pw / v if v else 0.0
            else:
                continue
            self.carry(up[1] + dn[1], i)
            self.consumers.append({"who": f"load:{ld.name}", "net": up[0], "i": i})
            self.load_power[ld.name] = (v - i * rs) * i

    def ics(self):
        for c in self.b.components:
            k = self.kind[c.ref]
            if k not in ("mcu", "ic", "other"):
                continue
            p = self.p[c.ref]
            if self.mode == "idle":
                cur, pw = p.get("quiescent_a", p.get("idle_current_a")), p.get("idle_power_w")
            else:
                cur = p.get("current_a", p.get("quiescent_a"))
                pw = p.get("power_w") if cur is None else None
            if cur is None and pw is None:
                if c.pins and k != "other":
                    self.undetermined.append(c.ref)
                continue
            sup = supply_net_of(c, self.gnds, self.kv)
            if sup is None:
                if pw is not None:
                    self.diss[c.ref] = float(pw)
                    self.how[c.ref] = "fixed power_w (supply rail unknown, not in supply totals)"
                else:
                    self.undetermined.append(c.ref)
                continue
            up = self.route(sup, False)
            v = self.kv.get(up[0], 0.0) if up else 0.0
            if cur is None:
                i = float(pw) / v if v else 0.0
            else:
                i = float(cur)
            self.add_consumer(c.ref, sup, None, i)
            self.diss[c.ref] = i * v
            self.how[c.ref] = f"I*V = {i:.4g} A * {v:.4g} V"

    def led_chains(self):
        for c in self.b.components:
            k = self.kind[c.ref]
            if k not in ("led", "diode") or c.ref in self.current:
                continue
            p = self.p[c.ref]
            r = resolve_roles(c, ["A", "K"], k)
            if not r:
                continue
            a, kk = c.pins.get(r["A"]), c.pins.get(r["K"])
            if "current_a" in p:
                i = float(p["current_a"])
                rail = self.add_consumer(c.ref, a, kk, i) if a else None
                continue
            up = self.route(a, False, avoid={c.ref})
            dn = self.route(kk, True, avoid={c.ref})
            if up is None or dn is None or not up[1] and not dn[1] and k == "diode":
                continue
            path = up[1] + dn[1]
            if any(self.kind[x] in ("diode", "led") for x in path):
                continue  # chains of several diodes: not handled analytically
            v = self.kv[up[0]] - self.kv.get(dn[0], 0.0)
            rs = self.series_r(path)
            if rs <= 0:
                continue
            dp = M.diode_params(p, k == "led")
            tj = self.tj(c.ref)
            i = solve_diode_resistor(v, rs, dp["is"], dp["n"], dp["rs"], tj)
            self.carry(path + [c.ref], i)
            self.consumers.append({"who": c.ref, "net": up[0], "i": i})

    def regulators(self):
        """Resolve regulator chains from the leaves up (regulator inputs are consumers)."""
        regs = [c for c in self.b.components if self.kind[c.ref] in ("regulator_linear",
                                                                    "regulator_buck")]
        info = {}
        for c in regs:
            roles = regulator_roles(c, self.gnds, self.kv)
            vout = regulator_vout(c)
            if roles is None or vout is None:
                self.undetermined.append(c.ref)
                self.warnings.append(Finding("warning", c.ref, "regulator needs vout_v and "
                                             "identifiable in/out/gnd pins; loss not computed"))
                continue
            info[c.ref] = (c, roles, vout)
        pending = dict(info)
        for _ in range(len(info) + 1):
            if not pending:
                break
            for ref, (c, roles, vout) in list(pending.items()):
                # wait until no other pending regulator feeds from our output rail
                if any(r2 != ref and self._feeds(roles["out"], ro2["in"])
                       for r2, (_, ro2, _) in pending.items()):
                    continue
                iout = sum(x["i"] for x in self.consumers if x["net"] == roles["out"])
                p = self.p[ref]
                iq = float(p.get("quiescent_a", 0.0))
                up = self.route(roles["in"], False)
                vin = self.kv.get(up[0], 0.0) if up else 0.0
                if self.kind[ref] == "regulator_linear":
                    do = float(p.get("dropout_v", 0.0))
                    vo = min(vout, max(vin - do, 0.0))
                    iin = iout + iq
                    loss = (vin - vo) * iout + vin * iq
                    self.how[ref] = (f"(Vin-Vout)*Iout + Vin*Iq = ({vin:.4g}-{vo:.4g})*{iout:.4g}"
                                     f" + {vin:.4g}*{iq:.4g}")
                else:
                    eff = float(p.get("efficiency", 0.9))
                    if "efficiency" not in p:
                        self.assumptions.append(f"{ref}: buck efficiency not given, assumed 90 %")
                    pout = vout * iout
                    pin = pout / eff + vin * iq
                    iin = pin / vin if vin else 0.0
                    loss = pin - pout
                    self.how[ref] = (f"Pout*(1/eta-1) + Vin*Iq = {pout:.4g}*(1/{eff:g}-1) + "
                                     f"{vin:.4g}*{iq:.4g}")
                self.diss[ref] = loss
                self.current[ref] = iout
                self.add_consumer(ref, roles["in"], None, iin)
                del pending[ref]

    def _feeds(self, rail: str, net: str) -> bool:
        r = self.route(net, False)
        return r is not None and r[0] == rail

    # ---- per-part losses from currents
    def part_losses(self):
        for c in self.b.components:
            ref = c.ref
            k = self.kind[ref]
            p = self.p[ref]
            if ref in self.diss and k not in ("resistor", "fuse", "inductor", "mosfet"):
                continue
            if "power_w" in p and k not in ("mcu", "ic", "other", "regulator_linear",
                                            "regulator_buck"):
                self.diss[ref] = float(p["power_w"])
                self.how[ref] = "fixed power_w"
                continue
            i = p.get("current_a", self.current.get(ref))
            if k in ("resistor", "fuse"):
                rr = self.resistance(ref)
                if rr is None:
                    self.undetermined.append(ref)
                    continue
                if i is None:
                    nets = self._two_nets(c)
                    if nets and nets[0] in self.kv and nets[1] in self.kv:
                        dv = self.kv[nets[0]] - self.kv[nets[1]]
                        self.diss[ref] = dv * dv / rr
                        self.current[ref] = dv / rr
                        self.how[ref] = f"dV^2/R = {dv:.4g}^2/{rr:.4g}"
                    continue
                i = float(i)
                self.diss[ref] = i * i * rr
                self.how[ref] = f"I^2*R = {i:.4g}^2*{rr:.4g}"
            elif k == "inductor":
                dcr = float(p.get("dcr_ohm", 0.0))
                if i is not None and dcr:
                    self.diss[ref] = float(i) ** 2 * dcr
                    self.how[ref] = f"I^2*DCR = {float(i):.4g}^2*{dcr:.4g}"
            elif k == "mosfet":
                if i is None:
                    continue
                i = float(i)
                tj = self.tj(ref)
                rds = M.rds_on_at(p, tj)
                duty = float((self.opt.get("duty") or {}).get(ref, p.get("duty", 1.0)))
                pc = i * i * rds * duty
                sw = dict(p)
                sw.update((self.opt.get("switching") or {}).get(ref, {}))
                psw = 0.0
                if sw.get("f_sw_hz"):
                    vsw = float(sw.get("v_v", self._mosfet_vds_off(c)))
                    psw = 0.5 * vsw * abs(i) * (float(sw.get("t_rise_s", 0)) +
                                                float(sw.get("t_fall_s", 0))) * float(sw["f_sw_hz"])
                self.diss[ref] = pc + psw
                self.how[ref] = (f"I^2*Rds(Tj={tj:g})*duty = {i:.4g}^2*{rds:.4g}*{duty:g}" +
                                 (f" + switching {psw:.4g}" if psw else ""))
            elif k in ("diode", "led"):
                if i is None:
                    continue
                i = float(i)
                if "vf_v" in p and "n" not in p and k == "diode" and p.get("vf_model", "") == "fixed":
                    vf = float(p["vf_v"])
                else:
                    dp = M.diode_params(p, k == "led")
                    vf = M.shockley_v(abs(i), dp["is"], dp["n"], dp["rs"], self.tj(ref)) if i else 0
                self.diss[ref] = vf * abs(i)
                self.how[ref] = f"Vf*I = {vf:.4g}*{i:.4g}"

    def _mosfet_vds_off(self, c: Component) -> float:
        return max((v for v in self.kv.values()), default=0.0)

    def run(self):
        self.loads()
        self.ics()
        self.led_chains()
        self.regulators()
        self.part_losses()


def solve_diode_resistor(v: float, r: float, is_: float, n: float, rs: float,
                         temp_c: float = 25.0) -> float:
    """Current of a diode in series with resistance r across voltage v (bisection)."""
    if v <= 0:
        return 0.0
    lo, hi = 0.0, v / r
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if mid * r + M.shockley_v(mid, is_, n, rs, temp_c) > v:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


def run(board: Board, load: LoadCase, options: dict | None = None) -> SimResult:
    t0 = time.perf_counter()
    opt = dict(options or {})
    bd = _Budget(board, load, opt)
    bd.run()
    supply_i: dict[str, float] = {}
    supply_p: dict[str, float] = {}
    findings: list[Finding] = list(bd.warnings)
    for s in load.supplies:
        net = resolve_endpoint(board, s.at) if s.at else s.net
        i = sum(x["i"] for x in bd.consumers if x["net"] in (net, s.net))
        supply_i[s.net] = supply_i.get(s.net, 0.0) + i
        supply_p[s.net] = supply_p.get(s.net, 0.0) + i * s.voltage_v
        if s.current_limit_a is not None and i > s.current_limit_a:
            findings.append(Finding("error", f"supply {s.net}", "supply current exceeds its limit",
                                    value=i, limit=s.current_limit_a, unit="A"))
    rails: dict[str, float] = {}
    for x in bd.consumers:
        rails[x["net"]] = rails.get(x["net"], 0.0) + x["i"]
    tot_in = sum(supply_p.values())
    tot_d = sum(bd.diss.values())
    tot_l = sum(bd.load_power.values())
    undetermined = sorted(set(bd.undetermined))
    if undetermined:
        findings.append(Finding("info", ", ".join(undetermined),
                                f"{len(undetermined)} part(s) without enough data for a loss "
                                "estimate (counted as 0 W)"))
    currents = {k: float(v) for k, v in bd.current.items()}
    findings += limit_findings(board, load, bd.diss, currents)
    data = {
        "mode": bd.mode,
        "dissipation_w": {k: float(v) for k, v in bd.diss.items()},
        "how": bd.how,
        "currents_a": currents,
        "supply_current_a": supply_i,
        "supply_power_w": supply_p,
        "rail_current_a": rails,
        "load_power_w": bd.load_power,
        "undetermined": undetermined,
        "totals": {"input_w": tot_in, "board_dissipation_w": tot_d, "load_w": tot_l,
                   "efficiency": (tot_l / tot_in) if tot_in > 0 else None,
                   "balance_error_w": tot_in - tot_d - tot_l},
    }
    ok = not any(f.severity == "error" for f in findings)
    top = sorted(bd.diss.items(), key=lambda kv: -kv[1])[:3]
    summary = (f"{bd.mode.capitalize()} load: input {tot_in:.3g} W, board losses {tot_d:.3g} W"
               + (f", delivered to loads {tot_l:.3g} W" if tot_l else "")
               + (f"; largest: " + ", ".join(f"{r} {w:.3g} W" for r, w in top) if top else "")
               + ".")
    assumptions = bd.assumptions + [
        "voltage drops along rails are neglected except along a load's own series route",
        "Rds(on)(Tj) = rds_on_ohm*(1+rds_on_tc*(Tj-25)), tc default 0.005/degC; "
        "Tj = load.temperatures_c or ambient",
        "regulators ideal (exact Vout); buck loss lumped into the regulator (includes its "
        "inductor)",
        "LED/diode Vf from a Shockley fit to vf_v (same model as Circuit)",
    ]
    return SimResult(sim="power", ok=ok, summary=summary, findings=findings, data=data,
                     assumptions=assumptions,
                     uncertainty="+/-10-20 % on part losses (datasheet-typical parameters); "
                                 "supply totals +/-5 % when every consumer has a current",
                     engine={"boardsim.power": "analytic-1"},
                     runtime_s=time.perf_counter() - t0)
