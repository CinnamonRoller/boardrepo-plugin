"""Circuit simulation: Board + LoadCase -> ngspice -> node voltages, currents, dissipation.

    run(board, load, options) -> SimResult(sim="circuit")

options (all optional):
  analysis        "op" (default) | "dc" | "tran"
  dc              {"source": supply net | load name | element name, "start", "stop", "step"}
  tran            {"tstep", "tstop", "tstart"=0, "tmax"=None, "uic"=False}
  mode            "full" (default) | "idle"   (idle: loads off, ICs at quiescent, MOSFETs
                  at params idle_state, default off)
  mosfet_model    "switch" (default) | "level1"
  mosfet_states   {ref: "on"|"off"}           (switch model)
  ground_nets     extra nets tied to node 0
  rshunt          shunt resistance on every node (default 1e12 ohm)
  timeout_s       ngspice timeout (default 120)
  include_netlist include data["netlist"] (default True)
  include_waveforms include sweep / transient vectors in data["waveforms"] (default False)

data:
  net_voltages_v      {net: V}  (op; last sweep point for dc; final value for tran)
  branch_currents_a   {"<ref>.<pin role>": A into the pin, "supply:<net>": A delivered,
                       "load:<name>": A}
  dissipation_w       {ref: W}  (time-averaged for tran)
  supply_power_w      {supply net: W delivered}
  load_power_w        {load name: W}
  totals              {input_w, board_dissipation_w, load_w, efficiency, balance_error_w}
  unmodelled          [{"ref", "kind", "reason"}]
  devices             {ref: model description}
"""
from __future__ import annotations

import math
import time

import numpy as np

from ..model import Board, Finding, LoadCase, SimResult
from ..spice.netlist import NetlistBuild, build_netlist
from ..spice.runner import engine_info, find_ngspice, run_netlist  # noqa: F401  (re-export)

__all__ = ["run", "run_netlist", "analysis_card", "build_netlist"]


def analysis_card(options: dict, build: NetlistBuild | None = None) -> str:
    kind = (options.get("analysis") or "op").lower()
    if kind == "op":
        return ".op"
    if kind == "tran":
        t = options.get("tran") or {}
        tstop = float(t.get("tstop", 1e-3))
        tstep = float(t.get("tstep", tstop / 1000))
        card = f".tran {tstep:g} {tstop:g} {float(t.get('tstart', 0)):g}"
        if t.get("tmax"):
            card += f" {float(t['tmax']):g}"
        if t.get("uic"):
            card += " uic"
        return card
    if kind == "dc":
        d = options.get("dc") or {}
        src = str(d.get("source", ""))
        name = src
        if build is not None:
            for s in build.supplies:
                if s["net"] == src:
                    name = s["name"]
            for ld in build.loads:
                if ld["name"] == src:
                    name = ld["element"]
        return f".dc {name} {float(d['start']):g} {float(d['stop']):g} {float(d['step']):g}"
    raise ValueError(f"unknown analysis {kind!r}")


def _f(x) -> float:
    x = float(x)
    return x if math.isfinite(x) else float("nan")


def run(board: Board, load: LoadCase, options: dict | None = None) -> SimResult:
    t0 = time.perf_counter()
    opt = dict(options or {})
    kind = (opt.get("analysis") or "op").lower()
    assumptions: list[str] = []
    findings: list[Finding] = []
    eng = engine_info()
    eng["boardsim.circuit"] = "1"
    try:
        build = build_netlist(board, load, opt, analysis=".op")
        card = analysis_card(opt, build)
        text = build.text.replace("\n.op\n.end", f"\n{card}\n.end")
    except (ValueError, KeyError) as e:
        return SimResult(sim="circuit", ok=False, summary=f"Could not build the netlist: {e}",
                         findings=[Finding("error", board.name, str(e))], engine=eng,
                         runtime_s=time.perf_counter() - t0)
    assumptions += build.assumptions
    assumptions += [
        "MOSFETs default to an ideal switch (Rds(on) at Tj when on, 1 GOhm off) plus a generic "
        "body diode unless spice_model or mosfet_model='level1' is given",
        "Rds(on)(Tj) = rds_on_ohm*(1+rds_on_tc*(Tj-25)), rds_on_tc default 0.005/degC; "
        "Tj = load.temperatures_c[ref] or ambient",
        "regulators are behavioural (ideal regulation, no ripple / loop dynamics)",
    ]
    data: dict = {"analysis": kind, "unmodelled": build.unmodelled,
                  "node_of_net": build.node_of,
                  "devices": {r: d.model for r, d in build.devices.items()},
                  "notes": build.notes}
    if opt.get("include_netlist", True):
        data["netlist"] = text
    if build.unmodelled:
        refs = ", ".join(u["ref"] for u in build.unmodelled)
        findings.append(Finding("warning", refs,
                                f"{len(build.unmodelled)} part(s) not modelled in SPICE (their "
                                f"currents/losses are missing from the result): " +
                                "; ".join(f"{u['ref']}: {u['reason']}" for u in build.unmodelled)))
    if not load.supplies:
        findings.append(Finding("warning", board.name, "load case has no supplies; every net "
                                "voltage will be 0"))
    res = run_netlist(text, timeout=float(opt.get("timeout_s", 120)))
    eng["ngspice"] = res.version or eng.get("ngspice", "")
    if not res.ok:
        findings.append(Finding("error", board.name, f"ngspice failed: {res.error}"))
        return SimResult(sim="circuit", ok=False,
                         summary=("ngspice is not installed, circuit not simulated."
                                  if not find_ngspice() else f"ngspice failed: {res.error}"),
                         findings=findings, data=data, assumptions=assumptions,
                         uncertainty="n/a (no result)", engine=eng,
                         runtime_s=time.perf_counter() - t0)
    plot = res.raw.plot({"op": "operating", "dc": "dc transfer", "tran": "transient"}[kind])
    if plot is None:
        plot = res.raw.plots[0]
    npts = len(plot.data[plot.names[0]])

    def V(node: str) -> np.ndarray:
        if node == "0":
            return np.zeros(npts)
        return np.real(plot.get(f"v({node})", np.full(npts, np.nan)))

    def I(vname: str) -> np.ndarray:
        return np.real(plot.get(f"i({vname})", np.full(npts, np.nan)))

    if kind == "tran":
        t = np.real(plot.scale)
        span = t[-1] - t[0] if len(t) > 1 else 0.0

        def reduce_p(arr):
            return float(np.trapezoid(arr, t) / span) if span > 0 else float(arr[-1])
    else:
        def reduce_p(arr):
            return float(arr[-1])

    def last(arr):
        return _f(arr[-1])

    net_v = {net: last(V(node)) for net, node in build.node_of.items()}
    currents: dict[str, float] = {}
    diss: dict[str, float] = {}
    for ref, dev in build.devices.items():
        p = np.zeros(npts)
        for role, (node, vam) in dev.terminals.items():
            i = I(vam)
            currents[f"{ref}.{role}"] = last(i)
            p = p + V(node) * i
        for n1, n2, r in dev.resistors:
            p = p + (V(n1) - V(n2)) ** 2 / r
            if len(dev.resistors) == 1 and not dev.terminals:
                currents[f"{ref}"] = last((V(n1) - V(n2)) / r)
        if dev.terminals or dev.resistors:
            diss[ref] = reduce_p(p)
        else:
            diss[ref] = 0.0
    supply_p: dict[str, float] = {}
    for s in build.supplies:
        i = -I(s["name"])
        currents[f"supply:{s['net']}"] = last(i)
        supply_p[s["net"]] = supply_p.get(s["net"], 0.0) + reduce_p(i * s["voltage_v"])
        if s.get("current_limit_a") is not None and abs(last(i)) > s["current_limit_a"]:
            findings.append(Finding("error", f"supply {s['net']}",
                                    "supply current exceeds its limit", value=abs(last(i)),
                                    limit=s["current_limit_a"], unit="A"))
    load_p: dict[str, float] = {}
    for ld in build.loads:
        i = I(ld["ammeter"])
        currents[f"load:{ld['name']}"] = last(i)
        load_p[ld["name"]] = reduce_p((V(ld["n1"]) - V(ld["n2"])) * i)
    tot_in = sum(supply_p.values())
    tot_d = sum(diss.values())
    tot_l = sum(load_p.values())
    data.update({
        "net_voltages_v": net_v,
        "branch_currents_a": currents,
        "dissipation_w": diss,
        "supply_power_w": supply_p,
        "load_power_w": load_p,
        "totals": {"input_w": tot_in, "board_dissipation_w": tot_d, "load_w": tot_l,
                   "efficiency": (tot_l / tot_in) if tot_in > 0 else None,
                   "balance_error_w": tot_in - tot_d - tot_l},
    })
    if kind in ("dc", "tran") and opt.get("include_waveforms", False):
        wf = {"x": [float(x) for x in np.real(plot.scale)], "x_name": plot.scale_name,
              "net_voltages_v": {net: [float(v) for v in V(node)]
                                 for net, node in build.node_of.items()}}
        data["waveforms"] = wf
    for w in res.warnings[:10]:
        findings.append(Finding("info", "ngspice", w))
    from .power import limit_findings
    findings += limit_findings(board, load, diss, currents)
    ok = not any(f.severity == "error" for f in findings)
    hot = max(diss.items(), key=lambda kv: kv[1], default=None)
    summary = (f"{kind.upper()} solved with {res.version}: {len(build.devices)} parts modelled"
               f"{', %d unmodelled' % len(build.unmodelled) if build.unmodelled else ''}; "
               f"input {tot_in:.3g} W, board losses {tot_d:.3g} W"
               + (f" (largest {hot[0]} {hot[1]:.3g} W)" if hot and hot[1] > 0 else "") + ".")
    return SimResult(
        sim="circuit", ok=ok, summary=summary, findings=findings, data=data,
        assumptions=assumptions,
        uncertainty=("Numerical error of ngspice is far below model error (verified <0.5% on "
                     "analytic benchmarks); results are as good as the device parameters: "
                     "typically +/-10-20% on losses with datasheet-typical Rds(on)/Vf."),
        engine=eng, runtime_s=time.perf_counter() - t0)
