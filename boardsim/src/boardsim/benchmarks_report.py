"""Scoreboard: run every benchmark tier across all six simulations and write benchmarks/RESULTS.md.

    python -m boardsim.benchmarks_report [--fast] [--json out.json] [--md benchmarks/RESULTS.md]
                                         [--system recorded|run|skip] [--sims power,copper,...]

Each benchmark is a ``Row`` (sim, case, tier, our value, reference value, error, tolerance,
status, source). Tiers follow docs/DESIGN.md: ``analytic``, ``reference simulator``, ``measured``.
Statuses: ``pass``, ``fail``, ``not fetched`` (external data absent: Xyce files, TI design files),
``skipped`` (tool missing, e.g. no ngspice/Renode) and ``error`` (the benchmark crashed; counted as
a failure).

The cases are the same physics checks the pytest suite makes (the engines' public functions are
called, nothing is re-implemented); the reference values are the analytic formulas / published
numbers recorded in ``benchmarks/``. ``--fast`` skips the slow reruns and uses the recorded results
that are committed beside the data (JEDEC ``results.json``, the ngspice/Xyce ``manifest.json``
files, ``benchmarks/system/results.json``); those rows say "recorded" in their note.

The measured end-to-end rows (TI boards) come from ``benchmarks/system/run_system.py`` and are
"not fetched" when the TI design files are absent (they are gitignored, TI licence).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]            # .../boardsim
BENCH = ROOT / "benchmarks"
SIMS = ["power", "circuit", "heat", "copper", "firmware", "case"]
TIERS = {1: "analytic", 2: "reference simulator", 3: "measured"}

# Known biases / limits, from JOURNAL.md ("Limitations / open issues"), shown in the summary table.
KNOWN_BIAS = {
    "power": "none systematic; real boards +/-10-20 % per part (datasheet-typical parameters)",
    "circuit": "regulators are ideal sources; ngspice-42 suite 7/49 fail (reference .out stale); "
               "Xyce cross-simulator 70 %",
    "heat": "reads 9-17 % LOW (mean -14 %) on JEDEC theta_JA; add ~15 % to small-package rise",
    "copper": "tilted traces +2.4 % (grid staircase); DC only; via ratings rough",
    "firmware": "STM32G0/F0 ADC only; Renode's own suite cannot run offline (dl.antmicro.com blocked)",
    "case": "material values typical, not datasheet; bare Al reads hotter inside than PETG; "
            "no measured small-box data",
    "system": "TI boards: ambient and loss split undocumented; FET temperature low by the unexplained "
              "loss (see measured section)",
}


# ------------------------------------------------------------------------------- data model

@dataclass
class Row:
    sim: str
    case: str
    tier: str
    ours: float | str | None
    ref: float | str | None
    err: float | None            # relative (kind="rel") or absolute (kind="abs")
    tol: float | None
    status: str                  # pass | fail | not fetched | skipped | error
    source: str = ""
    unit: str = ""
    kind: str = "rel"
    note: str = ""


def mk(sim: str, case: str, tier: int, ours: float, ref: float, tol: float, source: str,
       kind: str = "rel", unit: str = "", note: str = "") -> Row:
    """A numeric case: pass when |error| <= tol (relative to ref, or absolute for kind="abs")."""
    ours, ref = float(ours), float(ref)
    if kind == "rel" and ref != 0:
        err = ours / ref - 1.0
    else:
        kind, err = "abs", ours - ref
    return Row(sim, case, TIERS[tier], ours, ref, err, tol, "pass" if abs(err) <= tol else "fail",
               source, unit, kind, note)


def flag(sim: str, case: str, tier: int, status: str, source: str, note: str = "") -> Row:
    return Row(sim, case, TIERS[tier], None, None, None, None, status, source, "", "rel", note)


def count_row(sim: str, case: str, tier: int, passed: int, total: int, min_frac: float, source: str,
              note: str = "", typical: float | None = None) -> Row:
    """A suite aggregate: ours = pass fraction, reference = 1, tolerance = allowed shortfall."""
    frac = passed / total if total else 0.0
    return mk(sim, case, tier, frac, 1.0, 1.0 - min_frac, source, "abs", "fraction passing",
              f"{passed}/{total} pass, required >= {min_frac:.0%}"
              + (f"; median error of the passing circuits {typical:.2g} of full scale" if typical is not None else "")
              + (f"; {note}" if note else ""))


# ------------------------------------------------------------------------------- POWER

def collect_power(fast: bool) -> list[Row]:
    from boardsim.model import Board, Component, Load, LoadCase, Supply, board_from_json, load_case_from_json
    from boardsim.sims import power
    S = "power"
    rows: list[Row] = []

    def board(comps):
        nets = sorted({n for c in comps for n in c.pins.values()})
        return Board(name="t", outline=[(0, 0), (1, 0), (1, 1), (0, 1)], stackup=[], components=comps, nets=nets)

    def comp(ref, pins, value="", **params):
        return Component(ref=ref, value=value, pins=dict(pins), params=params)

    r = power.run(board([comp("R1", {"1": "VIN", "2": "GND"}, "100")]), LoadCase(supplies=[Supply("VIN", 10.0)]))
    rows.append(mk(S, "resistor V^2/R (10 V, 100 ohm)", 1, r.data["dissipation_w"]["R1"], 1.0, 1e-6,
                   "V^2/R", unit="W"))
    rds, tc, i, duty = 0.01, 0.005, 10.0, 0.4
    b = board([comp("Q1", {"1": "G", "2": "GND", "3": "D"}, "FET", kind="mosfet", rds_on_ohm=rds, rds_on_tc=tc,
                    pinmap={"G": "1", "S": "2", "D": "3"})])
    lc = LoadCase(supplies=[Supply("VIN", 24.0)], loads=[Load("L", "VIN", "D", current_a=i)],
                  temperatures_c={"Q1": 105.0})
    r = power.run(b, lc, {"duty": {"Q1": duty}, "mosfet_states": {"Q1": "on"}})
    cond = i ** 2 * rds * (1 + tc * 80) * duty
    rows.append(mk(S, "MOSFET I^2 Rds(Tj) duty (10 A, 105 C)", 1, r.data["dissipation_w"]["Q1"], cond, 1e-6,
                   "I^2*Rds*(1+tc*dT)*D", unit="W"))
    sw = {"Q1": {"f_sw_hz": 100e3, "t_rise_s": 20e-9, "t_fall_s": 30e-9, "v_v": 24.0}}
    r = power.run(b, lc, {"duty": {"Q1": duty}, "mosfet_states": {"Q1": "on"}, "switching": sw})
    rows.append(mk(S, "MOSFET conduction + switching", 1, r.data["dissipation_w"]["Q1"],
                   cond + 0.5 * 24 * i * 50e-9 * 100e3, 1e-6, "+ 0.5*V*I*(tr+tf)*f", unit="W"))
    ldo = comp("U1", {"1": "VIN", "2": "GND", "3": "V3"}, "LDO", kind="regulator_linear", vout_v=3.3,
               quiescent_a=0.004, pinmap={"in": "1", "gnd": "2", "out": "3"})
    buck = comp("U2", {"1": "VIN", "2": "GND", "3": "V5"}, "BUCK", kind="regulator_buck", vout_v=5.0,
                efficiency=0.92, quiescent_a=0.002, pinmap={"in": "1", "gnd": "2", "out": "3"})
    lc2 = LoadCase(supplies=[Supply("VIN", 12.0)],
                   loads=[Load("a", "V3", "GND", current_a=0.25), Load("b", "V5", "GND", current_a=1.5)])
    r = power.run(board([ldo, buck]), lc2)
    rows.append(mk(S, "linear regulator (12->3.3 V, 0.25 A)", 1, r.data["dissipation_w"]["U1"],
                   (12 - 3.3) * 0.25 + 12 * 0.004, 1e-6, "(Vin-Vout)*Iout + Vin*Iq", unit="W"))
    rows.append(mk(S, "buck regulator (92 %, 7.5 W out)", 1, r.data["dissipation_w"]["U2"],
                   7.5 * (1 / 0.92 - 1) + 12 * 0.002, 1e-6, "Pout*(1/eta-1) + Vin*Iq", unit="W"))
    # example board: hand budget == Power (tier 1), and Power == Circuit (tier 2, needs ngspice)
    pdir = BENCH / "power"
    eb = board_from_json((pdir / "example_board.json").read_text())
    el = load_case_from_json((pdir / "example_load.json").read_text())
    pr = power.run(eb, el)
    from boardsim.spice import models as M
    vt = M.vt(M.TNOM_C)
    is_led = 0.02 / (math.exp(2.0 / (2 * vt)) - 1)
    lo, hi = 0.0, 3.3 / 1000
    for _ in range(200):
        i_ = (lo + hi) / 2
        v_ = 2 * vt * math.log(i_ / is_led + 1)
        lo, hi = (i_, hi) if i_ * 1000 + v_ < 3.3 else (lo, i_)
    i_led = lo
    i_mcu, iq_ldo, iq_buck = 0.03, 0.005, 0.001
    i_3v3 = i_mcu + i_led
    i_5v = 5.0 / 10.0 + i_3v3 + iq_ldo
    p5 = 5.0 * i_5v
    i_12 = 2.0 + (p5 / 0.9 + 12 * iq_buck) / 12
    hand = {"U3 (MCU)": ("U3", 3.3 * i_mcu), "U2 (LDO)": ("U2", (5 - 3.3) * i_3v3 + 5 * iq_ldo),
            "U1 (buck)": ("U1", p5 * (1 / 0.9 - 1) + 12 * iq_buck), "F1 (fuse)": ("F1", i_12 ** 2 * 0.01),
            "Q1 (MOSFET, 75 C)": ("Q1", 4 * 0.02 * (1 + 0.005 * 50)), "R2": ("R2", 4 * 0.05)}
    for label, (ref, w) in hand.items():
        rows.append(mk(S, f"example board {label} vs hand budget", 1, pr.data["dissipation_w"][ref], w, 5e-3,
                       "benchmarks/power/example_*.json; hand calculation", unit="W"))
    from boardsim.spice.runner import find_ngspice
    if find_ngspice():
        from boardsim.sims import circuit
        cr = circuit.run(eb, el)
        worst = max((abs(cr.data["dissipation_w"][k] - w) / max(w, 0.05), k) for k, w in pr.data["dissipation_w"].items())
        rows.append(mk(S, "example board: Power vs Circuit (ngspice), worst part", 2, worst[0], 0.0, 2e-3,
                       "boardsim Circuit sim on the same board", "abs", "rel. diff",
                       f"worst part {worst[1]}"))
        rows.append(mk(S, "example board: total input power, Power vs Circuit", 2, pr.data["totals"]["input_w"],
                       cr.data["totals"]["input_w"], 5e-3, "boardsim Circuit sim", unit="W"))
    else:
        rows.append(flag(S, "example board: Power vs Circuit", 2, "skipped", "ngspice", "ngspice not installed"))
    return rows


# ------------------------------------------------------------------------------- COPPER

def collect_copper(fast: bool) -> list[Row]:
    import numpy as np
    from boardsim.model import COPPER_CONDUCTIVITY_S_M as SIGMA
    from boardsim.sims import copper
    from boardsim.sims.copper import Canvas, Grid, Link, Port, ipc2221_width_mm, solve_mesh, via_barrel_resistance
    S = "copper"
    cases = json.loads((BENCH / "copper" / "cases.json").read_text())
    AN, REF = cases["analytic"], cases["reference"]
    T = 0.035
    rows: list[Row] = []

    def two_terminal(grid, cond, a, b, i=1.0):
        sol = solve_mesh(grid, cond, [Port("a", [(0, *a)], current=i), Port("b", [(0, *b)], voltage=0.0)])
        return sol.port_v["a"] / i, sol

    for name, temp in (("straight_trace", 20.0), ("hot_trace", 100.0)):
        c = AN[name]
        L, w, t = c["length_mm"], c["width_mm"], c["thickness_mm"]
        g = Grid(0, 0, 0.1, int(round(L / 0.1)), int(round(w / 0.1)))
        cond = np.full((1, g.ny, g.nx), SIGMA * t / (1 + 0.00393 * (temp - 20)) * 1e-3)
        iy, ix0 = np.mgrid[0:g.ny, 0:1]
        R, _ = two_terminal(g, cond, (iy.ravel(), ix0.ravel()), (iy.ravel(), ix0.ravel() + g.nx - 1))
        exp = (1 / SIGMA) * (1 + 0.00393 * (temp - 20)) * (L - 0.1) * 1e-3 / (w * 1e-3 * t * 1e-3)
        rows.append(mk(S, f"{name.replace('_', ' ')} ({L:g}x{w:g} mm, {temp:g} C) resistance", 1, R, exp,
                       c["tol_rel"], c["source"], unit="ohm"))
    # diagonal off-grid trace
    c = AN["straight_trace_offgrid_diagonal"]
    L, w, t = c["length_mm"], c["width_mm"], c["thickness_mm"]
    a = math.radians(c["angle_deg"])
    p0 = (3.03, 4.07)
    p1 = (p0[0] + L * math.cos(a), p0[1] + L * math.sin(a))
    for h, tol in ((c["cell_mm"], c["tol_rel"]), (c["fine_cell_mm"], c["tol_rel_fine"])):
        g = Grid.covering(p0[0] - 2, p0[1] - 2, p1[0] + 2, p1[1] + 2, h)
        cv = Canvas(g, 6)
        cv.capsule(p0, p1, w / 2)
        cov = cv.coverage()
        iy, ix = np.mgrid[0:g.ny, 0:g.nx]
        sp = (g.xc()[ix] - p0[0]) * math.cos(a) + (g.yc()[iy] - p0[1]) * math.sin(a)
        R, _ = two_terminal(g, (SIGMA * t * 1e-3 * cov)[None], np.nonzero((cov > 0) & (sp < 0)),
                            np.nonzero((cov > 0) & (sp > L)))
        rows.append(mk(S, f"30-degree trace, {h:g} mm cells", 1, R, L / (w * t * 1e-3 * SIGMA), tol,
                       c["source"], unit="ohm", note="known +2.4 % staircase bias at 0.1 mm"))
    # parallel traces
    c = AN["parallel_traces"]
    h, L, (w1, w2), sp_, t = c["cell_mm"], c["length_mm"], c["widths_mm"], c["spacing_mm"], c["thickness_mm"]
    g = Grid.covering(0, 0, L, w1 + sp_ + w2, h)
    cv = Canvas(g, 4)
    cv.rect(L / 2, w1 / 2, L, w1)
    cv.rect(L / 2, w1 + sp_ + w2 / 2, L, w2)
    iy, ix = np.nonzero(cv.coverage() > 0)
    R, sol = two_terminal(g, (SIGMA * t * 1e-3 * cv.coverage())[None], (iy[ix == 0], ix[ix == 0]),
                          (iy[ix == g.nx - 1], ix[ix == g.nx - 1]), c["current_a"])
    Leff = L - h
    R1, R2 = Leff / (w1 * t * 1e-3 * SIGMA), Leff / (w2 * t * 1e-3 * SIGMA)
    rows.append(mk(S, "two parallel traces: resistance", 1, R, R1 * R2 / (R1 + R2), c["tol_rel"], c["source"], unit="ohm"))
    j = np.nan_to_num(sol.ix[0, :, g.nx // 2])
    i1, i2 = j[: int(round(w1 / h))].sum(), j[-int(round(w2 / h)):].sum()
    rows.append(mk(S, "two parallel traces: current share of wide trace", 1, i1 / (i1 + i2), w1 / (w1 + w2),
                   0.01, "current divides as conductance"))
    # via barrel
    c = AN["via_barrel"]
    d, tp, core, t = c["drill_mm"], c["plating_mm"], c["board_core_mm"], c["thickness_mm"]
    Lz = core + t
    rows.append(mk(S, "via barrel resistance (0.3 mm drill, 25 um plating)", 1,
                   via_barrel_resistance(d, tp, Lz), (1 / SIGMA) * Lz * 1e-3 / (math.pi * (d + tp) * tp * 1e-6),
                   c["tol_rel"], c["source"], unit="ohm"))
    # via array split
    c = AN["via_array_split"]
    gs = [1 / via_barrel_resistance(dd, c["plating_mm"], 1.57) for dd in c["drills_mm"]]
    g = Grid(0, 0, 1.0, 1, 1)
    cond = np.ones((2, 1, 1))
    sol = solve_mesh(g, cond, [Port("top", [(0, [0], [0])], current=10.0), Port("bot", [(1, [0], [0])], voltage=0.0)],
                     [Link("top", "bot", gk, name=f"v{k}") for k, gk in enumerate(gs)])
    worst = max(abs(sol.link_i[f"v{k}"] / (10.0 * gk / sum(gs)) - 1) for k, gk in enumerate(gs))
    rows.append(mk(S, "via array: worst current-share error (4 unequal vias)", 1, worst, 0.0, c["tol_rel"],
                   c["source"], "abs", "rel. error"))

    # L corner and disc spreading
    def l_corner(h, arm=10.0, w=1.0):
        g = Grid.covering(0, 0, arm, arm, h)
        cv = Canvas(g, 4)
        cv.rect(arm / 2, w / 2, arm, w)
        cv.rect(w / 2, arm / 2, w, arm)
        cond = (SIGMA * T * 1e-3 * cv.coverage())[None]
        iy, ix = np.mgrid[0:g.ny, 0:g.nx]
        xc, yc = g.xc()[ix], g.yc()[iy]
        ia = np.nonzero((xc >= arm - h) & (xc <= arm) & (yc >= 0) & (yc <= w))
        ib = np.nonzero((xc >= 0) & (xc <= w) & (yc >= arm - h) & (yc <= arm))
        R, _ = two_terminal(g, cond, ia, ib)
        return R / (1.0 / (SIGMA * T * 1e-3)) - 2 * (arm - h - w) / w

    c = AN["l_corner"]
    rows.append(mk(S, "L-bend corner (squares), 0.1 mm cells", 1, l_corner(0.1), c["expected_corner_squares"], 0.02,
                   c["source"], "abs", "squares"))
    if not fast:
        rows.append(mk(S, "L-bend corner (squares), 0.025 mm cells", 1, l_corner(0.025), c["expected_corner_squares"],
                       c["tol_abs_squares_finest"], c["source"], "abs", "squares"))
    c = AN["disc_spreading"]
    r1, r2 = c["r1_mm"], c["r2_mm"]
    exact = math.log(r2 / r1) / (2 * math.pi * SIGMA * T * 1e-3)
    from boardsim.sims.copper import cells_in_shape
    hs = [0.1] if fast else [0.1, 0.05]
    for h in hs:
        g = Grid.covering(-r2 - 1, -r2 - 1, r2 + 1, r2 + 1, h)
        cv = Canvas(g, 4)
        cv.capsule((0, 0), (0, 0), r2)
        cond = (SIGMA * T * 1e-3 * cv.coverage())[None]
        inner = cells_in_shape(g, "circle", 0, 0, 2 * r1, 2 * r1)
        iy, ix = np.mgrid[0:g.ny, 0:g.nx]
        rr = np.hypot(g.xc()[ix], g.yc()[iy])
        R, _ = two_terminal(g, cond, inner, np.nonzero((rr >= r2 - h / 2) & (cond[0] > 0)))
        rows.append(mk(S, f"radial disc spreading resistance, {h:g} mm cells", 1, R, exact,
                       c["tol_rel_at_0p1"], c["source"], unit="ohm"))
    # IPC standards (tier 3: published values)
    for k in REF["ipc2221"]["cases"]:
        w = ipc2221_width_mm(k["current_a"], k["thickness_mil"] * 0.0254, k["temp_rise_c"], k["internal"]) / 0.0254
        rows.append(mk(S, f"IPC-2221 width, 1 A 1 oz 10 K rise, {'internal' if k['internal'] else 'external'}", 3, w,
                       k["width_mil"], REF["ipc2221"]["tol_rel"], REF["ipc2221"]["source"].split(".")[0], unit="mil"))
    ref = REF["ipc2152_fit"]
    for k in ref["cases"]:
        a_ = copper.ipc2152_area_mil2(k["current_a"], k["temp_rise_c"])
        rows.append(mk(S, "IPC-2152 fit: 10 A, 20 K rise, area vs published fit", 3, a_, k["area_mil2_fit"],
                       ref["tol_rel_fit"], "smps.us IPC-2152 fit", unit="mil^2"))
        rows.append(mk(S, "IPC-2152 fit vs IPC-2152 chart reading", 3, a_, k["area_mil2_chart"], ref["tol_rel_chart"],
                       "IPC-2152 Fig. 5-2", unit="mil^2"))
    return rows


# ------------------------------------------------------------------------------- HEAT

def collect_heat(fast: bool) -> list[Row]:
    import numpy as np
    from scipy.special import k0
    from boardsim.sims.heat_grid import make_grid, outline_mask
    from boardsim.sims.heat_solver import Boundary, solve_stack, uniform_stack
    S = "heat"
    rows: list[Row] = []

    def rect(nx, ny, dx):
        poly = [(0, 0), (nx * dx, 0), (nx * dx, ny * dx), (0, ny * dx)]
        g = make_grid(poly, dx)
        return g, outline_mask(g, poly)

    def fixed(h_top=0.0, h_bot=0.0, ta=0.0):
        return Boundary(ambient_c=ta, edges=False, radiation=False, h_top=h_top, h_bottom=h_bot)

    g, m = rect(10, 10, 1.0)
    A, gz = 100e-6, 0.02
    st = uniform_stack(g, m, [1e-3, 1e-3], [gz])
    sol = solve_stack(st, [np.full(g.shape, 0.01), None], None, fixed(0.0, 25.0, 20.0))
    exp_bot = 20 + 1.0 / (25.0 * A)
    rows.append(mk(S, "1-D slab, through-plane (top plane)", 1, np.nanmean(sol.t_planes[0]),
                   exp_bot + 1.0 / (gz * 100), 1e-6, "T_top = Ta + Q/(hA) + Q/G_z", unit="degC"))
    g, m = rect(20, 20, 1.0)
    st = uniform_stack(g, m, [5e-3])
    sol = solve_stack(st, [np.full(g.shape, 0.01)], None, fixed(12.0, 12.0, 30.0))
    rows.append(mk(S, "uniform plate, h on both faces (rise)", 1, np.nanmax(sol.t_planes[0]) - 30,
                   4.0 / (2 * 12.0 * 400e-6), 1e-9, "dT = q/(2hA)", unit="K"))
    g, m = rect(60, 40, 1.0)
    st = uniform_stack(g, m, [0.05, 0.02], [0.01], edge_t_m=[0.8e-3, 0.8e-3])
    q = np.zeros(g.shape)
    q[20, 30] = 2.0
    sol = solve_stack(st, [q, None], None, Boundary(ambient_c=25.0))
    rows.append(mk(S, "energy balance, nonlinear convection + radiation (out/in - 1)", 1,
                   abs(sol.power_out_w - sol.power_in_w) / sol.power_in_w, 0.0, 1e-3,
                   "conservation of energy", "abs", "rel. imbalance"))
    # semi-infinite fin
    dx, nx = 0.5, 800
    g, m = rect(nx, 1, dx)
    kt, h = 0.02, 10.0
    st = uniform_stack(g, m, [kt])
    q = np.zeros(g.shape)
    q[0, 0] = 0.1
    sol = solve_stack(st, [q], None, fixed(h, h))
    mm = math.sqrt(2 * h / kt)
    w = dx * 1e-3
    th0 = 0.1 / (kt * w * mm)
    worst = max(abs(sol.t_planes[0][0, xi] / (th0 * math.exp(-mm * ((xi + 0.5) * w - 0.5 * w))) - 1)
                for xi in (20, 60, 150))
    rows.append(mk(S, "semi-infinite fin, exp(-m x) decay (worst of 3 points)", 1, worst, 0.0, 0.02,
                   "Incropera sec. 3.6 eq. 3.80", "abs", "rel. error"))
    # point source on infinite plate (Bessel K0)
    dx, n = 0.5, 400
    g, m = rect(n, n, dx)
    kt, h = 0.05, 60.0
    st = uniform_stack(g, m, [kt])
    q = np.zeros(g.shape)
    q[n // 2, n // 2] = 1.0
    sol = solve_stack(st, [q], None, fixed(h, h))
    mm = math.sqrt(2 * h / kt)
    worst = max(abs(sol.t_planes[0][n // 2, n // 2 + rc] / (k0(mm * rc * dx * 1e-3) / (2 * math.pi * kt)) - 1)
                for rc in (6, 12, 25))
    rows.append(mk(S, "point source on a thin plate, K0 solution (worst of 3 radii)", 1, worst, 0.0, 0.01,
                   "Carslaw & Jaeger 2-D fin", "abs", "rel. error"))

    # JEDEC theta_JA vs TI datasheets (tier 3)
    from boardsim.sims import heat
    from boardsim.sims import heat_jedec as J
    rec = {(r["part"], r["package"]): r for r in json.loads((BENCH / "heat" / "jedec" / "results.json").read_text())}
    for d in J.DATASHEET_PARTS:
        if fast:
            r = rec.get((d.part, d.package))
            if r is None:
                rows.append(flag(S, f"JEDEC theta_JA {d.part} {d.package}", 3, "skipped", d.source, "no recorded result"))
                continue
            th, note = r["predicted_high_k"], "recorded (benchmarks/heat/jedec/results.json)"
        else:
            b, l = J.jedec_board(d.package, "high", theta_jb=d.theta_jb, theta_jc=d.theta_jc_top, power_w=0.5)
            th = heat.run(b, l, {"cell_mm": 0.5}).data["components"]["U1"]["theta_ja_effective_c_w"]
            note = ""
        rows.append(mk(S, f"JEDEC JESD51-7 theta_JA: {d.part} {d.package}", 3, th, d.theta_ja, 0.25, d.source,
                       unit="C/W", note=(note + "; " if note else "") + "known low bias"))
    return rows


# ------------------------------------------------------------------------------- CIRCUIT

def collect_circuit(fast: bool) -> list[Row]:
    import numpy as np
    from boardsim.spice.runner import find_ngspice
    S = "circuit"
    if not find_ngspice():
        return [flag(S, "all circuit benchmarks", 1, "skipped", "ngspice", "ngspice not installed")]
    from boardsim.model import Board, Component, Load, LoadCase, Supply
    from boardsim.sims import circuit
    from boardsim.spice import models as M
    from boardsim.spice.reference import run_ngspice_case, run_xyce_case
    from boardsim.spice.runner import run_netlist
    rows: list[Row] = []

    r = run_netlist("div\nV1 1 0 10\nR1 1 2 1k\nR2 2 0 3k\n.op\n.end\n")
    rows.append(mk(S, "resistive divider (netlist)", 1, r.plot("operating")["v(2)"][0], 7.5, 1e-6, "V*R2/(R1+R2)", unit="V"))

    def tran_err(net, name, scale):
        p = run_netlist(net).plot("transient")
        return p.scale, p[name]

    R_, C_, V_ = 1e3, 1e-6, 5.0
    t, v = tran_err(f"rc\nV1 1 0 PULSE(0 {V_} 0 1n 1n 1 2)\nR1 1 2 {R_}\nC1 2 0 {C_}\n.tran 1u 5m 0 2u\n.end\n", "v(2)", V_)
    rows.append(mk(S, "RC step response, max error / full scale", 1, np.max(np.abs(v - V_ * (1 - np.exp(-t / (R_ * C_))))) / V_,
                   0.0, 5e-3, "closed form 1-exp(-t/RC)", "abs", "of full scale"))
    R_, L_ = 100.0, 10e-3
    p = run_netlist(f"rl\nV1 1 0 PULSE(0 5 0 1n 1n 1 2)\nR1 1 2 {R_}\nL1 2 0 {L_}\n.tran 100n 500u 0 200n\n.end\n").plot("transient")
    rows.append(mk(S, "RL step response, max error / full scale", 1,
                   np.max(np.abs(-p["i(v1)"] - 5 / R_ * (1 - np.exp(-p.scale * R_ / L_)))) / (5 / R_), 0.0, 5e-3,
                   "closed form", "abs", "of full scale"))
    R_, L_, C_ = 10.0, 1e-3, 1e-6
    a_, w0 = R_ / (2 * L_), 1 / math.sqrt(L_ * C_)
    wd = math.sqrt(w0 ** 2 - a_ ** 2)
    p = run_netlist(f"rlc\nV1 1 0 PULSE(0 1 0 1n 1n 1 2)\nR1 1 2 {R_}\nL1 2 3 {L_}\nC1 3 0 {C_}\n.tran 20n 1m 0 50n\n.end\n").plot("transient")
    tt = p.scale
    rows.append(mk(S, "series RLC step (underdamped), max error / full scale", 1,
                   np.max(np.abs(p["v(3)"] - (1 - np.exp(-a_ * tt) * (np.cos(wd * tt) + a_ / wd * np.sin(wd * tt))))), 0.0,
                   5e-3, "closed form", "abs", "of full scale"))
    R_, C_ = 1e3, 1e-7
    p = run_netlist(f"ac\nV1 1 0 DC 0 AC 1\nR1 1 2 {R_}\nC1 2 0 {C_}\n.ac dec 20 10 1meg\n.end\n").plot("ac")
    hh = 1 / (1 + 2j * np.pi * np.real(p.scale) * R_ * C_)
    rows.append(mk(S, "RC low-pass AC magnitude, worst relative error", 1,
                   np.max(np.abs(np.abs(p["v(2)"]) - np.abs(hh)) / np.abs(hh)), 0.0, 5e-3, "H(jw)=1/(1+jwRC)", "abs", "rel. error"))
    Is, n = 1e-14, 1.0
    v = run_netlist(f"d\nV1 1 0 5\nR1 1 2 1k\nD1 2 0 DM\n.model DM D(IS={Is} N={n})\n.op\n.end\n").plot("operating")["v(2)"][0]
    i_ = (5 - v) / 1e3
    rows.append(mk(S, "Shockley diode + resistor", 1, v, n * M.vt(27.0) * math.log(i_ / Is + 1), 5e-3,
                   "V = n Vt ln(I/Is+1)", unit="V"))

    def board(comps):
        nets = sorted({n for c in comps for n in c.pins.values()})
        return Board(name="t", outline=[(0, 0), (10, 0), (10, 10), (0, 10)], stackup=[], components=comps, nets=nets)

    def comp(ref, pins, value="", **params):
        return Component(ref=ref, value=value, pins=dict(pins), params=params)

    res = circuit.run(board([comp("R1", {"1": "VIN", "2": "MID"}, "1k"), comp("R2", {"1": "MID", "2": "GND"}, "3k")]),
                      LoadCase(supplies=[Supply("VIN", 10.0)]))
    rows.append(mk(S, "board-level divider (Board -> netlist -> ngspice)", 1, res.data["net_voltages_v"]["MID"], 7.5, 1e-6,
                   "V*R2/(R1+R2)", unit="V"))
    res = circuit.run(board([comp("U1", {"1": "VIN", "2": "GND", "3": "VO"}, "LDO", kind="regulator_linear", vout_v=3.3,
                                  quiescent_a=0.004, pinmap={"in": "1", "gnd": "2", "out": "3"})]),
                      LoadCase(supplies=[Supply("VIN", 9.0)], loads=[Load("L", "VO", "GND", current_a=0.2)]))
    rows.append(mk(S, "linear regulator loss (9->3.3 V, 0.2 A)", 1, res.data["dissipation_w"]["U1"],
                   (9 - 3.3) * 0.2 + 9 * 0.004, 1e-3, "(Vin-Vout)*Iout + Vin*Iq", unit="W"))

    def fet_loss(temp):
        b = board([comp("Q1", {"1": "G", "2": "GND", "3": "D"}, "FET", kind="mosfet", rds_on_ohm=0.02,
                        pinmap={"G": "1", "S": "2", "D": "3"})])
        lc = LoadCase(supplies=[Supply("VIN", 12.0), Supply("G", 5.0)], loads=[Load("L", "VIN", "D", current_a=3.0)],
                      temperatures_c={"Q1": temp})
        return circuit.run(b, lc, {"mosfet_states": {"Q1": "on"}}).data["dissipation_w"]["Q1"]

    rows.append(mk(S, "MOSFET conduction loss at 100 C (Rds(on) tempco)", 1, fet_loss(100.0), 9 * 0.02 * (1 + 0.005 * 75),
                   1e-2, "I^2 Rds (1 + tc dT)", unit="W"))

    # tier 2: ngspice-42 reference
    d = BENCH / "circuit" / "ngspice42"
    for case in ["bsim1/test.cir", "filters/lowpass.cir", "general/rtlinv.cir", "jfet/jfet_vds-vgs.cir",
                 "vbic/CEamp.cir", "resistance/res_simple.cir", "mesa/mesa.cir", "transient/fourbitadder.cir"]:
        r = run_ngspice_case(str(d / case), str(d / (case[:-4] + ".out")))
        rows.append(Row(S, f"ngspice-42 regression: {case}", TIERS[2], r.max_error, 0.0,
                        r.max_error, r.tolerance, "pass" if r.status == "pass" else "fail",
                        "ngspice-42 tests/ gold .out", "of full scale", "abs", r.reason))
    man = json.loads((d / "manifest.json").read_text())
    runnable = [c for c in man["cases"] if c["status"] != "excluded"]
    if fast:
        got = {c["case"]: c["status"] for c in runnable}
        note = "recorded manifest"
    else:
        got = {c["case"]: run_ngspice_case(str(d / c["case"]), str(d / (c["case"][:-4] + ".out")), timeout=60).status
               for c in runnable}
        note = ""
    npass = sum(s == "pass" for s in got.values())
    errs = [c["max_error"] for c in runnable if c.get("max_error") is not None and got[c["case"]] == "pass"]
    rows.append(count_row(S, "ngspice-42 regression suite (49 comparable circuits)", 2, npass, len(got), 0.85,
                          "ngspice-42 tests/", (note + "; " if note else "") + "7 fails are stale gold .out (JOURNAL)",
                          typical=statistics.median(errs) if errs else None))
    # Xyce (GPLv3, fetched on demand)
    xd = BENCH / "circuit" / "xyce"
    if not (xd / "IPULSE").is_dir():
        for case in ["IPULSE/ipulse.cir", "NPN_DC/npn1.cir", "VCVS/vcvs.cir"]:
            rows.append(flag(S, f"Xyce regression: {case}", 2, "not fetched", "Xyce_Regression (GPLv3)",
                             "run benchmarks/circuit/tools/fetch_xyce.py"))
        rows.append(flag(S, "Xyce curated subset (73 circuits)", 2, "not fetched", "Xyce_Regression (GPLv3)",
                         "run benchmarks/circuit/tools/fetch_xyce.py"))
    else:
        for case in ["IPULSE/ipulse.cir", "VSIN/bug1679.cir", "RESISTOR_TD/temp_dep.cir", "INDUCTOR/inductor.cir",
                     "NPN_DC/npn1.cir", "VCVS/vcvs.cir", "DIODE/Zener_5229.cir"]:
            c = str(xd / case)
            r = run_xyce_case(c, c + ".prn")
            rows.append(Row(S, f"Xyce regression: {case}", TIERS[2], r.max_error, 0.0, r.max_error, r.tolerance,
                            "pass" if r.status == "pass" else "fail", "Xyce_Regression gold .prn (cross-simulator)",
                            "of full scale", "abs", r.reason))
        xm = json.loads((xd / "manifest.json").read_text())["cases"]
        if fast:
            got = {c["case"]: c["status"] for c in xm}
            note = "recorded manifest"
        else:
            got = {c["case"]: run_xyce_case(str(xd / c["case"]), str(xd / c["case"]) + ".prn", timeout=60).status for c in xm}
            note = ""
        errs = [c["max_error"] for c in xm if c.get("max_error") is not None and got[c["case"]] == "pass"]
        rows.append(count_row(S, "Xyce curated subset (73 circuits, one per test dir)", 2,
                              sum(s == "pass" for s in got.values()), len(got), 0.60, "Xyce_Regression (GPLv3)",
                              (note + "; " if note else "") + "cross-simulator: model/semantics differences are real",
                              typical=statistics.median(errs) if errs else None))
    return rows


# ------------------------------------------------------------------------------- FIRMWARE

def _build_fw_elf() -> str | None:
    if not (shutil.which("arm-none-eabi-gcc") and shutil.which("make")):
        return None
    out = tempfile.mkdtemp(prefix="bsfw_")
    try:
        subprocess.run(["make", "-s", f"BUILD={out}", "EXTRA_DEFS="], cwd=ROOT / "firmware", check=True,
                       capture_output=True, timeout=300)
    except Exception:
        return None
    p = Path(out) / "vbus_stm32g0.elf"
    return str(p) if p.exists() else None


def collect_firmware(fast: bool) -> list[Row]:
    from boardsim import renode as R
    S = "firmware"
    rows: list[Row] = []
    for v, code in [(0.0, 0), (3.3, 4095), (1.65, 2048), (0.6, 745), (1.2, 1489), (5.0, 4095), (-0.1, 0)]:
        rows.append(mk(S, f"ADC code at {v:g} V (12 bit, Vref 3.3 V), model function", 1, R.adc_code(v, 3.3, 12), code,
                       0.0, "round(V/Vref*4095), clipped", "abs", "LSB"))
    sweep = json.loads((BENCH / "firmware" / "results_sweep_g0.json").read_text())
    err = max(abs(r["renode_code"] - r["expected_code"]) for r in sweep["rows"])
    rows.append(mk(S, f"Renode STM32G0 ADC sweep, worst code error ({len(sweep['rows'])} points)", 1, err, 0, 1,
                   "analytic code; Renode run recorded in results_sweep_g0.json", "abs", "LSB", "recorded"))
    ref = json.loads((BENCH / "firmware" / "renode_adc_reference.json").read_text())
    have_renode = R.find_renode() is not None
    elf = None if (fast or not have_renode) else _build_fw_elf()
    if elf:
        from boardsim.model import Board, Component, FirmwareSpec, LoadCase, Supply
        from boardsim.sims import firmware as F
        ratio = 11.0
        board = Board(name="vbus-divider", outline=[(0, 0), (20, 0), (20, 20), (0, 20)], stackup=[],
                      components=[Component("R1", value="100k", pins={"1": "VBUS", "2": "VBUS_SENSE"}, params={"kind": "resistor"}),
                                  Component("R2", value="10k", pins={"1": "VBUS_SENSE", "2": "GND"}, params={"kind": "resistor"}),
                                  Component("U1", value="STM32G071RB", params={"kind": "mcu", "mcu_part": "STM32G071RB"})],
                      nets=["VBUS", "VBUS_SENSE", "GND"])
        for c in ref["cases"]:
            vb = c["mv"] / 1000 * ratio
            lc = LoadCase(supplies=[Supply("VBUS", vb)], net_voltages_v={"VBUS": vb, "VBUS_SENSE": vb / ratio, "GND": 0.0},
                          firmware=FirmwareSpec(elf=elf, run_s=0.1, adc_pins={"PA0": "VBUS_SENSE"},
                                                expect_uart=["boardsim-fw vbus-monitor", "DONE"]))
            r = F.run(board, lc)
            raws = {raw for _, raw in r.data.get("adc_raw", [])}
            rows.append(mk(S, f"Renode 'Should Read ADC' {c['mv']} mV -> {c['code']} (live Renode run)", 2,
                           next(iter(raws)) if len(raws) == 1 else -1, c["code"], 0, "Renode 1.15.3 STM32F072b.robot",
                           "abs", "LSB"))
    else:
        why = "fast mode" if fast else ("Renode not installed" if not have_renode else "arm-none-eabi-gcc/make missing")
        for c in ref["cases"]:
            # the recorded sweep already holds the same two points
            m = next((r for r in sweep["rows"] if abs(r["v_adc"] - c["mv"] / 1000) < 1e-9), None)
            if m:
                rows.append(mk(S, f"Renode 'Should Read ADC' {c['mv']} mV -> {c['code']} (recorded run)", 2,
                               m["renode_code"], c["code"], 0, "Renode 1.15.3 STM32F072b.robot", "abs", "LSB",
                               f"recorded sweep; live run skipped ({why})"))
    rows.append(flag(S, "Renode's own Robot suites (32 tests)", 2, "not fetched", "Renode tests/",
                     "firmware blobs on dl.antmicro.com are blocked by the network (see JOURNAL)"))
    return rows


# ------------------------------------------------------------------------------- CASE

def collect_case(fast: bool) -> list[Row]:
    from scipy.optimize import brentq
    from boardsim.sims import case
    from boardsim.sims.case import (air_props, h_natural, nu_horizontal_down, nu_horizontal_up, nu_vertical_plate,
                                    solve_enclosure, stack_flow_m3_s)
    from boardsim.materials import get_material
    S = "case"
    B = json.loads((BENCH / "case" / "cases.json").read_text())
    rows: list[Row] = []
    b = B["air_properties_incropera_A4"]
    for p in b["points"]:
        a = air_props(p["T_K"] - 273.15)
        worst = max(abs(a[k] / p[k] - 1) for k in ("k", "nu", "Pr"))
        rows.append(mk(S, f"air properties at {p['T_K']} K (worst of k, nu, Pr)", 1, worst, 0.0, b["tol_rel"],
                       b["source"], "abs", "rel. error"))
    b = B["incropera_ex_9_2"]
    i, e = b["inputs"], b["expected"]
    ra = 9.8 * i["beta"] * (i["Ts_c"] - i["Tinf_c"]) * i["H_m"] ** 3 / (i["nu"] * i["alpha"])
    nu = nu_vertical_plate(ra, i["Pr"])
    h = nu * i["k"] / i["H_m"]
    q = h * i["H_m"] * i["W_m"] * (i["Ts_c"] - i["Tinf_c"])
    for nm, ours, ref in (("Ra", ra, e["Ra"]), ("Nu", nu, e["Nu"]), ("h", h, e["h"]), ("heat loss", q, e["q_W"])):
        rows.append(mk(S, f"Incropera Ex. 9.2 vertical plate: {nm}", 1, ours, ref, b["tol_rel"], b["source"].split(":")[0]))
    b = B["cengel_plate_orientations"]
    i, e = b["inputs"], b["expected"]
    L, dT = i["L_m"], i["Ts_c"] - i["Tinf_c"]
    A = L * L
    ra_v = 9.81 * i["beta"] * dT * L ** 3 / i["nu"] ** 2 * i["Pr"]
    hv = nu_vertical_plate(ra_v, i["Pr"]) * i["k"] / L
    lc = A / (4 * L)
    ra_h = 9.81 * i["beta"] * dT * lc ** 3 / i["nu"] ** 2 * i["Pr"]
    hu, hd = nu_horizontal_up(ra_h) * i["k"] / lc, nu_horizontal_down(ra_h) * i["k"] / lc
    for nm, ours, ref in (("vertical h", hv, e["vertical_h"]), ("hot face up h", hu, e["up_h"]),
                          ("hot face down h", hd, e["down_h"]), ("vertical Q", hv * A * dT, e["vertical_Q"])):
        rows.append(mk(S, f"Cengel Ex. 9-3 0.6 m plate: {nm}", 1, ours, ref, b["tol_rel"], "Cengel & Ghajar Ex. 9-3"))
    v = stack_flow_m3_s(2e-4, 0.1, 45.0, 25.0, cd=0.6)
    a_eff = 1 / math.sqrt(2 / 1e-4 ** 2)
    rows.append(mk(S, "chimney (stack) vent flow", 1, v, 0.6 * a_eff * math.sqrt(2 * 9.80665 * 0.1 * 20 / 318.15), 1e-9,
                   "Cd*A*sqrt(2 g H dT/T)", unit="m3/s"))
    Lc, t, k = 100.0, 3.0, get_material("PETG").k_w_mk
    r = solve_enclosure(5.0, (Lc, Lc, Lc), t, "PETG", 20.0, board_size_mm=(80, 80), fixed_h_in=4.0, fixed_h_out=7.0,
                        radiation=False, bottom="free")
    ai, ao = (Lc / 1000) ** 2, ((Lc + 2 * t) / 1000) ** 2
    rface = 1 / (4.0 * ai) + (t / 1000) / (k * 0.5 * (ai + ao)) + 1 / (7.0 * ao)
    rows.append(mk(S, "sealed cube network, internal air rise (5 W)", 1, r["internal_air_c"] - 20.0, 5.0 * rface / 6, 1e-6,
                   "exact series network", unit="K"))
    # tier 3: published enclosure data
    b = B["hoffman_sealed_curve_example"]
    i = b["inputs"]
    dims = tuple(25.4 * d for d in i["inner_size_in"])
    bsize = (0.8 * dims[0], 0.8 * dims[2])
    for q_ in b["points_W"]:
        r = solve_enclosure(q_, dims, i["wall_mm"], i["material"], 25.0, bottom=i["bottom"],
                            board_orientation=i["board_orientation"], board_size_mm=bsize)
        w_ft2 = q_ / (r["exposed_outer_area_m2"] * 10.7639)
        rows.append(mk(S, f"Hoffman sealed-cabinet curve, {q_} W (internal air rise)", 3, r["internal_air_rise_c"],
                       (4.08 * w_ft2 + 1.1) / 1.8, b["tol_rel"], "Hoffman/nVent curve (Elliott Electric guide)", unit="K"))
    r = solve_enclosure(300, dims, i["wall_mm"], i["material"], 25.0, bottom="free", board_orientation="vertical",
                        board_size_mm=bsize)
    rows.append(mk(S, "Hoffman worked example, 300 W: 16.7 K rise", 3, r["internal_air_rise_c"], 16.7, 0.10,
                   "Elliott Electric / Border States", unit="K"))
    b = B["esd_book_wall_flux_20K"]
    cases = b["cases"] if not fast else b["cases"]
    for c in cases:
        dims = tuple(b["box_mm"][1])

        def f(q_, c=c, dims=dims):
            r = solve_enclosure(q_, dims, c["wall_mm"], c["material"], 25.0, bottom="free")
            geo = case._face_geometry(tuple(d / 1000 for d in dims), c["wall_mm"] / 1000)
            a = sum(geo[x]["ao"] for x in geo)
            return sum(geo[x]["ao"] * (r["wall_inner_c"][x] - r["ambient_c"]) for x in geo) / a - 20.0
        q_ = brentq(f, 0.05, 5000, xtol=1e-4)
        r = solve_enclosure(q_, dims, c["wall_mm"], c["material"], 25.0, bottom="free")
        rows.append(mk(S, f"wall heat flux at 20 K, {c['material']} {c['wall_mm']:g} mm, box {dims[0]:g}x{dims[1]:g}x{dims[2]:g}",
                       3, q_ / r["exposed_outer_area_m2"], c["expected_W_m2"], b["tol_rel"],
                       "Electronic Systems Design ch. 5.6 (as quoted)", unit="W/m2"))
    b = B["rule_of_thumb_sealed_plastic_h"]
    lo, hi = b["h_range"]
    mid, half = (lo + hi) / 2, (hi - lo) / 2
    hs = []
    for dims in b["boxes_mm"]:
        for q_ in b["power_W"]:
            hs.append(solve_enclosure(q_, tuple(dims), 2.5, "ABS", 25.0, bottom="free")["effective_h_w_m2k"])
    worst = max(hs, key=lambda x: abs(x - mid))
    rows.append(mk(S, f"sealed small plastic boxes: effective h, worst of {len(hs)} (range {lo}-{hi})", 3, worst, mid,
                   half / mid, "rule of thumb dT = Q/(hA), h 5-6 W/m2K (eng-tips)", unit="W/m2K"))
    return rows


# ------------------------------------------------------------------------------- SYSTEM (measured, TI boards)

def collect_system(mode: str = "recorded", fast: bool = False) -> tuple[list[Row], dict | None]:
    """Rows for the measured tier. mode: recorded (read results.json), run (re-run), skip."""
    S = "system"
    sysdir = BENCH / "system"
    sys.path.insert(0, str(sysdir))
    try:
        import run_system as RS
    finally:
        sys.path.pop(0)
    rp = sysdir / "results.json"
    res = None
    if mode == "run":
        res = RS.run_system(fast=fast, progress=lambda s: print("  system:", s, flush=True))
        if not fast:
            RS.write_results(res)
    elif mode == "recorded" and rp.exists():
        res = json.loads(rp.read_text())
    rows: list[Row] = []
    if res is None:
        for bid in RS.ORDER:
            rows.append(flag(S, f"{bid} end-to-end", 3, "not fetched" if not RS.available(bid) else "skipped",
                             "TI design guide", "no recorded benchmarks/system/results.json"
                             if RS.available(bid) else "TI design files absent"))
        return rows, None
    rec = " (recorded results.json)" if mode == "recorded" else ""
    for bid, b in res["boards"].items():
        if b.get("status") != "run":
            rows.append(flag(S, f"{bid} max FET temperature", 3, "not fetched", "TI design guide",
                             "TI design files absent (gitignored); tools/fetch_and_convert.sh"))
            continue
        for p in b["points"]:
            if "error" in p:
                rows.append(flag(S, f"{bid} {p['point']}", 3, "error", p.get("source", ""), p["error"]))
                continue
            c = p["conditions"]
            label = (f"{bid} {p['point']}: {c['i_rms']:g} A rms, "
                     + (f"{c['duty']:.0%} duty, " if c.get("duty") else "") + f"{c['airflow_lfm']:g} LFM")
            amb = (f"ambient {p['ambient_used_c']:g} C " + ("ASSUMED" if p["ambient_assumed"] else "stated")
                   + f"; image background {p['ambient_image_c']} C")
            r = mk(S, label + " - FET temp rise", 3, p["predicted_rise_c"], p["measured_rise_c"], p["tolerance_rise_frac"],
                   p["source"], unit="K", note=amb + rec)
            r.status = "pass" if abs(p["rise_error_frac"]) <= p["tolerance_rise_frac"] else "fail"
            rows.append(r)
            if "loss_error_frac" in p:
                ml = p["measured_loss"]
                lr = mk(S, label + " - total board loss", 3, p["predicted_loss_w"], ml["loss_w"], res["tolerance_loss_frac"],
                        f"{ml['source']['table']} p.{ml['source']['page']}", unit="W",
                        note=("extrapolated; " if ml["extrapolated"] else "") +
                        ("nearest-duty/airflow table; " if not ml["exact_table_match"] else "") +
                        "loss split undocumented" + rec)
                rows.append(lr)
            lm = p.get("loss_matched")
            if lm:
                r2 = mk(S, label + " - FET temp rise, loss-matched diagnostic", 3, lm["predicted_rise_c"], p["measured_rise_c"],
                        p["tolerance_rise_frac"], p["source"], unit="K",
                        note=f"unexplained {lm['residual_loss_w']} W added to FETs: isolates heat-transfer error" + rec)
                r2.status = "info"          # a diagnostic, not a prediction: not counted in pass/fail
                rows.append(r2)
    return rows, res


# ------------------------------------------------------------------------------- report

COLLECTORS: dict[str, Callable[[bool], list[Row]]] = {
    "power": collect_power, "circuit": collect_circuit, "heat": collect_heat,
    "copper": collect_copper, "firmware": collect_firmware, "case": collect_case,
}


def run_all(fast: bool = False, sims: list[str] | None = None, system: str | None = None) -> tuple[list[Row], dict]:
    rows: list[Row] = []
    timing: dict[str, float] = {}
    want = sims or SIMS + ["system"]
    for s in [x for x in want if x in COLLECTORS]:
        t0 = time.perf_counter()
        try:
            rows += COLLECTORS[s](fast)
        except Exception as e:                      # a crashed collector is a failure, loudly
            rows.append(Row(s, f"{s} benchmark collector", "analytic", None, None, None, None, "error", "",
                            note=f"{type(e).__name__}: {e}"))
        timing[s] = round(time.perf_counter() - t0, 1)
        print(f"  {s}: {timing[s]} s", flush=True)
    sysres = None
    mode = system or ("recorded" if fast else "run")
    if mode != "skip" and "system" in want:
        t0 = time.perf_counter()
        try:
            r, sysres = collect_system(mode, fast)
            rows += r
        except Exception as e:
            rows.append(Row("system", "system benchmarks", "measured", None, None, None, None, "error", "",
                            note=f"{type(e).__name__}: {e}"))
        timing["system"] = round(time.perf_counter() - t0, 1)
        print(f"  system: {timing['system']} s", flush=True)
    return rows, {"timing_s": timing, "system": sysres}


def _fmt(v, unit="") -> str:
    if v is None:
        return "-"
    if isinstance(v, str):
        return v
    a = abs(v)
    s = f"{v:.3e}" if (a != 0 and (a < 1e-3 or a >= 1e5)) else f"{v:.4g}"
    return s


def _err(r: Row) -> str:
    if r.err is None:
        return "-"
    if r.kind == "rel":
        return f"{r.err * 100:+.2f} %"
    return f"{r.err:+.3g}"


def _tol(r: Row) -> str:
    if r.tol is None:
        return "-"
    return f"+/-{r.tol * 100:g} %" if r.kind == "rel" else f"{r.tol:g}"


RELATIVE_UNITS = {"of full scale", "rel. error", "rel. diff"}


def summarise(rows: list[Row]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for s in SIMS + ["system"]:
        rs = [r for r in rows if r.sim == s and r.status != "info"]
        if not rs:
            continue
        ran = [r for r in rs if r.status in ("pass", "fail", "error")]
        def rel_of(r):
            if r.err is None or r.status not in ("pass", "fail"):
                return None
            if r.kind == "rel" or r.unit in RELATIVE_UNITS:
                return abs(r.err)
            return None
        a_err = [x for r in rs if r.tier == TIERS[1] and (x := rel_of(r)) is not None]
        o_err = [x for r in rs if r.tier != TIERS[1] and (x := rel_of(r)) is not None]
        rel = a_err + o_err
        out[s] = {"cases": len(rs), "pass": sum(r.status == "pass" for r in rs),
                  "fail": sum(r.status in ("fail", "error") for r in rs),
                  "not_fetched": sum(r.status == "not fetched" for r in rs), "skipped": sum(r.status == "skipped" for r in rs),
                  "pass_rate": (sum(r.status == "pass" for r in ran) / len(ran)) if ran else None,
                  "median_rel_err": statistics.median(rel) if rel else None,
                  "max_rel_err": max(rel) if rel else None,
                  "median_analytic": statistics.median(a_err) if a_err else None,
                  "median_other": statistics.median(o_err) if o_err else None,
                  "max_other": max(o_err) if o_err else None}
    return out


def to_markdown(rows: list[Row], info: dict, fast: bool) -> str:
    summ = summarise(rows)
    L: list[str] = []
    L.append("# boardsim benchmark scoreboard\n")
    L.append(f"Generated by `python -m boardsim.benchmarks_report{' --fast' if fast else ''}` on "
             f"{time.strftime('%Y-%m-%d')}. Do not edit by hand.\n")
    L.append("Tiers (docs/DESIGN.md): **analytic** = exact hand calculation; **reference simulator** = another "
             "tool's published regression output (ngspice, Xyce, Renode); "
             "**measured** = lab or published empirical data (datasheet theta_JA, IPC charts, Hoffman cabinet curves, TI test reports). Status `not fetched` = external data absent (Xyce files, TI design files), "
             "not a failure; `skipped` = tool missing; `error` counts as a failure; `info` = diagnostic row, not scored. "
             + ("`--fast` run: slow reruns replaced by the recorded results committed beside the data "
                "(marked *recorded* in the notes).\n" if fast else "Full run: nothing recorded was reused.\n"))
    L.append("## Summary\n")
    L.append("| Sim | Cases | Pass | Fail | Not fetched / skipped | Pass rate | Typical error, analytic (median) | "
             "Typical error, reference/measured (median / worst) | Known biases (JOURNAL.md) |")
    L.append("|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for s, d in summ.items():
        pr = "-" if d["pass_rate"] is None else f"{d['pass_rate'] * 100:.0f} %"
        me = "-" if d["median_analytic"] is None else f"{d['median_analytic'] * 100:.2g} %"
        mx = "-" if d["median_other"] is None else f"{d['median_other'] * 100:.2g} % / {d['max_other'] * 100:.2g} %"
        nm = {"system": "system (TI boards, coupled)"}.get(s, s)
        L.append(f"| {nm} | {d['cases']} | {d['pass']} | {d['fail']} | {d['not_fetched']} / {d['skipped']} | {pr} | {me} | {mx} "
                 f"| {KNOWN_BIAS.get(s, '')} |")
    L.append("\nTypical errors are relative errors (cases scored as fraction of full scale included; suite aggregates, "
             "LSB and squares excluded). Pass rate = pass / (pass + fail + error).\n")
    names = {s: s.capitalize() for s in SIMS}
    names["system"] = "System: measured end-to-end (TI reference designs)"
    for s in SIMS + ["system"]:
        rs = [r for r in rows if r.sim == s]
        if not rs:
            continue
        L.append(f"## {names[s]}\n")
        if s == "system":
            L.append(SYSTEM_BLURB)
        L.append("| Case | Tier | Ours | Reference | Error | Tolerance | Result | Source / note |")
        L.append("|---|---|---:|---:|---:|---:|---|---|")
        for r in rs:
            unit = f" {r.unit}" if r.unit and r.ours is not None else ""
            src = r.source + (f" - {r.note}" if r.note else "")
            L.append(f"| {r.case} | {r.tier} | {_fmt(r.ours)}{unit} | {_fmt(r.ref)}{unit} | {_err(r)} | {_tol(r)} | "
                     f"**{r.status}** | {src.replace('|', '/')} |")
        L.append("")
    L.append(system_notes(info.get("system")))
    L.append("\n## Run times\n")
    L.append(", ".join(f"{k} {v} s" for k, v in info["timing_s"].items()) + "\n")
    return "\n".join(L)


SYSTEM_BLURB = (
    "Whole chain on real boards: converted TI layouts (not in git: TI licence) with the stack-up from "
    "`benchmark.json`, FET losses from Rds(on)(T) and RMS current, Power <-> Heat iteration, Copper I^2R "
    "fed back into Heat. Prediction = hottest FET junction; measurement = thermal-camera hottest package surface. "
    "Pass/fail is on the temperature *rise* (tolerance +/-30 %, set loosely and honestly, see below) and on the "
    "total board loss (+/-30 %). Details and every assumption: `benchmarks/system/run_system.py`, "
    "`benchmarks/system/results.json`.\n")


def system_notes(res: dict | None) -> str:
    if not res:
        return ""
    out = ["\n## Reading the measured (TI) results\n"]
    for bid, b in res["boards"].items():
        if b.get("status") != "run":
            out.append(f"- `{bid}`: not fetched (TI design files absent).")
            continue
        pts = [p for p in b["points"] if "error" not in p]
        if not pts:
            continue
        errs = [p["rise_error_frac"] for p in pts]
        losses = [p["loss_error_frac"] for p in pts if "loss_error_frac" in p]
        lm = [p["loss_matched"]["rise_error_frac"] for p in pts if p.get("loss_matched")]
        s = (f"- `{bid}`: rise error {min(errs):+.0%} .. {max(errs):+.0%} over {len(pts)} point(s)")
        if losses:
            s += f"; total-loss error {min(losses):+.0%} .. {max(losses):+.0%}"
        if lm:
            s += f"; with the unexplained loss added to the FETs (diagnostic) {min(lm):+.0%} .. {max(lm):+.0%}"
        out.append(s + ".")
    out.append("\nWhy the temperature is under-predicted where it is: (1) the per-part loss split is not documented, and the "
               "models only account for FET conduction, shunt, gate driver, copper and an estimated switching/diode term - "
               "the measured whole-board loss is larger; (2) ambient is undocumented on three boards (25 C assumed, thermal-image "
               "background 24.6-29.1 C); (3) Heat's known low bias of about 14 % on rise; (4) cables on the power pads and "
               "board orientation are not modelled; (5) predicted Tj vs measured package-surface temperature differ by P*psi_JT. "
               "The `loss-matched` rows add ALL the unexplained loss to the FETs, so they are an upper bound (they over-predict by "
               "+28 % to +100 % rise); the truth lies between the two because the missing loss is really spread over the "
               "capacitors, phase copper, shunts, driver, cables and commutation. 95 %- and 90 %-duty points land close "
               "partly by luck: the estimated switching/diode loss there happens to stand in for the missing loss. "
               "Copper I^2R on 00774 is 1.5-1.8 W with the DC input applied at a bulk-capacitor pad: that value depends on "
               "where the unnamed input terminal really is and should be read as +/- 50 %. Tests assert looser per-board "
               "regression bounds (tests/test_system.py), not the 30 % target.\n")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m boardsim.benchmarks_report", description=__doc__.split("\n")[0])
    ap.add_argument("--fast", action="store_true", help="skip slow reruns; reuse recorded results where they exist")
    ap.add_argument("--json", metavar="OUT", help="also write all rows and the summary as JSON")
    ap.add_argument("--md", default=str(BENCH / "RESULTS.md"), help="markdown output (default benchmarks/RESULTS.md)")
    ap.add_argument("--sims", help="comma list: power,circuit,heat,copper,firmware,case,system")
    ap.add_argument("--system", choices=["recorded", "run", "skip"],
                    help="TI measured benchmarks: read results.json / re-run / skip (default: recorded with --fast, else run)")
    a = ap.parse_args(argv)
    sims = a.sims.split(",") if a.sims else None
    print("running benchmarks" + (" (fast)" if a.fast else ""), flush=True)
    rows, info = run_all(a.fast, sims, a.system)
    md = to_markdown(rows, info, a.fast)
    Path(a.md).write_text(md)
    print("wrote", a.md)
    if a.json:
        Path(a.json).write_text(json.dumps({"rows": [asdict(r) for r in rows], "summary": summarise(rows),
                                            "timing_s": info["timing_s"]}, indent=1))
        print("wrote", a.json)
    summ = summarise(rows)
    for s, d in summ.items():
        pr = "-" if d["pass_rate"] is None else f"{d['pass_rate'] * 100:.0f}%"
        print(f"  {s:9s} cases {d['cases']:3d} pass {d['pass']:3d} fail {d['fail']:2d} "
              f"not-fetched {d['not_fetched']} skipped {d['skipped']}  rate {pr}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
