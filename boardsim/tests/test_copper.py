"""Copper module tests: analytic benchmarks (benchmarks/copper/cases.json), standards values,
convergence, via split, loss map, real-board smoke test, performance."""
from __future__ import annotations

import json
import math
import pathlib
import sys
import time

import numpy as np
import pytest

from boardsim.model import (COPPER_CONDUCTIVITY_S_M as SIGMA, Board, Layer, Load, LoadCase, Pad,
                            Supply, Track, Via)
from boardsim.sims import copper
from boardsim.sims.copper import (Canvas, Grid, Link, Port, cells_in_shape, ipc2152_current,
                                  ipc2221_current, ipc2221_width_mm, solve_mesh,
                                  via_barrel_resistance)

ROOT = pathlib.Path(__file__).resolve().parents[1]
BENCH = ROOT / "benchmarks" / "copper"
CASES = json.loads((BENCH / "cases.json").read_text())
AN = CASES["analytic"]
T = 0.035


def _rect_mesh(x0, y0, x1, y1, h, t=T):
    g = Grid.covering(x0, y0, x1, y1, h)
    cv = Canvas(g, 4)
    cv.rect((x0 + x1) / 2, (y0 + y1) / 2, x1 - x0, y1 - y0)
    return g, cv


def _two_terminal(grid, cond, a_cells, b_cells, i=1.0):
    ports = [Port("a", [(0, *a_cells)], current=i), Port("b", [(0, *b_cells)], voltage=0.0)]
    sol = solve_mesh(grid, cond, ports)
    return sol.port_v["a"] / i, sol


def _strip_cells(grid, xlo, xhi, ylo, yhi):
    iy, ix = np.mgrid[0:grid.ny, 0:grid.nx]
    xc, yc = grid.xc()[ix], grid.yc()[iy]
    m = (xc >= xlo) & (xc <= xhi) & (yc >= ylo) & (yc <= yhi)
    return np.nonzero(m)


# ------------------------------------------------------------------ tier 1: analytic

@pytest.mark.parametrize("name,temp", [("straight_trace", 20.0), ("hot_trace", 100.0)])
def test_straight_trace(name, temp):
    c = AN[name]
    L, w, t = c["length_mm"], c["width_mm"], c["thickness_mm"]
    g = Grid(0, 0, 0.1, int(round(L / 0.1)), int(round(w / 0.1)))
    cond = np.full((1, g.ny, g.nx), SIGMA * t / (1 + 0.00393 * (temp - 20)) * 1e-3)
    iy, ix0 = np.mgrid[0:g.ny, 0:1]
    R, _ = _two_terminal(g, cond, (iy.ravel(), ix0.ravel()), (iy.ravel(), ix0.ravel() + g.nx - 1))
    # port cells are equipotential: effective length L - h
    expect = (1 / SIGMA) * (1 + 0.00393 * (temp - 20)) * (L - 0.1) * 1e-3 / (w * 1e-3 * t * 1e-3)
    assert R == pytest.approx(expect, rel=c["tol_rel"])


def test_straight_trace_via_run_matches_rho_l_over_wt():
    """Full run(): drop between two pads over a trace, with the pad-to-pad length."""
    st = [Layer("F.Cu", "copper", T), Layer("c", "dielectric", 1.5), Layer("B.Cu", "copper", T)]
    L = 24.0
    b = Board("t", [(0, 0), (30, 0), (30, 10), (0, 10)], st,
              pads=[Pad("J", "1", "A", (3, 5), (1, 1)), Pad("J", "2", "A", (3 + L, 5), (1, 1)),
                    Pad("K", "1", "GND", (27, 8), (1, 1)), Pad("K", "2", "GND", (3, 8), (1, 1))],
              tracks=[Track("F.Cu", (3, 5), (3 + L, 5), 1.0, "A"),
                      Track("F.Cu", (3, 8), (27, 8), 3.0, "GND")], nets=["A", "GND"])
    lc = LoadCase(loads=[Load("l", "J.2", "K.1", current_a=1.0)],
                  supplies=[Supply("A", 5.0, "GND", "J.1", "K.2")])
    r = copper.run(b, lc, {"cell_mm": 0.1})
    assert r.ok or not any(f.severity == "error" for f in r.findings)
    R = r.data["nets"]["A"]["ir_drop_v"]
    expect = (L - 1.0) / (1.0 * T * 1e-3 * SIGMA)   # centre-to-centre minus pad width
    assert R == pytest.approx(expect, rel=0.02)
    assert r.data["tracks"][0]["current_a"] == pytest.approx(1.0, rel=1e-3)


def test_diagonal_offgrid_trace():
    c = AN["straight_trace_offgrid_diagonal"]
    L, w, t, h = c["length_mm"], c["width_mm"], c["thickness_mm"], c["cell_mm"]
    a = math.radians(c["angle_deg"])
    p0 = (3.03, 4.07)
    p1 = (p0[0] + L * math.cos(a), p0[1] + L * math.sin(a))
    g = Grid.covering(p0[0] - 2, p0[1] - 2, p1[0] + 2, p1[1] + 2, h)
    cv = Canvas(g, 6)
    cv.capsule(p0, p1, w / 2)
    cond = (SIGMA * t * 1e-3 * cv.coverage())[None]
    # ports: the end caps beyond the cross-section planes s=0 and s=L (so the conductor
    # between the planes has exactly length L and width w)
    iy, ix = np.mgrid[0:g.ny, 0:g.nx]
    sproj = (g.xc()[ix] - p0[0]) * math.cos(a) + (g.yc()[iy] - p0[1]) * math.sin(a)
    cov = cv.coverage()
    pa = np.nonzero((cov > 0) & (sproj < 0))
    pb = np.nonzero((cov > 0) & (sproj > L))
    R, _ = _two_terminal(g, cond, pa, pb)
    assert R == pytest.approx(L / (w * t * 1e-3 * SIGMA), rel=c["tol_rel"])
    # finer grid must do better (first-order convergence)
    h2 = c["fine_cell_mm"]
    g2 = Grid.covering(p0[0] - 2, p0[1] - 2, p1[0] + 2, p1[1] + 2, h2)
    cv2 = Canvas(g2, 6)
    cv2.capsule(p0, p1, w / 2)
    iy, ix = np.mgrid[0:g2.ny, 0:g2.nx]
    s2 = (g2.xc()[ix] - p0[0]) * math.cos(a) + (g2.yc()[iy] - p0[1]) * math.sin(a)
    cov2 = cv2.coverage()
    R2, _ = _two_terminal(g2, (SIGMA * t * 1e-3 * cov2)[None], np.nonzero((cov2 > 0) & (s2 < 0)),
                          np.nonzero((cov2 > 0) & (s2 > L)))
    assert R2 == pytest.approx(L / (w * t * 1e-3 * SIGMA), rel=c["tol_rel_fine"])


def test_parallel_traces_and_current_split():
    c = AN["parallel_traces"]
    h, L, (w1, w2), sp_, t = c["cell_mm"], c["length_mm"], c["widths_mm"], c["spacing_mm"], c["thickness_mm"]
    g = Grid.covering(0, 0, L, w1 + sp_ + w2, h)
    cv = Canvas(g, 4)
    cv.rect(L / 2, w1 / 2, L, w1)
    cv.rect(L / 2, w1 + sp_ + w2 / 2, L, w2)
    cond = (SIGMA * t * 1e-3 * cv.coverage())[None]
    iy, ix = np.nonzero(cv.coverage() > 0)
    left = ix == 0
    right = ix == g.nx - 1
    # join the two traces at both ends with ideal bars (port spans both)
    R, sol = _two_terminal(g, cond, (iy[left], ix[left]), (iy[right], ix[right]), i=c["current_a"])
    Leff = L - h
    R1, R2 = Leff / (w1 * t * 1e-3 * SIGMA), Leff / (w2 * t * 1e-3 * SIGMA)
    assert R == pytest.approx(R1 * R2 / (R1 + R2), rel=c["tol_rel"])
    mid = g.nx // 2
    j = np.nan_to_num(sol.ix[0, :, mid])
    i1 = j[: int(round(w1 / h))].sum()
    i2 = j[-int(round(w2 / h)):].sum()
    assert i1 / (i1 + i2) == pytest.approx(w1 / (w1 + w2), rel=0.01)


def test_via_barrel_resistance_formula_and_run():
    c = AN["via_barrel"]
    d, tp, core, t = c["drill_mm"], c["plating_mm"], c["board_core_mm"], c["thickness_mm"]
    Lz = core + t
    expect = (1 / SIGMA) * Lz * 1e-3 / (math.pi * (d + tp) * tp * 1e-6)
    assert via_barrel_resistance(d, tp, Lz) == pytest.approx(expect, rel=c["tol_rel"])
    # through run(): pad on F.Cu -> via -> pad on B.Cu, drop across the via = I*R
    st = [Layer("F.Cu", "copper", t), Layer("c", "dielectric", core), Layer("B.Cu", "copper", t)]
    b = Board("v", [(0, 0), (10, 0), (10, 10), (0, 10)], st,
              pads=[Pad("J", "1", "A", (5, 5), (1.5, 1.5), ["F.Cu"]),
                    Pad("J", "2", "A", (5, 5), (1.5, 1.5), ["B.Cu"]),
                    Pad("K", "1", "GND", (8, 8), (1, 1)), Pad("K", "2", "GND", (2, 8), (1, 1))],
              vias=[Via((5, 5), d, 0.6, "A", plating_mm=tp)],
              tracks=[Track("F.Cu", (2, 8), (8, 8), 1.0, "GND")], nets=["A", "GND"])
    lc = LoadCase(loads=[Load("l", "J.1", "K.1", current_a=c["current_a"])],
                  supplies=[Supply("A", 3.3, "GND", "J.2", "K.2")])
    r = copper.run(b, lc, {"cell_mm": 0.1})
    assert r.data["vias"], r.summary
    v = r.data["vias"][0]
    assert v["current_a"] == pytest.approx(1.0, rel=1e-3)
    assert r.data["nets"]["A"]["ir_drop_v"] == pytest.approx(v["resistance_ohm"] * 1.0, rel=0.05)
    assert v["resistance_ohm"] == pytest.approx(expect, rel=0.02)


def test_via_array_split():
    c = AN["via_array_split"]
    tp = c["plating_mm"]
    Lz = 1.57
    gs = [1 / via_barrel_resistance(d, tp, Lz) for d in c["drills_mm"]]
    ports = [Port("top", loc=(0, 0, 0), current=10.0), Port("bot", loc=(1, 0, 0), voltage=0.0)]
    g = Grid(0, 0, 1.0, 1, 1)
    cond = np.zeros((2, 1, 1))
    cond[:] = 1.0
    links = [Link("top", "bot", gk, name=f"v{k}") for k, gk in enumerate(gs)]
    sol = solve_mesh(g, cond, [Port("top", [(0, [0], [0])], current=10.0),
                               Port("bot", [(1, [0], [0])], voltage=0.0)], links)
    for k, gk in enumerate(gs):
        assert sol.link_i[f"v{k}"] == pytest.approx(10.0 * gk / sum(gs), rel=c["tol_rel"])
    # identical vias carry equal current
    gi = 1 / via_barrel_resistance(0.3, tp, Lz)
    sol = solve_mesh(g, cond, [Port("top", [(0, [0], [0])], current=8.0),
                               Port("bot", [(1, [0], [0])], voltage=0.0)],
                     [Link("top", "bot", gi, name=f"v{k}") for k in range(4)])
    assert all(sol.link_i[f"v{k}"] == pytest.approx(2.0, rel=c["tol_rel"]) for k in range(4))


def _l_corner_squares(h, arm=10.0, w=1.0):
    """Resistance of an L (two arms of width w, outer length arm) minus straight arms, in squares."""
    x1 = arm
    g = Grid.covering(0, 0, arm, arm, h)
    cv = Canvas(g, 4)
    cv.rect(arm / 2, w / 2, arm, w)             # horizontal arm along the top
    cv.rect(w / 2, arm / 2, w, arm)             # vertical arm down the left
    cov = cv.coverage()
    cond = (SIGMA * T * 1e-3 * cov)[None]
    sq = 1.0 / (SIGMA * T * 1e-3)
    ia = _strip_cells(g, arm - h, arm, 0, w)               # right end of horizontal arm
    ib = _strip_cells(g, 0, w, arm - h, arm)               # bottom end of vertical arm
    R, _ = _two_terminal(g, cond, ia, ib)
    # arm centre-lines: horizontal from x=w/2.. to port, vertical similarly; port-cell inset h/2
    n_straight = 2 * (arm - h - w) / w     # arms from the corner square to the port cell edge
    return R / sq - n_straight


@pytest.mark.slow
def test_l_corner_converges_to_0p559():
    c = AN["l_corner"]
    errs = [abs(_l_corner_squares(h) - c["expected_corner_squares"]) for h in c["cells_mm"]]
    assert errs[-1] < c["tol_abs_squares_finest"], errs
    assert errs[-1] < errs[0]


def test_l_corner_value():
    assert _l_corner_squares(0.1) == pytest.approx(0.559, abs=0.02)


@pytest.mark.slow
def test_disc_spreading_and_grid_convergence():
    c = AN["disc_spreading"]
    r1, r2 = c["r1_mm"], c["r2_mm"]
    exact = math.log(r2 / r1) / (2 * math.pi * SIGMA * T * 1e-3)
    errs = []
    for h in c["cells_mm"]:
        g = Grid.covering(-r2 - 1, -r2 - 1, r2 + 1, r2 + 1, h)
        cv = Canvas(g, 4)
        cv.capsule((0, 0), (0, 0), r2)
        cond = (SIGMA * T * 1e-3 * cv.coverage())[None]
        inner = cells_in_shape(g, "circle", 0, 0, 2 * r1, 2 * r1)
        iy, ix = np.mgrid[0:g.ny, 0:g.nx]
        rr = np.hypot(g.xc()[ix], g.yc()[iy])
        outer = np.nonzero((rr >= r2 - h / 2) & (cond[0] > 0))
        R, _ = _two_terminal(g, cond, inner, outer)
        errs.append(abs(R - exact) / exact)
    assert errs[2] < c["tol_rel_at_0p1"], errs      # h = 0.1
    assert errs[-1] < errs[0]                       # converging


# ------------------------------------------------------------------ tier 3: standards

def test_ipc2221_published_examples():
    for k in CASES["reference"]["ipc2221"]["cases"]:
        w = ipc2221_width_mm(k["current_a"], k["thickness_mil"] * 0.0254, k["temp_rise_c"],
                             k["internal"]) / 0.0254
        assert w == pytest.approx(k["width_mil"], rel=CASES["reference"]["ipc2221"]["tol_rel"])
        i = ipc2221_current(w * 0.0254, k["thickness_mil"] * 0.0254, k["temp_rise_c"], k["internal"])
        assert i == pytest.approx(k["current_a"], rel=1e-9)


def test_ipc2152_fit_published_example():
    ref = CASES["reference"]["ipc2152_fit"]
    for k in ref["cases"]:
        a = copper.ipc2152_area_mil2(k["current_a"], k["temp_rise_c"])
        assert a == pytest.approx(k["area_mil2_fit"], rel=ref["tol_rel_fit"])
        assert a == pytest.approx(k["area_mil2_chart"], rel=ref["tol_rel_chart"])
        # round trip through the public function
        thick = 0.035
        w = a * 0.0254 ** 2 / thick
        assert ipc2152_current(w, thick, k["temp_rise_c"], internal=False) == pytest.approx(
            k["current_a"], rel=1e-9)


# ------------------------------------------------------------------ run(): outputs & findings

def _simple_board(width=0.5, cur=3.0, supply=5.0):
    st = [Layer("F.Cu", "copper", T), Layer("c", "dielectric", 1.5), Layer("B.Cu", "copper", T)]
    b = Board("t", [(0, 0), (40, 0), (40, 10), (0, 10)], st,
              pads=[Pad("J", "1", "V", (3, 3), (1, 1)), Pad("J", "2", "V", (37, 3), (1, 1)),
                    Pad("K", "1", "GND", (37, 7), (1, 1)), Pad("K", "2", "GND", (3, 7), (1, 1))],
              tracks=[Track("F.Cu", (3, 3), (37, 3), width, "V"),
                      Track("F.Cu", (3, 7), (37, 7), 4.0, "GND")], nets=["V", "GND"])
    lc = LoadCase(loads=[Load("l", "J.2", "K.1", current_a=cur)],
                  supplies=[Supply("V", supply, "GND", "J.1", "K.2")])
    return b, lc


def test_findings_overload_and_ir_drop_and_loss_map():
    b, lc = _simple_board(0.3, 3.0, 3.3)
    r = copper.run(b, lc, {"cell_mm": 0.1})
    sev = {(f.severity, f.where) for f in r.findings}
    assert any(f.severity in ("warning", "error") and "IPC" in f.message for f in r.findings), sev
    assert any("IR drop" in f.message or "drop" in f.message for f in r.findings
               if f.severity == "warning"), [f.message for f in r.findings]
    json.dumps(r.data)                                   # JSON-safe
    lm = r.data["loss_map"]
    assert set(lm) >= {"cell_mm", "origin", "layers"}
    total = sum(np.sum(np.array(v)) for v in lm["layers"].values())
    assert total == pytest.approx(r.data["total_loss_w"], rel=1e-6)
    # loss by hand: I^2 R of the trace (R ~ rho L/(w t)) dominates
    R = 34 / (0.3 * T * 1e-3 * SIGMA)
    assert r.data["nets"]["V"]["loss_w"] == pytest.approx(9 * R, rel=0.08)


def test_temperature_raises_resistance():
    b, lc = _simple_board(1.0, 1.0, 12.0)
    r20 = copper.run(b, lc, {"cell_mm": 0.1, "copper_temp_c": 20.0}).data["nets"]["V"]["ir_drop_v"]
    r100 = copper.run(b, lc, {"cell_mm": 0.1, "copper_temp_c": 100.0}).data["nets"]["V"]["ir_drop_v"]
    assert r100 / r20 == pytest.approx(1 + 0.00393 * 80, rel=0.01)


def test_small_drill_gets_default_and_info():
    st = [Layer("F.Cu", "copper", T), Layer("c", "dielectric", 1.5), Layer("B.Cu", "copper", T)]
    b = Board("v", [(0, 0), (10, 0), (10, 10), (0, 10)], st,
              pads=[Pad("J", "1", "A", (5, 5), (1.5, 1.5), ["F.Cu"]),
                    Pad("J", "2", "A", (5, 5), (1.5, 1.5), ["B.Cu"]),
                    Pad("K", "1", "GND", (8, 8), (1, 1)), Pad("K", "2", "GND", (2, 8), (1, 1))],
              vias=[Via((5, 5), 0.0, 0.6, "A")],
              tracks=[Track("F.Cu", (2, 8), (8, 8), 1.0, "GND")], nets=["A", "GND"])
    lc = LoadCase(loads=[Load("l", "J.1", "K.1", current_a=1.0)],
                  supplies=[Supply("A", 3.3, "GND", "J.2", "K.2")])
    r = copper.run(b, lc, {"cell_mm": 0.1})
    assert any(f.severity == "info" and "drill" in f.message.lower() for f in r.findings)
    assert r.data["vias"][0]["resistance_ohm"] > 0


def test_inputs_not_mutated_and_no_load_ok():
    b, lc = _simple_board()
    import copy
    b0, l0 = copy.deepcopy(b), copy.deepcopy(lc)
    copper.run(b, lc, {"cell_mm": 0.2})
    assert b == b0 and lc == l0
    r = copper.run(b, LoadCase(), {"cell_mm": 0.2})
    assert r.sim == "copper" and r.ok


# ------------------------------------------------------------------ real board smoke

def test_real_board_smoke():
    from boardsim.io.kicad import load_pcb
    path = ROOT / "benchmarks/boards/pic_programmer_kicad6/pic_programmer.kicad_pcb.gz"
    board = load_pcb(str(path))
    nets = set(board.nets)
    gnd = "GND" if "GND" in nets else next(n for n in nets if "GND" in n.upper())
    pads = [p for p in board.pads if p.net == gnd]
    pos = [n for n in nets if n.upper() in ("+5V", "VCC", "+12V", "VDD")]
    assert pos, nets
    vnet = pos[0]
    vp = [p for p in board.pads if p.net == vnet]
    assert len(vp) >= 2 and len(pads) >= 2
    src = f"{vp[0].ref}.{vp[0].pin}"
    snk = f"{vp[-1].ref}.{vp[-1].pin}"
    gsrc = f"{pads[0].ref}.{pads[0].pin}"
    gsnk = f"{pads[-1].ref}.{pads[-1].pin}"
    lc = LoadCase(supplies=[Supply(vnet, 5.0, gnd, src, gsnk)],
                  loads=[Load("L", snk, gsrc, current_a=0.5)])
    r = copper.run(board, lc, {"cell_mm": 0.25})
    assert r.sim == "copper"
    assert r.data["nets"], r.summary
    assert r.data["total_loss_w"] > 0
    json.dumps(r.data)


# ------------------------------------------------------------------ performance

@pytest.mark.slow
def test_performance_100x100_4layer():
    sys.path.insert(0, str(BENCH))
    import perf_board
    b, lc = perf_board.build(False)
    t0 = time.perf_counter()
    r = copper.run(b, lc, {"cell_mm": 0.2})
    dt = time.perf_counter() - t0
    assert dt < CASES["performance"]["target_s"] * 1.5, dt   # 1.5x slack for loaded CI machines
    assert r.data["nets"]
