"""Tests + benchmarks for the Case simulation (enclosure thermal network, materials)."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from boardsim.materials import get_material, list_materials
from boardsim.model import (Board, Component, Enclosure, Layer, LoadCase, Pad, SimResult,
                            to_dict)
from boardsim.sims import case
from boardsim.sims.case import (air_props, check_material_limits, h_natural,
                                nu_flat_plate_forced, nu_horizontal_cavity,
                                nu_horizontal_down, nu_horizontal_up, nu_vertical_cavity,
                                nu_vertical_plate, solve_enclosure, stack_flow_m3_s)

BENCH = json.loads((Path(__file__).resolve().parents[1] / "benchmarks" / "case" /
                    "cases.json").read_text())


def rel(a, b):
    return abs(a - b) / abs(b)


# ------------------------------------------------------------------ materials

def test_materials_complete_and_cited():
    need = ["PLA", "PETG", "ABS", "ASA", "PC", "PA12", "PA6-GF", "PC-ABS", "Al6061", "FR4",
            "solder-mask"]
    for k in need:
        m = get_material(k)
        assert m.k_w_mk > 0 and 0 < m.emissivity <= 1 and m.density_kg_m3 > 0
        assert m.source and m.value_kind
        if m.kind == "polymer":
            assert m.softening_limit_c() is not None
            assert m.hdt_045_c is not None and m.ul94
    assert get_material("aluminium").key == "Al6061"
    assert get_material("petg").key == "PETG"
    assert "PETG" in list_materials()
    # ordering sanity: PLA softest, PA6-GF hottest of the polymers
    lims = {k: get_material(k).softening_limit_c() for k in ("PLA", "PETG", "ABS", "PC",
                                                                 "PA6-GF")}
    assert lims["PLA"] < lims["PETG"] < lims["ABS"] < lims["PC"] < lims["PA6-GF"]
    with pytest.raises(KeyError):
        get_material("unobtainium")


# ------------------------------------------------------------------ correlations (tier 1)

def test_air_properties_vs_incropera_table():
    b = BENCH["air_properties_incropera_A4"]
    for p in b["points"]:
        a = air_props(p["T_K"] - 273.15)
        for key in ("k", "nu", "Pr"):
            assert rel(a[key], p[key]) < b["tol_rel"], (p["T_K"], key, a[key], p[key])


def test_churchill_chu_incropera_example_9_2():
    b = BENCH["incropera_ex_9_2"]
    i, e = b["inputs"], b["expected"]
    ra = 9.8 * i["beta"] * (i["Ts_c"] - i["Tinf_c"]) * i["H_m"] ** 3 / (i["nu"] * i["alpha"])
    assert rel(ra, e["Ra"]) < b["tol_rel"]
    nu = nu_vertical_plate(ra, i["Pr"])
    assert rel(nu, e["Nu"]) < b["tol_rel"]
    h = nu * i["k"] / i["H_m"]
    assert rel(h, e["h"]) < b["tol_rel"]
    q = h * i["H_m"] * i["W_m"] * (i["Ts_c"] - i["Tinf_c"])
    assert rel(q, e["q_W"]) < b["tol_rel"]


def test_plate_orientations_cengel():
    b = BENCH["cengel_plate_orientations"]
    i, e = b["inputs"], b["expected"]
    L, dT = i["L_m"], i["Ts_c"] - i["Tinf_c"]
    A = L * L
    ra_v = 9.81 * i["beta"] * dT * L ** 3 / i["nu"] ** 2 * i["Pr"]
    h_v = nu_vertical_plate(ra_v, i["Pr"]) * i["k"] / L
    lc = A / (4 * L)
    ra_h = 9.81 * i["beta"] * dT * lc ** 3 / i["nu"] ** 2 * i["Pr"]
    h_up = nu_horizontal_up(ra_h) * i["k"] / lc
    h_dn = nu_horizontal_down(ra_h) * i["k"] / lc
    tol = b["tol_rel"]
    assert rel(h_v, e["vertical_h"]) < tol and rel(h_v * A * dT, e["vertical_Q"]) < tol
    assert rel(h_up, e["up_h"]) < tol and rel(h_up * A * dT, e["up_Q"]) < tol
    assert rel(h_dn, e["down_h"]) < tol and rel(h_dn * A * dT, e["down_Q"]) < tol
    # the same via our property functions (props from Sutherland, not the table)
    assert rel(h_natural("vertical", 90, 30, 0.6), e["vertical_h"]) < 0.03
    assert rel(h_natural("up", 90, 30, 0.15), e["up_h"]) < 0.03
    assert rel(h_natural("down", 90, 30, 0.15), e["down_h"]) < 0.03
    # stability flips with the sign of dT: cold plate facing down == hot plate facing up
    assert rel(h_natural("down", 30, 90, 0.15), h_natural("up", 90, 30, 0.15)) < 1e-9


def test_other_correlations_hand_calcs():
    assert rel(nu_flat_plate_forced(1e5, 0.7), 0.664 * 1e5 ** 0.5 * 0.7 ** (1 / 3)) < 1e-12
    assert rel(nu_flat_plate_forced(1e6, 0.7), (0.037 * 1e6 ** 0.8 - 871) * 0.7 ** (1 / 3)) \
        < 1e-12
    assert nu_horizontal_cavity(1000) == 1.0
    assert rel(nu_horizontal_cavity(1e5),
               1 + 1.44 * (1 - 1708 / 1e5) + ((1e5 / 5830) ** (1 / 3) - 1)) < 1e-12
    assert nu_vertical_cavity(500, 0.7, 5) == 1.0
    assert rel(nu_vertical_cavity(1e5, 0.7, 5), 0.22 * (0.7 / 0.9 * 1e5) ** 0.28 * 5 ** -0.25) \
        < 1e-12


def test_stack_flow_formula():
    # 2 x 1 cm2 openings, 0.1 m apart, 20 K inside 45 degC: Cd*A_eff*sqrt(2 g H dT/T_in)
    v = stack_flow_m3_s(2e-4, 0.1, 45.0, 25.0, cd=0.6)
    a_eff = 1 / math.sqrt(2 / 1e-4 ** 2)
    assert rel(v, 0.6 * a_eff * math.sqrt(2 * 9.80665 * 0.1 * 20 / 318.15)) < 1e-12
    assert stack_flow_m3_s(2e-4, 0.1, 20.0, 25.0) == 0.0


# ------------------------------------------------------------------ network (tier 1)

def test_sealed_cube_energy_balance_analytic():
    """Constant h, no radiation, cube (symmetric -> no lateral flow): exact series network."""
    L, t, k = 100.0, 3.0, get_material("PETG").k_w_mk
    q, h_in, h_out, amb = 5.0, 4.0, 7.0, 20.0
    r = solve_enclosure(q, (L, L, L), t, "PETG", amb, board_size_mm=(80, 80),
                        fixed_h_in=h_in, fixed_h_out=h_out, radiation=False, bottom="free")
    ai = (L / 1000) ** 2
    ao = ((L + 2 * t) / 1000) ** 2
    am = 0.5 * (ai + ao)
    r_face = 1 / (h_in * ai) + (t / 1000) / (k * am) + 1 / (h_out * ao)
    t_air = amb + q * r_face / 6
    assert rel(r["internal_air_c"] - amb, t_air - amb) < 1e-6
    # board: two faces of 80x80 mm at h_in
    assert rel(r["board_surface_c"] - r["internal_air_c"],
               q / (h_in * 2 * 0.08 ** 2)) < 1e-6
    # thin-wall conduction: each face carries q/6
    for f in case.FACES:
        dT = r["wall_inner_c"][f] - r["wall_outer_c"][f]
        assert rel(dT, (q / 6) * (t / 1000) / (k * am)) < 1e-6
    assert abs(r["energy_balance_error_w"]) < 1e-6


def test_thin_wall_conduction_aluminium_vs_plastic():
    kw = dict(q_w=10, inner_size_mm=(150, 100, 50), ambient_c=25, bottom="free")
    al = solve_enclosure(wall_mm=2, material="Al6061", **kw)
    pl = solve_enclosure(wall_mm=2, material="PETG", **kw)
    d_al = max(al["wall_inner_c"][f] - al["wall_outer_c"][f] for f in case.FACES)
    d_pl = max(pl["wall_inner_c"][f] - pl["wall_outer_c"][f] for f in case.FACES)
    assert d_al < 0.01 < d_pl
    # aluminium spreads: faces nearly isothermal
    spread_al = max(al["wall_outer_c"].values()) - min(al["wall_outer_c"].values())
    spread_pl = max(pl["wall_outer_c"].values()) - min(pl["wall_outer_c"].values())
    assert spread_al < 0.35 * spread_pl


@pytest.mark.parametrize("material", ["PETG", "Al6061", "Al6061-anodized"])
@pytest.mark.parametrize("vents", [0.0, 400.0])
@pytest.mark.parametrize("air", [0.0, 2.0])
def test_energy_balance_closes_and_converges(material, vents, air):
    r = solve_enclosure(4.0, (120, 80, 40), 2.0, material, 30.0, airflow_m_s=air,
                        vents_area_mm2=vents, board_size_mm=(90, 60))
    assert r["converged"]
    assert abs(r["energy_balance_error_w"]) < 1e-4
    assert r["board_surface_c"] > r["internal_air_c"] > 30.0
    json.dumps(r)


def test_zero_power_is_ambient():
    r = solve_enclosure(0.0, (100, 70, 30), 2, "PLA", 22.0)
    assert abs(r["internal_air_c"] - 22.0) < 1e-6


# ------------------------------------------------------------------ published data (tier 3)

def test_hoffman_sealed_enclosure_curve():
    b = BENCH["hoffman_sealed_curve_example"]
    i = b["inputs"]
    dims = tuple(25.4 * d for d in i["inner_size_in"])
    bsize = (0.8 * dims[0], 0.8 * dims[2])
    for q in b["points_W"]:
        r = solve_enclosure(q, dims, i["wall_mm"], i["material"], 25.0, bottom=i["bottom"],
                            board_orientation=i["board_orientation"], board_size_mm=bsize)
        w_ft2 = q / (r["exposed_outer_area_m2"] * 10.7639)
        ref = (4.08 * w_ft2 + 1.1) / 1.8
        assert rel(r["internal_air_rise_c"], ref) < b["tol_rel"], (q, r["internal_air_rise_c"],
                                                                   ref)
    # the worked example itself: 300 W -> 16.7 degC
    r = solve_enclosure(300, dims, i["wall_mm"], i["material"], 25.0, bottom="free",
                        board_orientation="vertical", board_size_mm=bsize)
    assert rel(r["internal_air_rise_c"], 16.7) < 0.10


def _mean_inner_wall_rise(r, dims, t):
    geo = case._face_geometry(tuple(d / 1000 for d in dims), t / 1000)
    a = sum(geo[f]["ao"] for f in geo)
    return sum(geo[f]["ao"] * (r["wall_inner_c"][f] - r["ambient_c"]) for f in geo) / a


def test_esd_book_wall_flux_at_20K():
    from scipy.optimize import brentq
    b = BENCH["esd_book_wall_flux_20K"]
    for c in b["cases"]:
        for dims in b["box_mm"]:
            def f(q):
                r = solve_enclosure(q, tuple(dims), c["wall_mm"], c["material"], 25.0,
                                    bottom="free")
                return _mean_inner_wall_rise(r, dims, c["wall_mm"]) - 20.0
            q = brentq(f, 0.05, 5000, xtol=1e-4)
            r = solve_enclosure(q, tuple(dims), c["wall_mm"], c["material"], 25.0,
                                bottom="free")
            flux = q / r["exposed_outer_area_m2"]
            assert rel(flux, c["expected_W_m2"]) < b["tol_rel"], (c, dims, flux)


def test_rule_of_thumb_effective_h_small_plastic_boxes():
    b = BENCH["rule_of_thumb_sealed_plastic_h"]
    lo, hi = b["h_range"]
    for dims in b["boxes_mm"]:
        for q in b["power_W"]:
            r = solve_enclosure(q, tuple(dims), 2.5, "ABS", 25.0, bottom="free")
            assert lo <= r["effective_h_w_m2k"] <= hi, (dims, q, r["effective_h_w_m2k"])


# ------------------------------------------------------------------ sanity ranking

def _air(**kw):
    base = dict(q_w=5.0, inner_size_mm=(150, 100, 50), wall_mm=2.5, material="PETG",
                ambient_c=25.0, board_size_mm=(120, 80))
    base.update(kw)
    return solve_enclosure(**base)


def test_sanity_rankings():
    pl = _air()
    al_anod = _air(material="Al6061-anodized")
    al_bare = _air(material="Al6061")
    # anodised aluminium beats plastic on internal air and wall temperature
    assert al_anod["internal_air_c"] < pl["internal_air_c"]
    assert al_anod["wall_inner_max_c"] < pl["wall_inner_max_c"]
    # bare (low-emissivity) aluminium: cooler walls than plastic but radiates poorly,
    # so its internal air is NOT better -- a real effect we report rather than hide
    assert al_bare["wall_inner_max_c"] < pl["wall_inner_max_c"]
    assert al_bare["internal_air_c"] > al_anod["internal_air_c"]
    # venting and airflow reduce temperature, monotonically
    v = [_air(vents_area_mm2=a)["internal_air_c"] for a in (0, 100, 500, 2000)]
    assert all(a > b for a, b in zip(v, v[1:]))
    w = [_air(airflow_m_s=s)["internal_air_c"] for s in (0, 0.5, 2, 5)]
    assert all(a > b for a, b in zip(w, w[1:]))
    # more power -> hotter; bigger box -> cooler
    assert _air(q_w=10)["internal_air_c"] > pl["internal_air_c"]
    assert _air(inner_size_mm=(250, 180, 80))["internal_air_c"] < pl["internal_air_c"]
    # thicker plastic wall -> slightly hotter inside
    assert _air(wall_mm=5)["internal_air_c"] > pl["internal_air_c"]
    # cavity model within a few degC of the surfaces model (model-form spread)
    assert abs(_air(internal_model="cavity")["internal_air_c"] - pl["internal_air_c"]) < 5


# ------------------------------------------------------------------ findings / run()

def test_material_limit_findings():
    pla = get_material("PLA")
    assert check_material_limits(pla, 30, 30) == []
    w = check_material_limits(pla, 48, 47)
    assert [f.severity for f in w] == ["warning"]
    e = check_material_limits(pla, 60, 58)
    assert e[0].severity == "error" and e[0].limit == 55
    assert check_material_limits(get_material("PA6-GF"), 100, 100) == []


def _board(w=80.0, h=50.0, with_connector=True):
    comps, pads = [], []
    if with_connector:
        comps.append(Component("J1", "USB-C", params={"kind": "connector", "height_mm": 3.5}))
        pads += [Pad("J1", str(i), "VBUS", (1.0 + 0.0, 20 + 2 * i), (2.0, 1.0)) for i in range(4)]
    comps.append(Component("U1", "MCU", params={"kind": "mcu", "power_w": 0.4}))
    return Board("t", [(0, 0), (w, 0), (w, h), (0, h)],
                 [Layer("F.Cu", "copper", 0.035), Layer("core", "dielectric", 1.53),
                  Layer("B.Cu", "copper", 0.035)], components=comps, pads=pads)


def test_run_contract_and_findings():
    b = _board()
    load = LoadCase(ambient_c=35.0, dissipation_w={"U1": 2.0, "Q1": 4.0},
                    enclosure=Enclosure((100, 70, 30), 2.0, "PLA"))
    before = to_dict(load)
    r = case.run(b, load, {})
    assert isinstance(r, SimResult) and r.sim == "case"
    assert to_dict(load) == before                       # pure
    json.loads(r.to_json())
    assert r.data["power_source"] == "load.dissipation_w" and r.data["q_w"] == 6.0
    assert r.data["internal_air_c"] > 35 + 20
    assert not r.ok and any(f.severity == "error" and "PLA" in f.message for f in r.findings)
    assert any(f.where == "internal air" for f in r.findings)
    assert r.assumptions and r.uncertainty and r.engine
    # same board, PC enclosure, 1 W: fine
    load2 = LoadCase(ambient_c=25.0, enclosure=Enclosure((100, 70, 30), 2.0, "PC"))
    r2 = case.run(b, load2, {"power_w": 1.0})
    assert r2.ok and r2.data["power_source"] == "options.power_w"
    assert 25 < r2.data["internal_air_c"] < 40
    # falls back to component power_w params
    r3 = case.run(b, LoadCase(enclosure=Enclosure((100, 70, 30))), {})
    assert r3.data["q_w"] == pytest.approx(0.4)


def test_run_no_enclosure_and_bad_inputs():
    b = _board()
    r = case.run(b, LoadCase(ambient_c=31.0), None)
    assert r.ok and r.data["internal_air_c"] == 31.0
    r = case.run(b, LoadCase(enclosure=Enclosure((100, 70, 30), material="cheese")), None)
    assert not r.ok
    r = case.run(b, LoadCase(enclosure=Enclosure((50, 40, 30))), {"power_w": 1})
    assert not r.ok and any("does not fit" in f.message for f in r.findings)


def test_cad_generation(tmp_path):
    pytest.importorskip("cadquery")
    b = _board()
    load = LoadCase(enclosure=Enclosure((100, 70, 30), 2.0, "PETG"))
    r = case.run(b, load, {"power_w": 1.0, "cad_out_dir": str(tmp_path)})
    cad = r.data["cad"]
    assert cad["ok"], cad
    for p in cad["files"].values():
        assert Path(p).exists() and Path(p).stat().st_size > 1000
    assert len(cad["standoffs_xy_mm"]) == 4
    assert [o["ref"] for o in cad["connector_openings"]] == ["J1"]
    assert cad["connector_openings"][0]["face"] == "x-"
