"""Tests for the coupled runner (boardsim.coupled.run_all).

(a) the power example board: coupled run converges, Power ~ Circuit;
(b) a real KiCad board with a plausible load case (smoke);
(c) an enclosure raises the effective ambient and the part temperatures;
(d) a simulation that crashes or cannot run does not stop the others;
plus input immutability, the sims selector and (slow, needs Renode + gcc) the firmware leg.
"""
from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from boardsim import coupled
from boardsim.coupled import run_all
from boardsim.io.kicad import load_project
from boardsim.model import (Board, Component, Enclosure, FirmwareSpec, Load, LoadCase, Supply,
                            board_from_json, load_case_from_json, to_dict)
from boardsim.sims import heat as heat_mod

ROOT = Path(__file__).resolve().parents[1]
POWER = ROOT / "benchmarks" / "power"
PIC = ROOT / "benchmarks" / "boards" / "pic_programmer_kicad6" / "pic_programmer.kicad_pcb.gz"
HAVE_NGSPICE = shutil.which("ngspice") is not None
needs_ngspice = pytest.mark.skipif(not HAVE_NGSPICE, reason="ngspice not installed")


def example_board() -> Board:
    """The power example, with the parts spread over the board (the file stacks them all at
    (0, 0), which is fine for Power/Circuit but meaningless for Heat)."""
    b = board_from_json((POWER / "example_board.json").read_text())
    for i, c in enumerate(b.components):
        c.at = (4.0 + (i % 6) * 7.5, 6.0 + (i // 6) * 12.0)
        c.params.setdefault("body_size_mm", (5.0, 5.0))
    return b


def example_load() -> LoadCase:
    return load_case_from_json((POWER / "example_load.json").read_text())


# ---------------------------------------------------------------- (a) example board

@needs_ngspice
def test_example_board_converges_and_power_matches_circuit():
    r = run_all(example_board(), example_load())
    assert set(r) == {"power", "circuit", "heat", "copper", "overall"}
    ov = r["overall"]
    assert ov.ok, [f.message for f in ov.findings if f.severity == "error"]
    assert ov.data["converged"] and 1 < ov.data["iterations"] <= 10
    hist = ov.data["iteration_history"]
    assert hist[-1]["max_dt_c"] < 1.0
    assert hist[0]["max_dt_c"] > 1.0          # started from 25 C / user value, so it had to move
    # Power ~ Circuit, part by part, at the final temperatures
    pw, ci = r["power"].data["dissipation_w"], r["circuit"].data["dissipation_w"]
    assert set(pw) <= set(ci)
    # (abs 0.3 mW: with the LED at ~35 C Power and Circuit differ by 0.1 mW on R1/D1 - their
    # LED temperature handling is not identical; 6 % of a 2 mW part)
    for ref, p in pw.items():
        assert ci[ref] == pytest.approx(p, rel=0.01, abs=3e-4), ref
    assert r["power"].data["totals"]["board_dissipation_w"] == pytest.approx(
        r["circuit"].data["totals"]["board_dissipation_w"], rel=0.01)
    # heat is consistent with what the electrical side used
    heat = r["heat"].data["components"]
    for ref, c in heat.items():
        assert c["power_w"] == pytest.approx(ci[ref], rel=1e-3, abs=1e-6)
    assert ov.data["hottest_part"]["tj_c"] == max(c["tj_c"] for c in heat.values())
    json.dumps({k: to_dict(v) for k, v in r.items()})        # all JSON-safe


@needs_ngspice
def test_temperature_feedback_raises_mosfet_loss():
    """Q1's Rds(on) rises with temperature: coupled loss > the 25 C estimate."""
    b = example_board()
    cold = LoadCase(**{**to_dict_noenc(example_load()), "temperatures_c": {}})
    from boardsim.sims import power
    p25 = power.run(b, cold).data["dissipation_w"]["Q1"]
    r = run_all(b, cold)
    tq = r["overall"].data["temperatures_c"]["Q1"]
    assert tq > 40.0
    q_hot = r["circuit"].data["dissipation_w"]["Q1"]
    assert q_hot > p25 * 1.1


def to_dict_noenc(lc: LoadCase) -> dict:
    return {k: copy.deepcopy(getattr(lc, k)) for k in
            ("name", "ambient_c", "airflow_m_s", "supplies", "loads", "overrides")}


def test_inputs_not_mutated():
    b, lc = example_board(), example_load()
    b0, lc0 = to_dict(b), to_dict(lc)
    run_all(b, lc, {"sims": ["power", "circuit", "heat"]})
    assert to_dict(b) == b0 and to_dict(lc) == lc0


def test_sims_selector_adds_upstream_and_reports_it():
    r = run_all(example_board(), example_load(), {"sims": ["heat"]})
    assert "heat" in r and "power" in r and "circuit" not in r
    assert any("also ran power" in n for n in r["overall"].data["notes"])
    r = run_all(example_board(), example_load(), {"sims": ["power", "bogus"]})
    assert list(r) == ["power", "overall"]
    assert any("bogus" in n for n in r["overall"].data["notes"])


# ---------------------------------------------------------------- (b) real KiCad board

@needs_ngspice
def test_real_kicad_board_smoke():
    board = load_project(PIC)
    load = LoadCase(name="pic programmer, 1.5 A on the 5 V rail", ambient_c=25.0,
                    supplies=[Supply("VCC", 5.0, at="U3.3", ground_at="U3.2")],
                    loads=[Load("vcc", "U2.14", "U2.7", current_a=1.5)])
    r = run_all(board, load)
    ov = r["overall"]
    assert ov.ok, [f.message for f in ov.findings if f.severity == "error"]
    assert {"power", "circuit", "heat", "copper"} <= set(r)
    assert ov.data["converged"]
    assert r["copper"].data["total_loss_w"] > 0          # 1.5 A through real copper
    assert r["heat"].data["board_max_c"] > load.ambient_c
    assert ov.data["copper_loss_w"] == pytest.approx(r["copper"].data["total_loss_w"], rel=1e-3)
    # copper loss was fed to Heat on the final pass
    assert any("copper" in n for n in ov.data["notes"])
    assert r["heat"].data["energy_balance"]["power_in_w"] == pytest.approx(
        ov.data["total_dissipation_w"] + ov.data["copper_loss_w"], rel=0.05)


# ---------------------------------------------------------------- (c) enclosure

@needs_ngspice
def test_enclosure_raises_ambient_and_temperatures():
    sims = ["power", "circuit", "heat", "case"]
    open_air = run_all(example_board(), example_load(), {"sims": sims})
    lc = example_load()
    lc.enclosure = Enclosure(inner_size_mm=(80.0, 60.0, 30.0), wall_mm=2.5, material="PETG")
    boxed = run_all(example_board(), lc, {"sims": sims})
    assert "case" in boxed and "case" not in open_air
    air = boxed["case"].data["internal_air_c"]
    assert air > lc.ambient_c + 5
    ov = boxed["overall"]
    assert ov.data["effective_ambient_c"] == pytest.approx(air)
    assert ov.data["converged"]
    t_open = open_air["overall"].data["hottest_part"]["tj_c"]
    t_box = ov.data["hottest_part"]["tj_c"]
    assert t_box > t_open + 0.8 * (air - lc.ambient_c)    # parts ride on the hotter air
    assert any("ambient = case internal air" in n for n in ov.data["notes"])
    assert lc.ambient_c == 25.0                           # input untouched


# ---------------------------------------------------------------- (d) graceful failure

def test_crashing_simulation_is_recorded_and_the_rest_continue(monkeypatch):
    def boom(board, load, options=None):
        raise RuntimeError("solver exploded")
    monkeypatch.setattr(heat_mod, "run", boom)
    r = run_all(example_board(), example_load(), {"sims": ["power", "heat", "copper"]})
    assert not r["heat"].ok and "solver exploded" in r["heat"].summary
    assert "traceback" in r["heat"].data
    assert r["power"].ok and "copper" in r
    ov = r["overall"]
    assert not ov.ok and ov.data["sims_failed"] == ["heat"]
    assert any(f.severity == "error" and "heat" in f.where for f in ov.findings)
    assert ov.data["converged"] is False


def test_circuit_skipped_without_supplies_and_run_continues():
    lc = example_load()
    lc.supplies = []
    r = run_all(example_board(), lc, {"sims": ["power", "circuit", "heat"]})
    assert "circuit" not in r
    assert "circuit" in r["overall"].data["sims_skipped"]
    assert "no supplies" in r["overall"].data["sims_skipped"]["circuit"]
    assert r["power"].data and "heat" in r


def test_missing_ngspice_skips_circuit(monkeypatch):
    monkeypatch.setenv("BOARDSIM_NGSPICE", "/nonexistent/ngspice")
    monkeypatch.setenv("PATH", "")
    r = run_all(example_board(), example_load(), {"sims": ["power", "circuit"]})
    assert "circuit" not in r and "circuit" in r["overall"].data["sims_skipped"]
    assert r["power"].ok and r["overall"].ok


def test_firmware_and_case_skipped_when_not_in_load_case():
    r = run_all(example_board(), example_load(), {"sims": ["power", "firmware", "case"]})
    sk = r["overall"].data["sims_skipped"]
    assert "firmware" in sk and "case" in sk and set(r) == {"power", "overall"}


# ---------------------------------------------------------------- firmware leg (slow)

@pytest.mark.slow
@pytest.mark.needs_renode
@needs_ngspice
def test_firmware_gets_circuit_voltages():
    from boardsim import renode as R
    if R.find_renode() is None or shutil.which("arm-none-eabi-gcc") is None:
        pytest.skip("Renode or arm-none-eabi-gcc missing")
    b = Board(name="vbus-divider", outline=[(0, 0), (20, 0), (20, 20), (0, 20)], stackup=[],
              components=[
                  Component("R1", value="100k", pins={"1": "VBUS", "2": "VBUS_SENSE"},
                            params={"kind": "resistor"}),
                  Component("R2", value="10k", pins={"1": "VBUS_SENSE", "2": "GND"},
                            params={"kind": "resistor"}),
                  Component("U1", value="STM32G474RE",
                            params={"kind": "mcu", "mcu_part": "STM32G474RE"})],
              nets=["VBUS", "VBUS_SENSE", "GND"])
    lc = LoadCase(supplies=[Supply("VBUS", 24.0)],            # no net_voltages_v given
                  firmware=FirmwareSpec(source_dir=str(ROOT / "firmware"), run_s=0.1,
                                        adc_pins={"PA0": "VBUS_SENSE"},
                                        expect_uart=["boardsim-fw vbus-monitor", "DONE"]))
    r = run_all(b, lc, {"sims": ["circuit", "firmware"]})
    assert r["circuit"].data["net_voltages_v"]["VBUS_SENSE"] == pytest.approx(24 / 11, rel=1e-3)
    assert r["firmware"].ok, [f.message for f in r["firmware"].findings]
    assert r["firmware"].data["printed_voltages"]["VBUS"][0] == pytest.approx(24.0, abs=0.1)
