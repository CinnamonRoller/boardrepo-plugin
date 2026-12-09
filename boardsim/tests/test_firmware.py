"""Tests for the Firmware simulation (Renode).

Tier 1 (analytic): ADC code = round(V/Vref*4095) +/-1 LSB across the range, and the firmware's
printed bus voltage equals the divider maths. Tier 2 (reference simulator): Renode's own
STM32F072b "Should Read ADC" regression values (600 mV -> 745, 1200 mV -> 1489) reproduced with
boardsim's firmware on the STM32G0 model. End-to-end: a tiny Board (divider + MCU) whose ADC
net voltage comes from LoadCase.net_voltages_v.

Tests that run Renode are marked needs_renode and skip when it is absent; tests that build the
example firmware skip when arm-none-eabi-gcc is absent.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from boardsim import renode as R
from boardsim.model import Board, Component, FirmwareSpec, LoadCase, Supply, to_dict
from boardsim.sims import firmware as F

ROOT = Path(__file__).resolve().parents[1]
FW_DIR = ROOT / "firmware"
BENCH = ROOT / "benchmarks" / "firmware"

HAVE_RENODE = R.find_renode() is not None
HAVE_GCC = shutil.which("arm-none-eabi-gcc") is not None and shutil.which("make") is not None
needs_renode = pytest.mark.skipif(not HAVE_RENODE, reason="Renode not installed")
needs_gcc = pytest.mark.skipif(not HAVE_GCC, reason="arm-none-eabi-gcc not installed")

R_TOP, R_BOT, VREF = 100e3, 10e3, 3.3
RATIO = (R_TOP + R_BOT) / R_BOT


def fw_vbus_centivolts(code: int) -> int:
    """The firmware's integer maths, re-done in Python (round-half-up)."""
    num = code * 3300 * 110000
    den = 4095 * 10 * 10000
    return (num + den // 2) // den


@pytest.fixture(scope="session")
def elfs(tmp_path_factory):
    if not HAVE_GCC:
        pytest.skip("arm-none-eabi-gcc not installed")
    out = tmp_path_factory.mktemp("fw")
    built = {}
    for name, defs in (("normal", ""), ("fault", "-DFAULT_TEST")):
        b = out / name
        subprocess.run(["make", "-s", f"BUILD={b}", f"EXTRA_DEFS={defs}"], cwd=FW_DIR,
                       check=True, capture_output=True)
        built[name] = {"g0": str(b / "vbus_stm32g0.elf"), "g4": str(b / "vbus_stm32g4.elf")}
    return built


def divider_board(mcu_part: str, r_top: float = R_TOP, r_bot: float = R_BOT) -> Board:
    return Board(
        name="vbus-divider", outline=[(0, 0), (20, 0), (20, 20), (0, 20)], stackup=[],
        components=[
            Component("R1", value=f"{r_top / 1e3:g}k", pins={"1": "VBUS", "2": "VBUS_SENSE"},
                      params={"kind": "resistor"}),
            Component("R2", value=f"{r_bot / 1e3:g}k", pins={"1": "VBUS_SENSE", "2": "GND"},
                      params={"kind": "resistor"}),
            Component("U1", value=mcu_part, params={"kind": "mcu", "mcu_part": mcu_part}),
        ],
        nets=["VBUS", "VBUS_SENSE", "GND"])


def divider_load(elf: str, vbus: float, ratio: float = RATIO, **fw) -> LoadCase:
    return LoadCase(
        name=f"vbus {vbus} V",
        supplies=[Supply("VBUS", vbus)],
        net_voltages_v={"VBUS": vbus, "VBUS_SENSE": vbus / ratio, "GND": 0.0},
        firmware=FirmwareSpec(elf=elf, run_s=fw.pop("run_s", 0.1),
                              adc_pins=fw.pop("adc_pins", {"PA0": "VBUS_SENSE"}),
                              expect_uart=fw.pop("expect_uart",
                                                 ["boardsim-fw vbus-monitor", "DONE"]), **fw))


# ============================================================ tier 1: pure functions

@pytest.mark.parametrize("v,code", [(0.0, 0), (3.3, 4095), (1.65, 2048), (0.6, 745),
                                    (1.2, 1489), (5.0, 4095), (-0.1, 0)])
def test_adc_code_analytic(v, code):
    assert R.adc_code(v, 3.3, 12) == code


@pytest.mark.parametrize("text,ohm", [("100k", 1e5), ("4k7", 4700), ("10K", 1e4), ("1M", 1e6),
                                      ("100R", 100), ("220", 220), ("2.2k", 2200),
                                      ("x", None)])
def test_parse_resistance(text, ohm):
    assert F.parse_resistance(text) == (pytest.approx(ohm) if ohm else None)


def test_find_divider():
    b = divider_board("STM32G071RB")
    d = F.find_divider(b, LoadCase(), "VBUS_SENSE")
    assert d["top_net"] == "VBUS" and d["ratio"] == pytest.approx(11.0)
    assert F.find_divider(b, LoadCase(), "VBUS") is None


def test_parse_uart():
    p = F.parse_uart("boot\r\nADC ch=3 raw=1234\r\nVBUS=24.00 V\r\nT=1.5 V x\n")
    assert p["adc_raw"] == [(3, 1234)]
    assert p["voltages"] == {"VBUS": [24.0], "T": [1.5]}


@pytest.mark.parametrize("part,family,adc", [
    ("STM32G071RB", "STM32G0", "renode-native"), ("STM32G0B1RE", "STM32G0", "renode-native"),
    ("STM32G474RE", "STM32G4", "boardsim-python"), ("STM32F072RB", "STM32F0", "renode-native"),
    ("STM32F407VG", "STM32F4", "none"), ("STM32F412ZG", "STM32F4", "none"),
    ("nRF52840", "nRF52840", "none")])
def test_resolve_mcu(part, family, adc):
    m = R.resolve_mcu(part)
    assert (m.family, m.adc_kind) == (family, adc)


def test_resolve_mcu_unsupported():
    with pytest.raises(R.UnsupportedMcu):
        R.resolve_mcu("ATSAMD21G18")


def test_pin_channel_tables():
    g0, g4 = R.resolve_mcu("STM32G071"), R.resolve_mcu("STM32G474")
    assert g0.channel_for("PA0") == ("adc", 0)
    assert g0.channel_for("U1.PB12") == ("adc", 16)
    assert g0.channel_for("ADC_IN5") == ("adc", 5)
    assert g4.channel_for("PA0") == ("adc1", 1)
    assert g4.channel_for("PA6") == ("adc2", 3)
    assert g4.channel_for("ADC2_IN4") == ("adc2", 4)
    assert g0.channel_for("PD9") is None


class _Req:
    def __init__(self, kind, offset=0, value=0):
        self.isInit, self.isWrite, self.isRead = kind == "init", kind == "w", kind == "r"
        self.offset, self.value = offset, value


def _g4_adc(codes):
    """Execute the generated G4 ADC Python-peripheral script in CPython (as Renode would)."""
    src = R.stm32g4_adc_script("adc1", 0x50000000, codes)
    scope: dict = {}

    def access(kind, off=0, val=0):
        req = _Req(kind, off, val)
        scope["request"] = req
        exec(src, scope)
        return req.value
    access("init")
    return access


def test_g4_adc_model_single_and_sequence():
    a = _g4_adc({1: 2707, 3: 100, 4: 4095})
    a("w", 0x08, 1 << 28)                 # ADVREGEN, DEEPPWD cleared
    a("w", 0x08, (1 << 28) | 1)           # ADEN
    assert a("r", 0x00) & 1               # ADRDY
    a("w", 0x30, 1 << 6)                  # L=0, SQ1=1
    a("w", 0x08, (1 << 28) | 1 | 4)       # ADSTART
    assert a("r", 0x00) & 0x4             # EOC
    assert a("r", 0x40) == 2707
    assert not a("r", 0x08) & 4           # ADSTART self-cleared at end of sequence
    # 3-conversion sequence 3,4,1
    a("w", 0x30, 2 | (3 << 6) | (4 << 12) | (1 << 18))
    a("w", 0x08, (1 << 28) | 1 | 4)
    assert [a("r", 0x40) for _ in range(3)] == [100, 4095, 2707]
    # 10-bit resolution (RES=01) and left alignment
    a("w", 0x30, 1 << 6)
    a("w", 0x0C, 1 << 3)
    a("w", 0x08, (1 << 28) | 1 | 4)
    assert a("r", 0x40) == 2707 >> 2
    a("w", 0x0C, 1 << 15)
    a("w", 0x08, (1 << 28) | 1 | 4)
    assert a("r", 0x40) == 2707 << 4


def test_make_resc_contents():
    txt = R.make_resc("/x/fw.elf", "@platforms/cpus/stm32g0.repl", ["usart2"], "/w/u",
                      "/w/l.log", 0.5, ["sysbus.adc SetDefaultValue 600.000000 0"])
    assert "sysbus LoadELF @/x/fw.elf" in txt
    assert "sysbus.usart2 CreateFileBackend @/w/u/usart2.txt true" in txt
    assert 'emulation RunFor "0.500000"' in txt and txt.strip().endswith("quit")


def test_repl_uarts_g4():
    assert R.repl_uarts(str(R.HERE / "stm32g4.repl"), None)[:2] == ["usart1", "usart2"]


def test_no_firmware_spec_is_skipped():
    r = F.run(divider_board("STM32G071"), LoadCase())
    assert r.ok and r.data["skipped"]
    json.dumps(to_dict(r))


def test_unsupported_mcu_reports_clearly():
    r = F.run(divider_board("ATSAMD21G18"), LoadCase(firmware=FirmwareSpec(elf="x.elf")))
    assert not r.ok and "not supported" in r.summary
    assert any("no Renode platform" in f.message for f in r.findings)


def test_missing_renode_returns_not_ok():
    lc = LoadCase(firmware=FirmwareSpec(elf="x.elf", mcu="STM32G071"))
    r = F.run(divider_board("STM32G071"), lc, {"renode": "/nonexistent/renode"})
    assert not r.ok and "Renode not found" in r.summary


@needs_gcc
def test_elf_symbols(elfs):
    syms = R.elf_symbol_table(elfs["normal"]["g0"])
    assert "main" in syms and "fault_loop" in syms
    vec = R.elf_entry_vectors(elfs["normal"]["g0"], 4)
    assert vec[1] == syms["Reset_Handler"][0]
    assert vec[3] == syms["HardFault_Handler"][0]


# ============================================================ Renode runs

SWEEP_V = [0.0, 0.05, 0.6, 1.2, 1.65, 2.181818, 2.75, 3.2996]


@pytest.mark.needs_renode
@needs_renode
@pytest.mark.parametrize("chip,part", [("g0", "STM32G071RB")])
def test_adc_sweep_analytic(elfs, chip, part):
    """Tier 1: injected ADC-pin voltage -> printed code = round(V/Vref*4095) +/-1, and the printed
    VBUS equals the firmware's divider maths on that code."""
    rows = []
    for v_adc in SWEEP_V:
        lc = divider_load(elfs["normal"][chip], v_adc * RATIO)
        r = F.run(divider_board(part), lc)
        expected = R.adc_code(v_adc, VREF)
        codes = [raw for _, raw in r.data["adc_raw"]]
        assert len(codes) == 3, r.data.get("uart_lines")
        assert all(abs(c - expected) <= 1 for c in codes), (v_adc, codes, expected)
        vbus = r.data["printed_voltages"]["VBUS"]
        assert all(round(x * 100) == fw_vbus_centivolts(c) for x, c in zip(vbus, codes))
        assert r.ok, [f.message for f in r.findings]
        rows.append((v_adc, expected, codes[0]))
    # record the sweep for the benchmark scoreboard
    out = BENCH / f"results_sweep_{chip}.json"
    out.write_text(json.dumps({"chip": part, "vref": VREF, "rows": [
        {"v_adc": v, "expected_code": e, "renode_code": c} for v, e, c in rows]}, indent=1))


@pytest.mark.needs_renode
@needs_renode
def test_renode_reference_adc_values(elfs):
    """Tier 2: Renode's tests/platforms/STM32F072b.robot 'Should Read ADC' expects
    SetDefaultValue 600 -> 745 and 1200 -> 1489 (Vref 3.3 V, 12 bit). Same ADC base model on G0."""
    ref = json.loads((BENCH / "renode_adc_reference.json").read_text())
    for case in ref["cases"]:
        lc = divider_load(elfs["normal"]["g0"], case["mv"] / 1000 * RATIO)
        r = F.run(divider_board("STM32G071RB"), lc)
        assert {raw for _, raw in r.data["adc_raw"]} == {case["code"]}


@pytest.mark.needs_renode
@needs_renode
@pytest.mark.parametrize("chip,part", [("g0", "STM32G071RB"), ("g4", "STM32G474RE")])
def test_end_to_end_divider_board(elfs, chip, part):
    r = F.run(divider_board(part), divider_load(elfs["normal"][chip], 24.0))
    assert r.ok, [f.message for f in r.findings]
    assert not r.findings or all(f.severity == "info" for f in r.findings)
    (chk,) = r.data["voltage_checks"]
    assert chk["net"] == "VBUS" and chk["predicted"] == 24.0
    assert abs(chk["error"]) <= chk["allowed_error"]
    assert r.data["printed_voltages"]["VBUS"] == [24.0, 24.0, 24.0]
    assert r.engine["renode"].startswith("1.15")
    assert r.data["platform_approximate"] == (chip == "g4")
    json.dumps(to_dict(r))


@pytest.mark.needs_renode
@needs_renode
def test_detects_divider_mismatch(elfs):
    """Board has a 200k/10k divider but the firmware assumes 100k/10k: circuit says VBUS=24 V,
    firmware prints ~12.6 V -> error finding."""
    lc = divider_load(elfs["normal"]["g0"], 24.0, ratio=21.0)
    r = F.run(divider_board("STM32G071RB", r_top=200e3), lc)
    assert not r.ok
    assert any(f.where == "net VBUS" and f.severity == "error" for f in r.findings)


@pytest.mark.needs_renode
@needs_renode
def test_detects_missing_uart_and_fault(elfs):
    lc = divider_load(elfs["fault"]["g0"], 24.0, expect_uart=["DONE"])
    r = F.run(divider_board("STM32G071RB"), lc)
    msgs = " | ".join(f.message for f in r.findings)
    assert not r.ok and r.data["fault"]
    assert "fault handler" in msgs and "Expected UART text not seen: 'DONE'" in msgs


@pytest.mark.needs_renode
@needs_renode
def test_build_from_source_dir():
    if not HAVE_GCC:
        pytest.skip("arm-none-eabi-gcc not installed")
    lc = divider_load(None, 12.0)
    lc.firmware.source_dir = str(FW_DIR)
    r = F.run(divider_board("STM32G474RE"), lc)
    assert r.ok, [f.message for f in r.findings]
    assert r.data["elf"].endswith("vbus_stm32g4.elf")


@pytest.mark.needs_renode
@needs_renode
def test_mcu_without_adc_model_is_reported(elfs):
    lc = divider_load(elfs["normal"]["g0"], 24.0, mcu="STM32F407VG", expect_uart=[])
    r = F.run(divider_board("STM32F407VG"), lc)
    assert any("no ADC model" in f.message for f in r.findings)


@pytest.mark.needs_renode
@needs_renode
def test_overrange_adc_input_warns(elfs):
    lc = divider_load(elfs["normal"]["g0"], 40.0)   # 40 V / 11 = 3.64 V > Vref
    r = F.run(divider_board("STM32G071RB"), lc)
    assert any("outside 0..Vref" in f.message for f in r.findings)
    assert all(raw == 4095 for _, raw in r.data["adc_raw"])
