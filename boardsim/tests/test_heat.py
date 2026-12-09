"""Tests + benchmarks for the Heat simulation (see benchmarks/heat/README.md)."""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

import numpy as np
import pytest
from scipy.special import k0

from boardsim import convection as cv
from boardsim.model import Board, Component, Layer, LoadCase, Pad, Track, Via, Zone, to_dict
from boardsim.sims import heat
from boardsim.sims import heat_jedec as J
from boardsim.sims.heat_grid import make_grid, outline_mask
from boardsim.sims.heat_solver import Boundary, LumpedNode, solve_stack, uniform_stack

BOARDS = Path(__file__).resolve().parents[1] / "benchmarks" / "boards"


def rect_grid(nx, ny, dx):
    g = make_grid([(0, 0), (nx * dx, 0), (nx * dx, ny * dx), (0, ny * dx)], dx)
    return g, outline_mask(g, [(0, 0), (nx * dx, 0), (nx * dx, ny * dx), (0, ny * dx)])


def fixed_bc(h_top=0.0, h_bot=0.0, ta=0.0):
    return Boundary(ambient_c=ta, edges=False, radiation=False, h_top=h_top, h_bottom=h_bot)


# ------------------------------------------------------------------ tier 1: analytic

def test_1d_slab_through_plane():
    """Two planes, source on top, h only on the bottom: T_top = Q (1/gz + 1/(h A))."""
    g, m = rect_grid(10, 10, 1.0)
    A = 100e-6
    gz = 0.02          # W/K per cell
    st = uniform_stack(g, m, [1e-3, 1e-3], [gz])
    q = np.zeros(g.shape)
    q += 0.01          # 1 W total
    sol = solve_stack(st, [q, None], None, fixed_bc(0.0, 25.0, 20.0))
    exp_bot = 20 + 1.0 / (25.0 * A)
    exp_top = exp_bot + 1.0 / (gz * 100)
    assert np.nanmean(sol.t_planes[1]) == pytest.approx(exp_bot, rel=1e-6)
    assert np.nanmean(sol.t_planes[0]) == pytest.approx(exp_top, rel=1e-6)


def test_uniform_plate_uniform_h():
    """Uniform heating, h on both faces: T - Ta = q/(2 h A)."""
    g, m = rect_grid(20, 20, 1.0)
    st = uniform_stack(g, m, [5e-3])
    q = np.full(g.shape, 0.01)
    h = 12.0
    sol = solve_stack(st, [q], None, fixed_bc(h, h, 30.0))
    area = 400e-6
    dt = 4.0 / (2 * h * area)
    assert np.nanmax(sol.t_planes[0]) - 30 == pytest.approx(dt, rel=1e-9)
    assert np.nanmin(sol.t_planes[0]) - 30 == pytest.approx(dt, rel=1e-9)


def test_energy_balance_nonlinear():
    """Natural convection + radiation + edges: in = out to 0.1% (here far better)."""
    g, m = rect_grid(60, 40, 1.0)
    st = uniform_stack(g, m, [0.05, 0.02], [0.01], edge_t_m=[0.8e-3, 0.8e-3])
    q = np.zeros(g.shape)
    q[20, 30] = 2.0
    sol = solve_stack(st, [q, None], None, Boundary(ambient_c=25.0))
    assert sol.converged
    assert abs(sol.power_out_w - sol.power_in_w) / sol.power_in_w < 1e-3
    assert sum(sol.heat_paths_w.values()) == pytest.approx(2.0, rel=1e-3)


def test_fin_infinite_strip():
    """Semi-infinite fin: theta(x) = theta0 exp(-m x), m = sqrt(2h/(kt)) (both faces)."""
    dx = 0.5
    nx = 800
    g, m = rect_grid(nx, 1, dx)
    kt, h = 0.02, 10.0        # W/K sheet conductance
    st = uniform_stack(g, m, [kt])
    q = np.zeros(g.shape)
    Q = 0.1
    q[0, 0] = Q
    sol = solve_stack(st, [q], None, fixed_bc(h, h))
    mm = math.sqrt(2 * h / kt)           # 1/m
    w = dx * 1e-3
    # cell-centred: heat enters first cell; theta(x) = Q/(kt w m) exp(-m x) with x measured
    # from the face of the first cell (x = centre - dx/2) -> small half-cell correction.
    th0 = Q / (kt * w * mm)
    for xi in (20, 60, 150):
        xc = (xi + 0.5) * dx * 1e-3
        exp = th0 * math.exp(-mm * (xc - 0.5 * w))
        assert sol.t_planes[0][0, xi] == pytest.approx(exp, rel=0.02)


def test_point_source_spreading_bessel():
    """Point source on a large thin plate with two-face h: T = Q K0(m r) / (2 pi kt)."""
    dx = 0.5
    n = 400
    g, m = rect_grid(n, n, dx)
    kt, h = 0.05, 60.0   # 1/m = 14 mm << domain half-width 100 mm
    st = uniform_stack(g, m, [kt])
    q = np.zeros(g.shape)
    q[n // 2, n // 2] = 1.0
    sol = solve_stack(st, [q], None, fixed_bc(h, h))
    mm = math.sqrt(2 * h / kt)
    for r_cells in (6, 12, 25):
        r = r_cells * dx * 1e-3
        exp = k0(mm * r) / (2 * math.pi * kt)
        assert sol.t_planes[0][n // 2, n // 2 + r_cells] == pytest.approx(exp, rel=0.01)


def test_disc_spreading_resistance_vs_bessel_far_field():
    """Heat entering a plate through a disc of radius a: far field matches the point-source
    solution with the same total power (spreading is Q-only beyond a few radii)."""
    dx = 0.25
    n = 600
    g, m = rect_grid(n, n, dx)
    kt, h = 0.04, 60.0
    st = uniform_stack(g, m, [kt])
    xs = (np.arange(n) + 0.5) * dx
    X, Y = np.meshgrid(xs, xs)
    cx = cy = n * dx / 2
    disc = ((X - cx) ** 2 + (Y - cy) ** 2) <= 3.0 ** 2
    q = disc / disc.sum() * 2.0
    sol = solve_stack(st, [q], None, fixed_bc(h, h))
    mm = math.sqrt(2 * h / kt)
    r = 15.0e-3
    exp = 2.0 * k0(mm * r) / (2 * math.pi * kt)
    ix = int(round((cx + 15.0) / dx - 0.5))
    assert sol.t_planes[0][n // 2, ix] == pytest.approx(exp, rel=0.03)


# ------------------------------------------------------------------ convection correlations

def test_air_properties_table_a4():
    p = cv.air_props(26.85)  # 300 K
    assert p.nu == pytest.approx(15.89e-6, rel=1e-3)
    assert p.k == pytest.approx(26.3e-3, rel=1e-3)
    assert p.pr == pytest.approx(0.707, rel=1e-3)
    assert p.alpha == pytest.approx(22.5e-6, rel=0.01)   # Table A.4: 22.5e-6


def test_churchill_chu_vertical_reference_values():
    # Incropera eq 9.26 evaluated by hand at Pr = 0.7 (Ra 1e9 -> Nu 122.6)
    assert cv.nu_vertical(1e9, 0.7) == pytest.approx(
        (0.825 + 0.387 * 1e9 ** (1 / 6) / (1 + (0.492 / 0.7) ** (9 / 16)) ** (8 / 27)) ** 2)
    assert cv.nu_vertical(1e9, 0.7) == pytest.approx(122.6, rel=0.005)
    # laminar form 9.27 is the laminar-only fit, ~15% below the all-Ra 9.26 (Incropera notes 9.26 is less accurate for laminar)
    assert cv.nu_vertical(1e8, 0.7, laminar_form=True) == pytest.approx(
        cv.nu_vertical(1e8, 0.7), rel=0.2)


def test_horizontal_plate_textbook_example():
    """Incropera Ex. 9.3-style check: 0.5 m square plate at 350 K... evaluated with Table A.4
    air at film T = 325 K interpolated; Ra, Nu, h from eqs 9.30/9.31 by hand."""
    L = 0.5 * 0.5 / (4 * 0.5)          # A/P = 0.125 m
    p = cv.air_props(51.85)            # film 325 K
    ra = cv.rayleigh(50.0, L, p)
    nu = 0.54 * ra ** 0.25
    h = cv.h_natural_horizontal(77.0, 27.0, L, "up", p)
    assert h == pytest.approx(nu * p.k / L, rel=1e-12)
    assert 4.0 < h < 7.0                                  # sanity: ~5 W/m2K
    hd = cv.h_natural_horizontal(77.0, 27.0, L, "down", p)
    assert hd < h                                         # facing down is worse


def test_forced_laminar_flat_plate():
    """Incropera eq 7.30: u=2 m/s over 0.1 m at 300 K: Re=12587, Nu=0.664 Re^.5 Pr^(1/3)=66.4."""
    p = cv.air_props(26.85)
    re = 2.0 * 0.1 / p.nu
    assert re == pytest.approx(12587, rel=1e-3)
    nu = cv.nu_forced_plate(re, p.pr)
    assert nu == pytest.approx(0.664 * re ** 0.5 * p.pr ** (1 / 3), rel=1e-12)
    assert cv.h_forced_plate(2.0, 0.1, 26.85, p) == pytest.approx(nu * p.k / 0.1)
    assert cv.h_forced_plate(2.0, 0.1, 26.85, p) == pytest.approx(17.4, rel=0.03)


def test_radiation_secant():
    h = cv.h_radiation(80.0, 20.0, 0.9)
    q = 0.9 * cv.SIGMA * ((80 + 273.15) ** 4 - (20 + 273.15) ** 4)
    assert h * 60.0 == pytest.approx(q, rel=1e-12)
    assert 6.0 < h < 7.5


# ------------------------------------------------------------------ run() on small boards

def simple_board(w=40.0, h=30.0, layers=2, via=True, power=0.3, **cparams):
    cu = 0.035
    if layers == 2:
        stack = [Layer("F.Cu", "copper", cu), Layer("core", "dielectric", 1.53),
                 Layer("B.Cu", "copper", cu)]
    else:
        stack = [Layer("F.Cu", "copper", cu), Layer("p1", "dielectric", 0.2),
                 Layer("In1.Cu", "copper", 0.0175), Layer("c", "dielectric", 1.0),
                 Layer("In2.Cu", "copper", 0.0175), Layer("p2", "dielectric", 0.2),
                 Layer("B.Cu", "copper", cu)]
    pads = [Pad("U1", "1", "N", (w / 2 - 1, h / 2), (1.5, 2.0)),
            Pad("U1", "2", "N", (w / 2 + 1, h / 2), (1.5, 2.0))]
    zones = [Zone("B.Cu", "GND", [(1, 1), (w - 1, 1), (w - 1, h - 1), (1, h - 1)])]
    vias = [Via((w / 2, h / 2 + 2.5), 0.3, 0.6, "N")] if via else []
    comp = Component("U1", at=(w / 2, h / 2), params={"kind": "ic", "power_w": power, **cparams})
    return Board("t", [(0, 0), (w, 0), (w, h), (0, h)], stack, [comp], pads, [], vias, zones)


def test_run_contract_and_energy():
    b = simple_board()
    before = to_dict(b)
    r = heat.run(b, LoadCase(ambient_c=25.0), {"cell_mm": 0.5})
    assert to_dict(b) == before                      # pure
    assert r.sim == "heat" and r.ok
    json.dumps(to_dict(r))                           # JSON-safe
    eb = r.data["energy_balance"]
    assert eb["rel_error"] < 1e-3 and eb["power_in_w"] == pytest.approx(0.3)
    assert r.assumptions and r.uncertainty and r.engine
    assert r.data["components"]["U1"]["tj_c"] > 25
    assert set(r.data["layers"]) == {"F.Cu", "B.Cu"}
    for k in ("top_convection_w_m2k", "bottom_convection_w_m2k"):
        assert r.data["h_w_m2k"][k] > 0
    assert sum(r.data["heat_paths_w"].values()) == pytest.approx(0.3, rel=1e-3)


def test_findings_tj_max():
    b = simple_board(power=3.0, tj_max_c=60.0, theta_jb_c_w=20.0)
    r = heat.run(b, LoadCase(), {"cell_mm": 0.5})
    assert any(f.severity == "error" and f.where == "U1" for f in r.findings)
    assert not r.ok


def test_dissipation_from_load_and_override():
    b = simple_board(power=0.0)
    r1 = heat.run(b, LoadCase(dissipation_w={"U1": 0.5}), {"cell_mm": 0.5})
    r2 = heat.run(b, LoadCase(dissipation_w={"U1": 0.5}, overrides={"U1": {"power_w": 1.0}}),
                  {"cell_mm": 0.5})
    assert r1.data["energy_balance"]["power_in_w"] == pytest.approx(0.5)
    assert r2.data["energy_balance"]["power_in_w"] == pytest.approx(1.0)


def test_more_copper_and_vias_run_cooler():
    base = simple_board(via=False)
    base.zones = []
    cooler = simple_board(via=False)          # with back-side pour
    t0 = heat.run(base, LoadCase(), {"cell_mm": 0.5}).data["layers"]["F.Cu"]["max_c"]
    t1 = heat.run(cooler, LoadCase(), {"cell_mm": 0.5}).data["layers"]["F.Cu"]["max_c"]
    assert t1 < t0
    # via farm under the part
    vb = simple_board(via=False)
    vb.vias = [Via((20 + i * 0.5 - 1, 15 + j * 0.5 - 1), 0.3, 0.6, "N")
               for i in range(5) for j in range(5)]
    t2 = heat.run(vb, LoadCase(), {"cell_mm": 0.5}).data["layers"]["F.Cu"]["max_c"]
    assert t2 < t1


def test_tiny_drill_vias_get_default_drill():
    b0 = simple_board(via=False)
    b1 = simple_board(via=False)
    b1.vias = [Via((20 + 0.5 * i, 17.0), 0.03, 0.2, "N") for i in range(10)]
    r0 = heat.run(b0, LoadCase(), {"cell_mm": 0.5})
    r1 = heat.run(b1, LoadCase(), {"cell_mm": 0.5})
    b2 = simple_board(via=False)
    b2.vias = [Via((20 + 0.5 * i, 17.0), 0.3, 0.6, "N") for i in range(10)]
    r2 = heat.run(b2, LoadCase(), {"cell_mm": 0.5})
    assert r1.data["grid"]["via_barrels"] == 10          # drill < 0.05 mm -> 0.3 mm default
    assert r1.data["layers"]["F.Cu"]["max_c"] == pytest.approx(
        r2.data["layers"]["F.Cu"]["max_c"], abs=3.0)   # (annular-ring copper differs)
    assert r1.data["layers"]["F.Cu"]["max_c"] < r0.data["layers"]["F.Cu"]["max_c"]


def test_airflow_and_orientation():
    b = simple_board()
    still = heat.run(b, LoadCase(), {"cell_mm": 1.0}).data["board_max_c"]
    fan = heat.run(b, LoadCase(airflow_m_s=3.0), {"cell_mm": 1.0}).data["board_max_c"]
    vert = heat.run(b, LoadCase(), {"cell_mm": 1.0, "orientation": "vertical"}).data["board_max_c"]
    assert fan < still
    assert vert != still


def test_loss_map_resampled_and_conserved():
    b = simple_board(power=0.0)
    lm = {"cell_mm": 2.0, "origin": [0.0, 0.0],
          "layers": {"F.Cu": [[0.0] * 20 for _ in range(15)]}}
    lm["layers"]["F.Cu"][7][10] = 1.5
    lm["layers"]["B.Cu"] = [[0.01] * 20 for _ in range(15)]
    r = heat.run(b, LoadCase(), {"cell_mm": 0.5, "loss_map": lm})
    assert r.ok
    assert r.data["energy_balance"]["power_in_w"] == pytest.approx(1.5 + 3.0, rel=1e-6)
    assert r.data["energy_balance"]["rel_error"] < 1e-3


def test_two_resistor_case_top():
    b = simple_board(power=1.0, theta_jb_c_w=10.0, theta_jc_c_w=20.0, body_size_mm=[5, 5])
    r = heat.run(b, LoadCase(), {"cell_mm": 0.5})
    c = r.data["components"]["U1"]
    assert c["case_top_c"] is not None and c["tj_c"] > c["case_top_c"] > 25
    assert c["tj_c"] > c["board_under_c"] + 5.0         # at least part of the 10 C/W


def test_theta_ja_only_fallback_flagged():
    b = simple_board(power=1.0, theta_ja_c_w=100.0)
    r = heat.run(b, LoadCase(), {"cell_mm": 0.5})
    assert "fallback" in r.data["components"]["U1"]["model"]
    assert any(f.severity == "info" and "theta_JA" in f.message for f in r.findings)


def test_failure_returns_not_ok():
    b = simple_board()
    b.stackup = []
    r = heat.run(b, LoadCase(), {})
    assert r.ok is False and "failed" in r.summary


@pytest.mark.slow
def test_performance_100mm_4layer():
    w = 100.0
    b = simple_board(w, w, layers=4 and 3)
    b.stackup = [Layer("F.Cu", "copper", 0.035), Layer("p1", "dielectric", 0.2),
                 Layer("In1.Cu", "copper", 0.0175), Layer("c", "dielectric", 1.0),
                 Layer("In2.Cu", "copper", 0.0175), Layer("p2", "dielectric", 0.2),
                 Layer("B.Cu", "copper", 0.035)]
    b.zones = [Zone(n, "GND", [(2, 2), (98, 2), (98, 98), (2, 98)]) for n in ("In1.Cu", "In2.Cu")]
    b.tracks = [Track("F.Cu", (5 + i * 3, 5), (5 + i * 3, 95), 0.3, "N") for i in range(30)]
    b.vias = [Via((10 + 4 * i, 10 + 4 * j), 0.3, 0.6, "N") for i in range(20) for j in range(20)]
    t0 = time.perf_counter()
    r = heat.run(b, LoadCase(), {"cell_mm": 0.5})
    dt = time.perf_counter() - t0
    assert r.ok and dt < 10.0, dt
    assert r.data["energy_balance"]["rel_error"] < 1e-3


# ------------------------------------------------------------------ tier 3: JEDEC vs TI datasheets

def _jedec_cases():
    return [(d, k) for d in J.DATASHEET_PARTS for k in ("high",)]


@pytest.mark.slow
@pytest.mark.parametrize("part", J.DATASHEET_PARTS, ids=lambda d: f"{d.part}-{d.package}")
def test_jedec_theta_ja_vs_datasheet(part):
    """Predicted theta_JA on the JESD51-7 high-K board within 25% of the TI datasheet value
    (SOT-23 hotter parts: 25%; the model is biased low by ~10-18%, see docs/notes/heat.md)."""
    b, l = J.jedec_board(part.package, "high", theta_jb=part.theta_jb, theta_jc=part.theta_jc_top,
                         power_w=0.5)
    r = heat.run(b, l, {"cell_mm": 0.5})
    th = r.data["components"]["U1"]["theta_ja_effective_c_w"]
    err = th / part.theta_ja - 1
    assert abs(err) < 0.25, (part, th, err)


@pytest.mark.slow
def test_low_k_board_hotter_than_high_k():
    for pkg, d in (("SOIC-8", 124.7),):
        bh, l = J.jedec_board(pkg, "high", theta_jb=67.9, theta_jc=66.9)
        bl, _ = J.jedec_board(pkg, "low", theta_jb=67.9, theta_jc=66.9)
        th = heat.run(bh, l, {"cell_mm": 0.5}).data["components"]["U1"]["theta_ja_effective_c_w"]
        tl = heat.run(bl, l, {"cell_mm": 0.5}).data["components"]["U1"]["theta_ja_effective_c_w"]
        assert tl > 1.15 * th


# ------------------------------------------------------------------ real boards

@pytest.mark.slow
@pytest.mark.parametrize("path", ["tinytapeout_demo/tinytapeout-demo.kicad_pcb.gz",
                                  "pic_programmer_kicad6/pic_programmer.kicad_pcb.gz"])
def test_real_board_smoke(path):
    from boardsim.io.kicad import load_pcb
    b = load_pcb(BOARDS / path)
    refs = [c.ref for c in b.components if c.ref.startswith("U")][:3] or \
           [c.ref for c in b.components][:3]
    l = LoadCase(ambient_c=25.0, dissipation_w={r: 1.0 for r in refs})
    t0 = time.perf_counter()
    r = heat.run(b, l, {})
    assert r.ok or any(f.severity == "error" for f in r.findings)
    assert r.data["energy_balance"]["power_in_w"] == pytest.approx(len(refs))
    assert r.data["energy_balance"]["rel_error"] < 1e-3
    assert r.data["board_max_c"] > 25.5
    assert time.perf_counter() - t0 < 30
