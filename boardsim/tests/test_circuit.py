"""Circuit (ngspice) tests: analytic tier, reference-simulator tier, robustness."""
from __future__ import annotations

import json
import math
import os
import shutil

import numpy as np
import pytest

from boardsim.model import Board, Component, Load, LoadCase, Supply, board_from_json, load_case_from_json
from boardsim.sims import circuit
from boardsim.spice import models as M
from boardsim.spice.raw import parse_raw
from boardsim.spice.reference import (parse_ngspice_out, parse_xyce_prn, run_ngspice_case,
                                      run_xyce_case, xyce_to_ngspice)
from boardsim.spice.runner import find_ngspice, run_netlist

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "benchmarks", "circuit")
needs = pytest.mark.needs_ngspice
if not find_ngspice():  # pragma: no cover
    needs = pytest.mark.skip(reason="ngspice not installed")
pytestmark = needs


def board(comps, name="t"):
    nets = sorted({n for c in comps for n in c.pins.values()})
    return Board(name=name, outline=[(0, 0), (10, 0), (10, 10), (0, 10)], stackup=[],
                 components=comps, nets=nets)


def comp(ref, pins, value="", **params):
    return Component(ref=ref, value=value, pins=dict(pins), params=params)


def rel(a, b):
    return abs(a - b) / abs(b)


# ------------------------------------------------------------------ analytic: raw netlists

def test_voltage_divider_netlist():
    r = run_netlist("div\nV1 1 0 10\nR1 1 2 1k\nR2 2 0 3k\n.op\n.end\n")
    assert r.ok
    assert rel(r.plot("operating")["v(2)"][0], 7.5) < 1e-9


def test_rc_step_vs_closed_form():
    R, C, V = 1e3, 1e-6, 5.0
    r = run_netlist(f"rc\nV1 1 0 PULSE(0 {V} 0 1n 1n 1 2)\nR1 1 2 {R}\nC1 2 0 {C}\n"
                    ".tran 1u 5m 0 2u\n.end\n")
    p = r.plot("transient")
    t, v = p.scale, p["v(2)"]
    exact = V * (1 - np.exp(-t / (R * C)))
    assert np.max(np.abs(v - exact)) / V < 0.005


def test_rl_step_vs_closed_form():
    R, L, V = 100.0, 10e-3, 5.0
    r = run_netlist(f"rl\nV1 1 0 PULSE(0 {V} 0 1n 1n 1 2)\nR1 1 2 {R}\nL1 2 0 {L}\n"
                    ".tran 100n 500u 0 200n\n.end\n")
    p = r.plot("transient")
    t = p.scale
    i = -p["i(v1)"]
    exact = V / R * (1 - np.exp(-t * R / L))
    assert np.max(np.abs(i - exact)) / (V / R) < 0.005


def test_series_rlc_step_underdamped():
    R, L, C, V = 10.0, 1e-3, 1e-6, 1.0
    a = R / (2 * L)
    w0 = 1 / math.sqrt(L * C)
    wd = math.sqrt(w0 ** 2 - a ** 2)
    r = run_netlist(f"rlc\nV1 1 0 PULSE(0 {V} 0 1n 1n 1 2)\nR1 1 2 {R}\nL1 2 3 {L}\nC1 3 0 {C}\n"
                    ".tran 20n 1m 0 50n\n.end\n")
    p = r.plot("transient")
    t, v = p.scale, p["v(3)"]
    exact = V * (1 - np.exp(-a * t) * (np.cos(wd * t) + a / wd * np.sin(wd * t)))
    assert np.max(np.abs(v - exact)) / V < 0.005


def test_rc_ac_vs_closed_form():
    R, C = 1e3, 1e-7
    r = run_netlist(f"ac\nV1 1 0 DC 0 AC 1\nR1 1 2 {R}\nC1 2 0 {C}\n.ac dec 20 10 1meg\n.end\n")
    p = r.plot("ac")
    f = np.real(p.scale)
    h = 1 / (1 + 2j * np.pi * f * R * C)
    ours = p["v(2)"]
    assert np.max(np.abs(np.abs(ours) - np.abs(h)) / np.abs(h)) < 0.005
    assert np.max(np.abs(np.angle(ours) - np.angle(h))) < 0.005


def test_rlc_ac_resonance():
    R, L, C = 10.0, 1e-3, 1e-6
    r = run_netlist(f"ac\nV1 1 0 DC 0 AC 1\nR1 1 2 {R}\nL1 2 3 {L}\nC1 3 0 {C}\n.ac dec 100 100 100k\n.end\n")
    p = r.plot("ac")
    f = np.real(p.scale)
    s = 2j * np.pi * f
    h = 1 / (1 + s * R * C + s * s * L * C)
    assert np.max(np.abs(np.abs(p["v(3)"]) - np.abs(h)) / np.abs(h)) < 0.005


def test_shockley_diode_netlist():
    Is, n = 1e-14, 1.0
    r = run_netlist(f"d\nV1 1 0 5\nR1 1 2 1k\nD1 2 0 DM\n.model DM D(IS={Is} N={n})\n.op\n.end\n")
    v = r.plot("operating")["v(2)"][0]
    vt = M.vt(27.0)  # ngspice default TNOM/TEMP = 27 C
    i = (5 - v) / 1e3
    assert rel(v, n * vt * math.log(i / Is + 1)) < 0.005


def test_raw_ascii_equals_binary():
    net = "x\nV1 1 0 SIN(0 1 1k)\nR1 1 2 1k\nC1 2 0 1u\n.tran 10u 2m\n.end\n"
    a = run_netlist(net, ascii=True).plot("transient")
    b = run_netlist(net).plot("transient")
    assert len(a) == len(b)
    assert np.allclose(a["v(2)"], b["v(2)"], rtol=1e-5, atol=1e-9)


def test_parse_raw_rejects_nothing_on_empty():
    assert parse_raw(b"").plots == []


def test_timeout_and_bad_netlist():
    r = run_netlist("loop\nV1 1 0 SIN(0 1 1meg)\nR1 1 2 1k\nC1 2 0 1p\n.tran 1p 1000\n.end\n",
                    timeout=1.0)
    assert not r.ok and "timed out" in r.error
    r = run_netlist("bad\nR1 1 0\nX1 1 2 nosuchsubckt\n.op\n.end\n")
    assert not r.ok and r.error


def test_version_captured():
    r = run_netlist("v\nV1 1 0 1\nR1 1 0 1\n.op\n.end\n")
    assert r.version.startswith("ngspice-")


def test_missing_ngspice_gives_ok_false(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.delenv("BOARDSIM_NGSPICE", raising=False)
    b = board([comp("R1", {"1": "VIN", "2": "GND"}, "1k")])
    res = circuit.run(b, LoadCase(supplies=[Supply("VIN", 5.0)]))
    assert res.ok is False and "ngspice" in res.summary.lower()
    assert not run_netlist("x\nR1 1 0 1\n.op\n.end\n").ok


# ------------------------------------------------------------------ analytic: Board level

def test_board_divider():
    b = board([comp("R1", {"1": "VIN", "2": "MID"}, "1k"), comp("R2", {"1": "MID", "2": "GND"}, "3k")])
    res = circuit.run(b, LoadCase(supplies=[Supply("VIN", 10.0)]))
    assert res.ok, res.summary
    d = res.data
    assert rel(d["net_voltages_v"]["MID"], 7.5) < 1e-6
    assert d["net_voltages_v"]["GND"] == 0.0
    assert rel(d["dissipation_w"]["R1"], 0.0025 ** 2 * 1e3) < 1e-4
    assert rel(d["dissipation_w"]["R2"], 0.0025 ** 2 * 3e3) < 1e-4
    assert d["unmodelled"] == [] and res.engine["ngspice"].startswith("ngspice-")
    json.dumps(res.data)


def test_board_diode_shockley():
    vf, itest = 0.7, 0.01
    b = board([comp("R1", {"1": "VIN", "2": "A"}, "1k"),
               comp("D1", {"1": "GND", "2": "A"}, "1N", kind="diode", vf_v=vf, vf_test_a=itest)])
    res = circuit.run(b, LoadCase(supplies=[Supply("VIN", 5.0)]))
    assert res.ok, res.summary
    v = res.data["net_voltages_v"]["A"]
    i = (5 - v) / 1e3
    is_ = M.fit_is(vf, itest, 1.0)
    assert rel(v, M.shockley_v(i, is_, 1.0)) < 0.005
    assert rel(res.data["dissipation_w"]["D1"], v * i) < 1e-3


def test_board_mosfet_conduction_loss_and_tc():
    rds, tc = 0.02, 0.005

    def run(temp):
        b = board([comp("Q1", {"1": "G", "2": "S", "3": "D"}, "FET", kind="mosfet", rds_on_ohm=rds,
                        pinmap={"G": "1", "S": "2", "D": "3"})])
        lc = LoadCase(supplies=[Supply("VIN", 12.0), Supply("G", 5.0)],
                      loads=[Load("L", "VIN", "D", current_a=3.0)], temperatures_c={"Q1": temp})
        # source to ground; load current flows VIN -> D -> through Q1 -> S=GND
        b.components[0].pins["2"] = "GND"
        return circuit.run(b, lc, {"mosfet_states": {"Q1": "on"}})
    r25, r100 = run(25.0), run(100.0)
    assert r25.ok, r25.summary
    assert rel(r25.data["dissipation_w"]["Q1"], 9 * rds) < 0.01
    exp100 = 9 * rds * (1 + tc * 75)
    assert rel(r100.data["dissipation_w"]["Q1"], exp100) < 0.01


def test_board_linear_regulator():
    vin, vout, iq, iout = 9.0, 3.3, 0.004, 0.2
    b = board([comp("U1", {"1": "VIN", "2": "GND", "3": "VO"}, "LDO", kind="regulator_linear",
                    vout_v=vout, quiescent_a=iq, pinmap={"in": "1", "gnd": "2", "out": "3"})])
    lc = LoadCase(supplies=[Supply("VIN", vin)], loads=[Load("L", "VO", "GND", current_a=iout)])
    res = circuit.run(b, lc)
    assert res.ok, res.summary
    assert rel(res.data["net_voltages_v"]["VO"], vout) < 1e-6
    assert rel(res.data["dissipation_w"]["U1"], (vin - vout) * iout + vin * iq) < 1e-3
    assert rel(res.data["supply_power_w"]["VIN"], vin * (iout + iq)) < 1e-3


def test_board_buck_regulator():
    vin, vout, eta, iout, iq = 12.0, 5.0, 0.9, 1.0, 0.002
    b = board([comp("U1", {"1": "VIN", "2": "GND", "3": "VO"}, "BUCK", kind="regulator_buck",
                    vout_v=vout, efficiency=eta, quiescent_a=iq,
                    pinmap={"in": "1", "gnd": "2", "out": "3"})])
    lc = LoadCase(supplies=[Supply("VIN", vin)], loads=[Load("L", "VO", "GND", current_a=iout)])
    res = circuit.run(b, lc)
    assert res.ok, res.summary
    pout = vout * iout
    assert rel(res.data["dissipation_w"]["U1"], pout * (1 / eta - 1) + vin * iq) < 1e-3
    assert rel(res.data["supply_power_w"]["VIN"], pout / eta + vin * iq) < 1e-3


def test_unmodelled_parts_reported_not_dropped():
    b = board([comp("R1", {"1": "VIN", "2": "GND"}, "1k"),
               comp("X9", {"1": "VIN", "2": "GND", "3": "Z"}, "Mystery", kind="other")])
    res = circuit.run(b, LoadCase(supplies=[Supply("VIN", 5.0)]))
    assert [u["ref"] for u in res.data["unmodelled"]] == ["X9"]
    assert any(f.severity == "warning" and "X9" in f.where for f in res.findings)


def test_dc_sweep_and_transient_options():
    b = board([comp("R1", {"1": "VIN", "2": "MID"}, "1k"), comp("R2", {"1": "MID", "2": "GND"}, "1k"),
               comp("C1", {"1": "MID", "2": "GND"}, "1u")])
    lc = LoadCase(supplies=[Supply("VIN", 1.0)])
    r = circuit.run(b, lc, {"analysis": "dc", "dc": {"source": "VIN", "start": 0, "stop": 10, "step": 1},
                            "include_waveforms": True})
    assert r.ok, r.summary
    assert rel(r.data["net_voltages_v"]["MID"], 5.0) < 1e-6      # last sweep point
    assert len(r.data["waveforms"]["x"]) == 11
    r = circuit.run(b, lc, {"analysis": "tran", "tran": {"tstop": 10e-3, "tstep": 10e-6}})
    assert r.ok, r.summary
    assert rel(r.data["net_voltages_v"]["MID"], 0.5) < 0.01       # RC settled to the divider value


def test_power_and_circuit_agree_on_example_board():
    from boardsim.sims import power
    b = board_from_json(open(os.path.join(ROOT, "benchmarks/power/example_board.json")).read())
    lc = load_case_from_json(open(os.path.join(ROOT, "benchmarks/power/example_load.json")).read())
    c, p = circuit.run(b, lc), power.run(b, lc)
    assert c.ok and p.ok
    for ref, w in p.data["dissipation_w"].items():
        assert abs(c.data["dissipation_w"][ref] - w) <= 2e-3 * max(w, 0.05), ref
    assert abs(c.data["totals"]["input_w"] - p.data["totals"]["input_w"]) < 0.02
    assert c.data["unmodelled"] == []


# ------------------------------------------------------------------ reference simulators

def _manifest(name):
    return json.load(open(os.path.join(BENCH, name, "manifest.json")))


def test_xyce_translator_units_and_options():
    net, kind, why = xyce_to_ngspice("t\nI1 0 1 PULSE(1A 5A 1S)\nR 1 0 500\n.OPTIONS DEVICE TEMP=-55\n"
                                     ".TRAN .1S 7S\n.PRINT TRAN V(1)\n.END\n")
    assert kind == "tran" and "PULSE(1 5 1S)" in net and ".options temp=-55" in net.lower()
    assert xyce_to_ngspice("t\nR1 1 0 1\n.STEP R1 1 2 1\n.DC V1 0 1 1\n.END\n")[0] is None
    assert xyce_to_ngspice("t\nYACC a b c\n.DC V1 0 1 1\n.END\n")[0] is None


def test_ngspice_gold_parser():
    out = ("Index   time            v(2)\n-----------------------\n0\t0.000000e+00\t1.000000e+00\n"
           "1\t1.000000e-03\t5.000000e-01\n")
    t = parse_ngspice_out(out)["tran"]
    assert list(t.cols) == ["v(2)"] and t.cols["v(2)"][1] == 0.5 and t.scale[1] == 1e-3


@pytest.mark.parametrize("case", ["bsim1/test.cir", "filters/lowpass.cir", "general/rtlinv.cir",
                                  "jfet/jfet_vds-vgs.cir", "vbic/CEamp.cir", "resistance/res_simple.cir",
                                  "mesa/mesa.cir", "transient/fourbitadder.cir"])
def test_ngspice42_regression_sample(case):
    d = os.path.join(BENCH, "ngspice42")
    r = run_ngspice_case(os.path.join(d, case), os.path.join(d, case[:-4] + ".out"))
    assert r.status == "pass", (r.max_error, r.reason, r.columns)


@pytest.mark.slow
def test_ngspice42_regression_full():
    d = os.path.join(BENCH, "ngspice42")
    m = _manifest("ngspice42")
    expect = {c["case"]: c["status"] for c in m["cases"] if c["status"] != "excluded"}
    got = {}
    for case in expect:
        got[case] = run_ngspice_case(os.path.join(d, case), os.path.join(d, case[:-4] + ".out"),
                                     timeout=60).status
    passed = sum(s == "pass" for s in got.values())
    assert passed / len(got) >= 0.85
    # nothing that passed when recorded may regress
    assert [c for c, s in expect.items() if s == "pass" and got[c] != "pass"] == []


def _need_xyce(d):
    # GPLv3 test data is not committed; fetch with benchmarks/circuit/tools/fetch_xyce.py
    if not os.path.isdir(os.path.join(d, "IPULSE")):
        pytest.skip("Xyce regression files not fetched (run benchmarks/circuit/tools/fetch_xyce.py)")


@pytest.mark.parametrize("case", ["IPULSE/ipulse.cir", "VSIN/bug1679.cir", "RESISTOR_TD/temp_dep.cir", "INDUCTOR/inductor.cir",
                                  "NPN_DC/npn1.cir", "VCVS/vcvs.cir", "DIODE/Zener_5229.cir"])
def test_xyce_regression_sample(case):
    d = os.path.join(BENCH, "xyce")
    _need_xyce(d)
    c = os.path.join(d, case)
    r = run_xyce_case(c, c + ".prn")
    assert r.status == "pass", (r.max_error, r.columns)


@pytest.mark.slow
def test_xyce_regression_full():
    d = os.path.join(BENCH, "xyce")
    _need_xyce(d)
    m = _manifest("xyce")
    assert 30 <= len(m["cases"]) <= 100
    got = {}
    for c in m["cases"]:
        p = os.path.join(d, c["case"])
        got[c["case"]] = run_xyce_case(p, p + ".prn", timeout=60).status
    passed = sum(s == "pass" for s in got.values())
    assert passed / len(got) >= 0.60
    assert [c["case"] for c in m["cases"] if c["status"] == "pass" and got[c["case"]] != "pass"] == []
