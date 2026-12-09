"""Power (analytic budget) tests: hand calculations, idle vs full, limits, agreement with Circuit."""
from __future__ import annotations

import copy
import json
import math
import os

import pytest

from boardsim.model import Board, Component, Load, LoadCase, Supply, board_from_json, load_case_from_json
from boardsim.sims import power
from boardsim.spice import models as M
from boardsim.spice.runner import find_ngspice

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "benchmarks", "power")


def board(comps):
    nets = sorted({n for c in comps for n in c.pins.values()})
    return Board(name="t", outline=[(0, 0), (1, 0), (1, 1), (0, 1)], stackup=[], components=comps, nets=nets)


def comp(ref, pins, value="", **params):
    return Component(ref=ref, value=value, pins=dict(pins), params=params)


def rel(a, b):
    return abs(a - b) / abs(b)


def example():
    b = board_from_json(open(os.path.join(BENCH, "example_board.json")).read())
    lc = load_case_from_json(open(os.path.join(BENCH, "example_load.json")).read())
    return b, lc


# ------------------------------------------------------------------ per-part formulas

def test_resistor_i2r():
    b = board([comp("R1", {"1": "VIN", "2": "GND"}, "100")])
    r = power.run(b, LoadCase(supplies=[Supply("VIN", 10.0)]))
    assert r.ok and rel(r.data["dissipation_w"]["R1"], 1.0) < 1e-9     # V^2/R = 1 W


def test_mosfet_conduction_duty_switching_and_tc():
    rds, tc, i, duty = 0.01, 0.005, 10.0, 0.4
    b = board([comp("Q1", {"1": "G", "2": "GND", "3": "D"}, "FET", kind="mosfet", rds_on_ohm=rds,
                    rds_on_tc=tc, pinmap={"G": "1", "S": "2", "D": "3"})])
    lc = LoadCase(supplies=[Supply("VIN", 24.0)], loads=[Load("L", "VIN", "D", current_a=i)],
                  temperatures_c={"Q1": 105.0})
    r = power.run(b, lc, {"duty": {"Q1": duty}, "mosfet_states": {"Q1": "on"}})
    expect = i ** 2 * rds * (1 + tc * 80) * duty
    assert rel(r.data["dissipation_w"]["Q1"], expect) < 1e-6
    sw = {"Q1": {"f_sw_hz": 100e3, "t_rise_s": 20e-9, "t_fall_s": 30e-9, "v_v": 24.0}}
    r2 = power.run(b, lc, {"duty": {"Q1": duty}, "mosfet_states": {"Q1": "on"}, "switching": sw})
    assert rel(r2.data["dissipation_w"]["Q1"], expect + 0.5 * 24.0 * i * 50e-9 * 100e3) < 1e-6


def test_default_rds_tc_is_half_percent_per_degree():
    b = board([comp("Q1", {"1": "G", "2": "GND", "3": "D"}, "FET", kind="mosfet", rds_on_ohm=0.02,
                    pinmap={"G": "1", "S": "2", "D": "3"})])
    lc = LoadCase(loads=[Load("L", "VIN", "D", current_a=2.0)], supplies=[Supply("VIN", 12.0)],
                  temperatures_c={"Q1": 125.0})
    r = power.run(b, lc, {"mosfet_states": {"Q1": "on"}})
    assert rel(r.data["dissipation_w"]["Q1"], 4 * 0.02 * 1.5) < 1e-6


def test_linear_and_buck_regulators():
    ldo = comp("U1", {"1": "VIN", "2": "GND", "3": "V3"}, "LDO", kind="regulator_linear", vout_v=3.3,
               quiescent_a=0.004, pinmap={"in": "1", "gnd": "2", "out": "3"})
    buck = comp("U2", {"1": "VIN", "2": "GND", "3": "V5"}, "BUCK", kind="regulator_buck", vout_v=5.0,
                efficiency=0.92, quiescent_a=0.002, pinmap={"in": "1", "gnd": "2", "out": "3"})
    lc = LoadCase(supplies=[Supply("VIN", 12.0)],
                  loads=[Load("a", "V3", "GND", current_a=0.25), Load("b", "V5", "GND", current_a=1.5)])
    r = power.run(board([ldo, buck]), lc)
    assert rel(r.data["dissipation_w"]["U1"], (12 - 3.3) * 0.25 + 12 * 0.004) < 1e-9
    pout = 5.0 * 1.5
    assert rel(r.data["dissipation_w"]["U2"], pout * (1 / 0.92 - 1) + 12 * 0.002) < 1e-9
    # input power = loads + losses
    assert rel(r.data["totals"]["input_w"], 3.3 * 0.25 + pout + sum(r.data["dissipation_w"].values())) < 1e-9


def test_ic_quiescent_led_and_fixed_power():
    vf, it = 2.0, 0.02
    comps = [comp("U1", {"1": "V3", "2": "GND"}, "MCU", kind="mcu", current_a=0.03, quiescent_a=0.002),
             comp("R1", {"1": "V3", "2": "A"}, "330"),
             comp("D1", {"1": "GND", "2": "A"}, "LED", kind="led", vf_v=vf, vf_test_a=it),
             comp("U9", {"1": "V3", "2": "GND"}, "ASIC", kind="ic", power_w=0.25)]
    lc = LoadCase(supplies=[Supply("V3", 3.3)])
    r = power.run(board(comps), lc)
    d = r.data["dissipation_w"]
    assert rel(d["U1"], 3.3 * 0.03) < 1e-9
    assert rel(d["U9"], 0.25) < 1e-9
    is_ = M.fit_is(vf, it, 2.0)
    lo, hi = 0.0, 0.01                                  # solve 3.3 = I*330 + Vf(I)
    for _ in range(100):
        mid = (lo + hi) / 2
        if mid * 330 + M.shockley_v(mid, is_, 2.0) > 3.3:
            hi = mid
        else:
            lo = mid
    assert rel(d["R1"], lo ** 2 * 330) < 5e-3
    assert rel(d["D1"], M.shockley_v(lo, is_, 2.0) * lo) < 5e-3
    ri = power.run(board(comps), lc, {"mode": "idle"})
    assert rel(ri.data["dissipation_w"]["U1"], 3.3 * 0.002) < 1e-9


# ------------------------------------------------------------------ whole example board

def hand_budget(temp_q1=75.0):
    """Hand calculation for benchmarks/power/example_board.json under example_load.json."""
    vt = M.vt(M.TNOM_C)
    is_led = 0.02 / (math.exp(2.0 / (2 * vt)) - 1)
    lo, hi = 0.0, 3.3 / 1000                              # LED + 1k from 3.3 V (LED N=2)
    for _ in range(200):
        i = (lo + hi) / 2
        v = 2 * vt * math.log(i / is_led + 1)
        lo, hi = (i, hi) if i * 1000 + v < 3.3 else (lo, i)
    i_led = lo
    i_mcu, iq_ldo, iq_buck = 0.03, 0.005, 0.001
    i_3v3 = i_mcu + i_led
    i_ldo_in = i_3v3 + iq_ldo                             # linear reg: Iin = Iout + Iq
    i_5v = 5.0 / 10.0 + i_ldo_in                          # aux 10 ohm on 5 V + LDO input
    p5 = 5.0 * i_5v
    i_12 = 2.0 + (p5 / 0.9 + 12 * iq_buck) / 12           # motor 2 A + buck input power / 12 V
    return {
        "U3": 3.3 * i_mcu,
        "U2": (5.0 - 3.3) * i_3v3 + 5.0 * iq_ldo,
        "U1": p5 * (1 / 0.9 - 1) + 12 * iq_buck,
        "F1": i_12 ** 2 * 0.01,
        "R1": i_led ** 2 * 1000,
        "D1": v * i_led,
        "Q1": 2.0 ** 2 * 0.02 * (1 + 0.005 * (temp_q1 - 25)),
        "R2": 2.0 ** 2 * 0.05,
    }, i_12


def test_example_board_matches_hand_budget():
    b, lc = example()
    r = power.run(b, lc)
    assert r.ok, r.summary
    hand, i12 = hand_budget()
    for ref, w in hand.items():
        assert abs(r.data["dissipation_w"][ref] - w) <= 5e-3 * w + 1e-6, (ref, r.data["dissipation_w"][ref], w)
    assert abs(r.data["supply_current_a"]["+12V_IN"] - i12) < 2e-3 * i12
    assert abs(r.data["supply_power_w"]["+12V_IN"] - 12 * i12) < 0.05
    assert r.assumptions and r.uncertainty and r.engine
    json.dumps(r.data)


def test_idle_vs_full():
    b, lc = example()
    full = power.run(b, lc, {"mode": "full"})
    idle = power.run(b, lc, {"mode": "idle"})
    assert idle.data["mode"] == "idle"
    assert idle.data["totals"]["input_w"] < 0.1 * full.data["totals"]["input_w"]
    # idle: no motor/aux load, MCU at quiescent only
    assert rel(idle.data["dissipation_w"]["U3"], 3.3 * 0.002) < 1e-9
    assert idle.data["dissipation_w"].get("Q1", 0.0) == 0.0


def test_findings_for_over_limit_parts():
    b, lc = example()
    b2 = copy.deepcopy(b)
    b2.component("R2").params["power_rating_w"] = 0.15
    r = power.run(b2, lc)
    assert not r.ok
    assert any(f.severity == "error" and f.where == "R2" for f in r.findings)
    b3 = copy.deepcopy(b)
    b3.component("U2").params.update(theta_ja_c_w=900, tj_max_c=60)
    assert any(f.where == "U2" and f.severity in ("warning", "error") for f in power.run(b3, lc).findings)


def test_inputs_not_mutated():
    b, lc = example()
    b0, lc0 = copy.deepcopy(b), copy.deepcopy(lc)
    power.run(b, lc)
    assert b == b0 and lc == lc0


@pytest.mark.needs_ngspice
@pytest.mark.skipif(not find_ngspice(), reason="ngspice not installed")
def test_power_equals_circuit_on_example_board():
    from boardsim.sims import circuit
    b, lc = example()
    p, c = power.run(b, lc), circuit.run(b, lc)
    assert c.ok
    for ref, w in p.data["dissipation_w"].items():
        assert abs(c.data["dissipation_w"][ref] - w) <= 2e-3 * max(w, 0.05), ref
    for mode in ("idle",):
        pi, ci = power.run(b, lc, {"mode": mode}), circuit.run(b, lc, {"mode": mode})
        assert abs(pi.data["totals"]["input_w"] - ci.data["totals"]["input_w"]) < 2e-3
