"""Firmware simulation: run the board's firmware on an emulated MCU (Renode) with its ADC inputs
driven by the circuit simulation's node voltages, and check what it does.

  run(board, load, options) -> SimResult

Flow: pick the MCU (FirmwareSpec.mcu, else the board component with params["mcu_part"]) ->
map it to a Renode platform (boardsim.renode.resolve_mcu) -> get an ELF (FirmwareSpec.elf, or
build FirmwareSpec.source_dir with `make` in a temp copy) -> set each ADC channel listed in
FirmwareSpec.adc_pins to load.net_voltages_v[net] -> run `run_s` emulated seconds headless ->
check UART output (expect_uart), faults (final PC in a fault handler, "FAULT" on UART, CPU
abort in the Renode log), and the ADC codes / derived voltages the firmware prints against the
circuit's prediction.

UART conventions understood by the checks (the example firmware in firmware/ follows them):
  "... ch=<n> raw=<code>"   one ADC conversion result (12-bit right-aligned)
  "<NAME>=<value> V"        a voltage the firmware derived, NAME matched against board nets

options:
  renode        path to the renode launcher (default: $RENODE, PATH, /opt/renode/renode)
  timeout_s     wall-clock limit for Renode (default 60 + 120*run_s)
  adc_tol_lsb   allowed |printed code - expected code| (default 1)
  make_args     list of extra `make` arguments when building from source_dir
  elf_name      which ELF to pick after building (default: one whose name contains the family)
  keep_workdir  keep the temp dir (path returned in data["workdir"])
  missing_net_v voltage to apply when an ADC net has no circuit voltage (default 0.0)
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any

from boardsim import renode as R
from boardsim.model import Board, Component, Finding, LoadCase, SimResult

GROUND_NAMES = {"GND", "AGND", "DGND", "PGND", "VSS", "0", "GNDA", "GNDD"}

# ----------------------------------------------------------------------------- helpers


def find_mcu_part(board: Board, spec_mcu: str | None) -> tuple[str | None, str | None]:
    """(part, component ref) — FirmwareSpec.mcu wins, else first component with mcu_part."""
    if spec_mcu:
        return spec_mcu, None
    for c in board.components:
        if c.params.get("mcu_part"):
            return str(c.params["mcu_part"]), c.ref
    for c in board.components:
        if c.params.get("kind") == "mcu" and c.value:
            return c.value, c.ref
    return None, None


_SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "r": 1.0, "k": 1e3, "K": 1e3,
       "M": 1e6, "G": 1e9}


def parse_resistance(text: str) -> float | None:
    """'100k' -> 1e5, '4k7' -> 4700, '10K' -> 1e4, '1M' -> 1e6, '100R' / '100' / '100 ohm'."""
    if text is None:
        return None
    s = str(text).strip().replace("Ω", "").replace("ohm", "").replace("Ohm", "").strip()
    m = re.fullmatch(r"(\d+)([pnuµmrRkKMG])(\d+)", s)
    if m:
        return float(f"{m.group(1)}.{m.group(3)}") * _SI[m.group(2) if m.group(2) != "R" else "r"]
    m = re.fullmatch(r"(\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*([pnuµmrRkKMG])?", s)
    if m:
        mult = _SI.get(m.group(2) if m.group(2) != "R" else "r", 1.0) if m.group(2) else 1.0
        return float(m.group(1)) * mult
    return None


def _resistance(c: Component) -> float | None:
    if c.params.get("resistance_ohm") is not None:
        return float(c.params["resistance_ohm"])
    return parse_resistance(c.value)


def _is_resistor(c: Component) -> bool:
    kind = c.params.get("kind")
    if kind:
        return kind == "resistor"
    return bool(re.match(r"R\d", c.ref)) and _resistance(c) is not None


def _is_ground(net: str, load: LoadCase) -> bool:
    if net.upper() in GROUND_NAMES or net.upper().startswith("GND"):
        return True
    if any(s.ground_net == net for s in load.supplies):
        return True
    v = load.net_voltages_v.get(net)
    return v is not None and abs(v) < 1e-9


def find_divider(board: Board, load: LoadCase, net: str) -> dict | None:
    """Two resistors meeting at `net`, one to ground: returns
    {top_net, r_top, r_bot, ratio=(Rt+Rb)/Rb, refs}. None if not a plain divider."""
    tops, bots = [], []
    for c in board.components:
        if not _is_resistor(c) or len(c.pins) != 2:
            continue
        nets = list(c.pins.values())
        if nets.count(net) != 1:
            continue
        other = nets[0] if nets[1] == net else nets[1]
        r = _resistance(c)
        if r is None or r <= 0:
            continue
        (bots if _is_ground(other, load) else tops).append((c.ref, other, r))
    if len(tops) == 1 and len(bots) == 1:
        (rt_ref, top_net, rt), (rb_ref, _, rb) = tops[0], bots[0]
        return {"top_net": top_net, "r_top": rt, "r_bot": rb, "ratio": (rt + rb) / rb,
                "refs": [rt_ref, rb_ref]}
    return None


_RAW_RE = re.compile(r"ch\s*=\s*(\d+)\s+raw\s*=\s*(\d+)", re.I)
_VAL_RE = re.compile(r"([A-Za-z_+][\w+\-]*)\s*=\s*(-?\d+(?:\.\d+)?)\s*V\b")


def parse_uart(text: str) -> dict[str, Any]:
    """Extract ADC conversions and printed voltages from UART text."""
    lines = [l.rstrip("\r") for l in text.splitlines()]
    raws: list[tuple[int, int]] = []
    vals: dict[str, list[float]] = {}
    for l in lines:
        for m in _RAW_RE.finditer(l):
            raws.append((int(m.group(1)), int(m.group(2))))
        for m in _VAL_RE.finditer(l):
            vals.setdefault(m.group(1), []).append(float(m.group(2)))
    return {"lines": lines, "adc_raw": raws, "voltages": vals}


def _norm(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", name.upper())


def _fault_ranges(elf: str) -> dict[str, tuple[int, int]]:
    """Fault-handler address ranges: symbols named *Fault*/fault_loop/Default_Handler (with
    their ELF sizes) and the HardFault vector target (4 bytes if no symbol covers it)."""
    out: dict[str, tuple[int, int]] = {}
    try:
        for n, (a, size) in R.elf_symbol_table(elf).items():
            if n in ("fault_loop", "Default_Handler") or "Fault" in n:
                out[n] = (a, a + max(size, 2))
        vec = R.elf_entry_vectors(elf, 4)
        if len(vec) >= 4 and vec[3] and not any(lo <= vec[3] < hi for lo, hi in out.values()):
            out["vector[HardFault]"] = (vec[3], vec[3] + 4)
    except Exception:
        pass
    return out


def build_firmware(source_dir: str, workdir: str, family: str, make_args: list[str] | None,
                   elf_name: str | None) -> tuple[str | None, str]:
    """Copy source_dir into workdir, run make, return (elf path, log)."""
    dst = os.path.join(workdir, "src")
    shutil.copytree(source_dir, dst, ignore=shutil.ignore_patterns("build", ".git"))
    try:
        p = subprocess.run(["make", *(make_args or [])], cwd=dst, capture_output=True,
                           text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"make failed to run: {e}"
    log = p.stdout + p.stderr
    if p.returncode != 0:
        return None, log
    elfs = sorted(glob.glob(os.path.join(dst, "**", "*.elf"), recursive=True))
    if elf_name:
        elfs = [e for e in elfs if os.path.basename(e) == elf_name]
    elif len(elfs) > 1:
        fam = [e for e in elfs if family.lower() in os.path.basename(e).lower()]
        elfs = fam or elfs
    return (elfs[0] if elfs else None), log


# ----------------------------------------------------------------------------- run


def _result(ok: bool, summary: str, findings: list[Finding], data: dict, engine: dict,
            t0: float, assumptions: list[str] | None = None, uncertainty: str = "") -> SimResult:
    return SimResult(sim="firmware", ok=ok and not any(f.severity == "error" for f in findings),
                     summary=summary, findings=findings, data=data,
                     assumptions=assumptions or [], uncertainty=uncertainty or
                     "ADC codes are the ideal transfer function +/-1 LSB; real-part ADC error "
                     "(offset, gain, INL, source impedance) is not modelled.",
                     engine=engine, runtime_s=time.monotonic() - t0)


def run(board: Board, load: LoadCase, options: dict | None = None) -> SimResult:
    t0 = time.monotonic()
    opt = dict(options or {})
    spec = load.firmware
    engine = {"renode": "not run"}
    findings: list[Finding] = []
    if spec is None:
        return _result(True, "No firmware specified in the load case; nothing to run.",
                       [], {"skipped": True}, engine, t0)

    part, mcu_ref = find_mcu_part(board, spec.mcu)
    if not part:
        findings.append(Finding("error", "firmware", "No MCU given: set FirmwareSpec.mcu or "
                                "params['mcu_part'] on the MCU component."))
        return _result(False, "Firmware not run: MCU unknown.", findings, {}, engine, t0)
    where = mcu_ref or part
    try:
        mcu = R.resolve_mcu(part)
    except R.UnsupportedMcu as e:
        findings.append(Finding("error", where, str(e)))
        return _result(False, f"Firmware not run: {part} is not supported.", findings,
                       {"mcu": part}, engine, t0)

    renode = R.find_renode(opt.get("renode"))
    if renode is None:
        findings.append(Finding("error", "firmware", "Renode is not installed (run "
                                "scripts/install_renode.sh, or pass options['renode'])."))
        return _result(False, "Firmware not run: Renode not found.", findings,
                       {"mcu": part}, engine, t0)
    engine = {"renode": R.renode_version(renode), "platform": os.path.basename(mcu.repl)}

    workdir = tempfile.mkdtemp(prefix="boardsim_fw_")
    try:
        return _run_in(workdir, board, load, opt, spec, part, where, mcu, renode, engine,
                       findings, t0)
    finally:
        if not opt.get("keep_workdir"):
            shutil.rmtree(workdir, ignore_errors=True)


def _run_in(workdir, board, load, opt, spec, part, where, mcu, renode, engine, findings, t0):
    data: dict[str, Any] = {"mcu": part, "family": mcu.family, "platform": mcu.repl,
                            "platform_approximate": mcu.approximate, "adc_model": mcu.adc_kind,
                            "run_s": spec.run_s}
    if opt.get("keep_workdir"):
        data["workdir"] = workdir
    assumptions = [
        f"MCU {part} emulated with Renode platform {os.path.basename(mcu.repl)}"
        + (" (boardsim approximation, not a Renode-shipped model)" if mcu.approximate else ""),
        f"ADC: ideal {mcu.adc_bits}-bit converter, Vref = {mcu.vref_v} V, no offset/gain/INL/noise,"
        " infinite input impedance (no divider loading by the sampling capacitor).",
        "Clock tree, flash wait states and peripheral timing are not modelled; emulated time "
        "is instruction-count based.",
        "Node voltages are DC values from load.net_voltages_v, held constant for the whole run.",
    ]
    if mcu.notes:
        assumptions.append(mcu.notes)

    # ---- ELF
    elf = spec.elf
    if elf and not os.path.isfile(elf):
        findings.append(Finding("error", "firmware", f"ELF not found: {elf}"))
        elf = None
    if not elf and spec.source_dir:
        elf, log = build_firmware(spec.source_dir, workdir, mcu.family, opt.get("make_args"),
                                  opt.get("elf_name"))
        data["build_log_tail"] = log[-2000:]
        if not elf:
            findings.append(Finding("error", "firmware", "Firmware build failed (see "
                                    "data.build_log_tail)."))
    if not elf:
        if not any(f.severity == "error" for f in findings):
            findings.append(Finding("error", "firmware", "No firmware: give FirmwareSpec.elf "
                                    "or FirmwareSpec.source_dir."))
        return _result(False, "Firmware not run: no ELF.", findings, data, engine, t0, assumptions)
    data["elf"] = elf

    # ---- ADC inputs
    adc_volts: dict[tuple[str, int], float] = {}
    channels = []
    if spec.adc_pins and mcu.adc_kind == "none":
        findings.append(Finding("warning", where, f"Renode has no ADC model for {mcu.family}: "
                                "ADC inputs cannot be driven from the circuit; firmware ADC "
                                "readings in this run are meaningless."))
    for pin, net in spec.adc_pins.items():
        v = load.net_voltages_v.get(net)
        entry: dict[str, Any] = {"pin": pin, "net": net, "volts": v}
        if v is None:
            v = float(opt.get("missing_net_v", 0.0))
            entry["volts"] = v
            findings.append(Finding("warning", f"net {net}", f"No circuit voltage for ADC net "
                                    f"{net} (pin {pin}); applied {v} V."))
        if mcu.adc_kind != "none":
            ac = mcu.channel_for(pin)
            if ac is None:
                findings.append(Finding("error", where, f"Pin {pin} is not an ADC input of "
                                        f"{mcu.family} in boardsim's pin table."))
            else:
                adc, ch = ac
                adc_volts[(adc, ch)] = v
                entry.update(adc=adc, channel=ch,
                             expected_code=R.adc_code(v, mcu.vref_v, mcu.adc_bits))
                if v > mcu.vref_v or v < 0:
                    findings.append(Finding("warning", f"net {net}", f"ADC input {v:.3f} V is "
                                            f"outside 0..Vref ({mcu.vref_v} V); reading clips.",
                                            value=v, limit=mcu.vref_v, unit="V"))
        div = find_divider(board, load, net)
        if div:
            entry["divider"] = div
        channels.append(entry)
    data["adc_channels"] = channels

    repl, cmds = R.build_platform(mcu, adc_volts, workdir)
    timeout = float(opt.get("timeout_s", 60 + 120 * spec.run_s))
    rr = R.run_renode(renode, elf, repl, workdir, spec.run_s, cmds, timeout_s=timeout)
    data.update(renode_wall_s=round(rr.wall_s, 3), final_pc=rr.pc, resc=rr.resc)
    if rr.timed_out:
        findings.append(Finding("error", "firmware", f"Renode did not finish within {timeout:.0f}"
                                " s wall clock (emulator hang)."))
    elif not rr.ok:
        findings.append(Finding("error", "firmware", "Renode failed: "
                                + rr.stdout.strip()[-600:]))
    if not rr.ok:
        data["renode_output_tail"] = rr.stdout[-3000:]
        return _result(False, "Firmware run failed in Renode.", findings, data, engine, t0,
                       assumptions)

    uart = {k: v for k, v in rr.uart.items() if v}
    text = "\n".join(uart.values())
    parsed = parse_uart(text)
    data["uart"] = uart
    data["uart_lines"] = parsed["lines"]
    data["adc_raw"] = parsed["adc_raw"]
    data["printed_voltages"] = parsed["voltages"]

    # ---- faults / hangs
    faults = _fault_ranges(elf)
    fault_hit = [n for n, (lo, hi) in faults.items() if rr.pc is not None and lo <= rr.pc < hi]
    data["fault"] = bool(fault_hit)
    if fault_hit:
        findings.append(Finding("error", where, f"Firmware ended in a fault handler "
                                f"({', '.join(fault_hit)}) at PC=0x{rr.pc:08x}."))
    for l in parsed["lines"]:
        if re.search(r"\b(FAULT|HardFault)\b", l):
            findings.append(Finding("error", where, f"Firmware reported a fault: {l.strip()}"))
            break
    aborts = [l for l in rr.log.splitlines() if re.search(r"CPU abort|Hard ?fault", l, re.I)]
    if aborts:
        findings.append(Finding("error", where, "Renode reported a CPU abort/fault: "
                                + aborts[0].strip()))
    unmapped = [l for l in rr.log.splitlines() if "non existing peripheral" in l
                or "Unhandled" in l]
    data["unmapped_accesses"] = len(unmapped)
    if unmapped:
        findings.append(Finding("info", where, f"{len(unmapped)} accesses to unmodelled "
                                f"registers/peripherals, e.g. {unmapped[0].strip()[-160:]}"))
    if not text.strip():
        findings.append(Finding("warning", where, f"No UART output in {spec.run_s} s emulated "
                                "time (firmware hung early, or prints on an unmodelled port)."))
    for exp in spec.expect_uart:
        if not any(exp in l for l in parsed["lines"]):
            findings.append(Finding("error", where, f"Expected UART text not seen: {exp!r}"))

    # ---- ADC codes
    tol = int(opt.get("adc_tol_lsb", 1))
    lsb = mcu.vref_v / ((1 << mcu.adc_bits) - 1)
    for e in channels:
        if "expected_code" not in e:
            continue
        reads = [raw for ch, raw in parsed["adc_raw"] if ch == e["channel"]]
        e["firmware_codes"] = reads
        if not reads:
            continue
        worst = max(reads, key=lambda r: abs(r - e["expected_code"]))
        if abs(worst - e["expected_code"]) > tol:
            findings.append(Finding("error", f"net {e['net']}", f"Firmware read ADC code {worst} "
                                    f"on {e['pin']} but the circuit predicts "
                                    f"{e['expected_code']} ({e['volts']:.4f} V).",
                                    value=worst, limit=e["expected_code"], unit="LSB"))

    # ---- derived voltages (e.g. VBUS through a divider)
    comparisons = []
    names = list(parsed["voltages"])
    for e in channels:
        div = e.get("divider")
        ratio = div["ratio"] if div else 1.0
        src_net = div["top_net"] if div else e["net"]
        predicted = load.net_voltages_v.get(src_net)
        if predicted is None:
            predicted = e["volts"] * ratio
        match = [n for n in names if _norm(n) == _norm(src_net)]
        if not match and len(channels) == 1 and len(names) == 1:
            match = names
        if not match:
            continue
        printed = parsed["voltages"][match[0]]
        allow = ratio * lsb * (tol + 0.5) + 0.006
        clip = mcu.vref_v * ratio
        worst = max(printed, key=lambda p: abs(p - predicted))
        comp = {"net": src_net, "printed_as": match[0], "printed": printed,
                "predicted": predicted, "ratio": ratio, "allowed_error": allow,
                "error": worst - predicted}
        comparisons.append(comp)
        if predicted > clip:
            findings.append(Finding("warning", f"net {src_net}", f"{src_net} = {predicted:.2f} V "
                                    f"exceeds the ADC full scale through this divider "
                                    f"({clip:.2f} V).", value=predicted, limit=clip, unit="V"))
        elif abs(worst - predicted) > allow:
            findings.append(Finding("error", f"net {src_net}", f"Firmware reports "
                                    f"{match[0]}={worst:.3f} V but the circuit predicts "
                                    f"{predicted:.3f} V (allowed +/-{allow:.3f} V).",
                                    value=worst, limit=predicted, unit="V"))
    data["voltage_checks"] = comparisons

    n_err = sum(f.severity == "error" for f in findings)
    bits = [f"{part} firmware ran {spec.run_s:g} s emulated in Renode"]
    if comparisons:
        bits.append("; " + ", ".join(f"{c['printed_as']}={c['printed'][-1]:.2f} V "
                                     f"(circuit {c['predicted']:.2f} V)" for c in comparisons))
    bits.append(f"; {n_err} problem(s)." if n_err else "; all checks passed.")
    return _result(True, "".join(bits), findings, data, engine, t0, assumptions)
