"""Renode helpers for the Firmware simulation.

Public pieces (all usable without a Board):
  find_renode(path=None)          -> path to the `renode` launcher or None
  renode_version(renode)          -> version string
  resolve_mcu(part)               -> McuPlatform (raises UnsupportedMcu)
  adc_code(v, vref, bits=12)      -> the code an ideal ADC (and Renode's STM32 ADC model) returns
  build_platform(mcu, adc_mv)     -> (repl path/text, adc monitor commands)
  make_resc(...)                  -> .resc script text
  run_renode(...)                 -> RenodeRun (UART text per UART, log, final PC, timing)
  elf_symbols(path)               -> {name: address} from an ELF32 symbol table (no external tools)

Platform table (see docs/notes/firmware.md for the full discussion):

  part regex        Renode platform                 ADC injection
  STM32G0.*         platforms/cpus/stm32g0.repl     native STM32G0_ADC  (`adc SetDefaultValue mV ch`)
  STM32G4.*         boardsim renode/stm32g4.repl    boardsim Python ADC (codes baked per run)
  STM32F0[3-9].*    platforms/cpus/stm32f072.repl   native STM32F0_ADC  (same API as G0)
  STM32F4(12).*     platforms/cpus/stm32f412.repl   none (no ADC model in Renode for F4)
  STM32F4(2|3)9.*   platforms/cpus/stm32f429.repl   none
  STM32F4.*         platforms/cpus/stm32f4.repl     none
  NRF52840.*        platforms/cpus/nrf52840.repl    none (no SAADC model)
"""
from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_RENODE_PATHS = ("/opt/renode/renode",)


class UnsupportedMcu(ValueError):
    pass


# ------------------------------------------------------------------ pin -> ADC channel tables
# STM32G0x1 (DS12232 / DS13560 pinout, "ADC_INx" additional functions).
_G0_PINS = {
    "PA0": 0, "PA1": 1, "PA2": 2, "PA3": 3, "PA4": 4, "PA5": 5, "PA6": 6, "PA7": 7,
    "PB0": 8, "PB1": 9, "PB2": 10, "PB10": 11, "PB11": 15, "PB12": 16, "PA13": 17, "PA14": 18,
}
# STM32F07x (DS9826): ADC_IN0..15
_F0_PINS = {
    "PA0": 0, "PA1": 1, "PA2": 2, "PA3": 3, "PA4": 4, "PA5": 5, "PA6": 6, "PA7": 7,
    "PB0": 8, "PB1": 9, "PC0": 10, "PC1": 11, "PC2": 12, "PC3": 13, "PC4": 14, "PC5": 15,
}
# STM32G474 (DS12288 table "STM32G474xx pin definition", ADC1_INx / ADC12_INx).
_G4_ADC1_PINS = {
    "PA0": 1, "PA1": 2, "PA2": 3, "PA3": 4, "PB14": 5, "PC0": 6, "PC1": 7, "PC2": 8,
    "PC3": 9, "PF0": 10, "PB12": 11, "PB1": 12, "PB11": 14, "PB0": 15,
}
_G4_ADC2_PINS = {
    "PA0": 1, "PA1": 2, "PA6": 3, "PA7": 4, "PC4": 5, "PC0": 6, "PC1": 7, "PC2": 8,
    "PC3": 9, "PF1": 10, "PC5": 11, "PB2": 12, "PA5": 13, "PB11": 14, "PB15": 15, "PA4": 17,
}


@dataclass
class McuPlatform:
    part: str                       # as requested
    family: str                     # "STM32G0", "STM32G4", ...
    repl: str                       # "@platforms/cpus/x.repl" (Renode-relative) or abs path
    adc_kind: str                   # "renode-native" | "boardsim-python" | "none"
    adc_peripherals: dict[str, dict[str, int]] = field(default_factory=dict)  # adc -> pin->ch
    vref_v: float = 3.3
    adc_bits: int = 12
    approximate: bool = False       # True if the platform is a boardsim approximation
    notes: str = ""

    def channel_for(self, pin: str) -> tuple[str, int] | None:
        """Map an MCU pin ("PA0", "U1.PA0", "ADC_IN5", "ADC2_IN3", "IN5") to (adc, channel)."""
        p = pin.upper().split(".")[-1].split("/")[0].strip()
        m = re.fullmatch(r"(?:ADC(\d*)_?)?IN(\d+)", p)
        if m and self.adc_peripherals:
            names = list(self.adc_peripherals)
            idx = int(m.group(1)) - 1 if m.group(1) else 0
            if 0 <= idx < len(names):
                return names[idx], int(m.group(2))
            return None
        for adc, table in self.adc_peripherals.items():
            if p in table:
                return adc, table[p]
        return None


def _p(rel: str) -> str:
    return "@platforms/cpus/" + rel


_TABLE: list[tuple[str, dict]] = [
    (r"STM32G0", dict(family="STM32G0", repl=_p("stm32g0.repl"), adc_kind="renode-native",
                       adc_peripherals={"adc": _G0_PINS})),
    (r"STM32G4", dict(family="STM32G4", repl=str(HERE / "stm32g4.repl"),
                       adc_kind="boardsim-python",
                       adc_peripherals={"adc1": _G4_ADC1_PINS, "adc2": _G4_ADC2_PINS},
                       approximate=True,
                       notes="Renode has no STM32G4; boardsim approximation (see stm32g4.repl)")),
    (r"STM32F0[3-9]", dict(family="STM32F0", repl=_p("stm32f072.repl"), adc_kind="renode-native",
                            adc_peripherals={"adc": _F0_PINS})),
    (r"STM32F412", dict(family="STM32F4", repl=_p("stm32f412.repl"), adc_kind="none")),
    (r"STM32F4[23]9", dict(family="STM32F4", repl=_p("stm32f429.repl"), adc_kind="none")),
    (r"STM32F4", dict(family="STM32F4", repl=_p("stm32f4.repl"), adc_kind="none")),
    (r"NRF52840", dict(family="nRF52840", repl=_p("nrf52840.repl"), adc_kind="none",
                        vref_v=0.6)),
]

SUPPORTED_TABLE = [(pat, d["family"], d["repl"], d["adc_kind"]) for pat, d in _TABLE]


def resolve_mcu(part: str) -> McuPlatform:
    key = re.sub(r"[^A-Z0-9]", "", (part or "").upper())
    for pat, d in _TABLE:
        if re.match(pat, key):
            return McuPlatform(part=part, **d)
    raise UnsupportedMcu(
        f"MCU '{part}' has no Renode platform in boardsim (supported: STM32G0, STM32G4 "
        f"(approximation), STM32F0x, STM32F4, nRF52840)")


# ------------------------------------------------------------------ ADC maths

def adc_code(v: float, vref: float = 3.3, bits: int = 12) -> int:
    """Ideal ADC transfer function, identical to Renode's STM32_ADC_Common.MillivoltsToSample:
    code = round(V / Vref * (2^bits - 1)), clamped to [0, 2^bits - 1]. Python's round() is
    round-half-to-even, the same as C#'s Math.Round default used by Renode."""
    full = (1 << bits) - 1
    code = round(v / vref * full)
    return max(0, min(full, code))


def stm32g4_adc_script(name: str, base: int, codes: dict[int, int]) -> str:
    """Python-peripheral model of one STM32G4 ADC (RM0440 ch. 21, register subset):
    ISR(0x00, W1C) IER(0x04) CR(0x08: ADEN/ADDIS/ADSTART/ADSTP/ADCAL/ADVREGEN/DEEPPWD)
    CFGR(0x0C: RES[4:3], ALIGN[15]) SQR1..4(0x30..0x3C) DR(0x40). Single/regular sequences:
    ADSTART converts SQ1..SQ(L+1) one per DR read; EOC/EOS set; ADSTART self-clears at EOS.
    `codes` maps channel -> 12-bit code (computed in boardsim from the node voltage)."""
    code_txt = "{" + ", ".join(f"{int(k)}: {int(v)}" for k, v in sorted(codes.items())) + "}"
    return f"""# boardsim STM32G4 ADC model ({name} @ {hex(base)}), generated
if request.isInit:
    codes = {code_txt}
    r = {{0x08: 0x20000000}}
    seq = []
    pos = [0]
def sq():
    n = (r.get(0x30, 0) & 0xF) + 1
    ch = []
    for i in range(n):
        k = i + 1
        reg, sh = (0x30, 6 * k) if k <= 4 else (0x34 + 4 * ((k - 5) // 5), 6 * ((k - 5) % 5))
        ch.append((r.get(reg, 0) >> sh) & 0x1F)
    return ch
def conv(ch):
    c = codes.get(ch, 0)
    res = (r.get(0x0C, 0) >> 3) & 3
    c = c >> (2 * res)
    if (r.get(0x0C, 0) >> 15) & 1:
        c = c << (4 + 2 * res)
    return c
def load():
    r[0x40] = conv(seq[pos[0]])
    r[0x00] = r.get(0x00, 0) | 0x6
    if pos[0] == len(seq) - 1:
        r[0x00] = r.get(0x00, 0) | 0x8
if request.isInit:
    pass
elif request.isWrite:
    o = int(request.offset)
    v = int(request.value)
    if o == 0x00:
        r[0x00] = r.get(0x00, 0) & (0xFFFFFFFF ^ v)
    elif o == 0x08:
        cr = (r.get(0x08, 0) & 0x5) | (v & (0xFFFFFFFF ^ 0x80000037))
        if v & 1:
            cr = cr | 1
            r[0x00] = r.get(0x00, 0) | 1
        if v & 2:
            cr = cr & (0xFFFFFFFF ^ 1)
        if (v & 4) and (cr & 1):
            seq[:] = sq()
            pos[0] = 0
            cr = cr | 4
            load()
        if v & 0x10:
            cr = cr & (0xFFFFFFFF ^ 4)
        r[0x08] = cr
    else:
        r[o] = v
elif request.isRead:
    o = int(request.offset)
    request.value = r.get(o, 0)
    if o == 0x40:
        r[0x00] = r.get(0x00, 0) & (0xFFFFFFFF ^ 0x4)
        if (r.get(0x08, 0) & 4) and seq:
            if pos[0] < len(seq) - 1:
                pos[0] += 1
                load()
            else:
                r[0x08] = r.get(0x08, 0) & (0xFFFFFFFF ^ 4)
"""


_REGFILE_SCRIPT = """# plain read-back register file
if request.isInit:
    r = {}
elif request.isWrite:
    r[int(request.offset)] = int(request.value)
elif request.isRead:
    request.value = r.get(int(request.offset), 0)
"""


def _python_peripheral(name: str, base: int, size: int, script_path: Path) -> str:
    # Scripts are referenced by file: inline repl scripts trip the 1.15 .repl parser on some
    # Python expressions.
    return (f"\n{name}: Python.PythonPeripheral @ sysbus {hex(base)}\n"
            f"    size: {hex(size)}\n    initable: true\n    filename: \"{script_path}\"\n")


_G4_ADC_BASES = {"adc1": 0x50000000, "adc2": 0x50000100}


def build_platform(mcu: McuPlatform, adc_volts: dict[tuple[str, int], float],
                   workdir: str | os.PathLike) -> tuple[str, list[str]]:
    """Return (repl reference for LoadPlatformDescription, monitor commands that set ADC inputs).
    adc_volts: {(adc_name, channel): volts}."""
    cmds: list[str] = []
    if mcu.adc_kind == "renode-native":
        for (adc, ch), v in sorted(adc_volts.items()):
            # clip like the real input stage (Renode's model wraps on overrange mV)
            v = min(max(v, 0.0), mcu.vref_v)
            cmds.append(f"sysbus.{adc} SetDefaultValue {v * 1000.0:.6f} {ch}")
        return mcu.repl, cmds
    if mcu.adc_kind == "boardsim-python":
        text = Path(mcu.repl).read_text()
        wd = Path(workdir)
        for adc, base in _G4_ADC_BASES.items():
            codes = {ch: adc_code(v, mcu.vref_v, mcu.adc_bits)
                     for (a, ch), v in adc_volts.items() if a == adc}
            sp = wd / f"{adc}.py"
            sp.write_text(stm32g4_adc_script(adc, base, codes))
            text += _python_peripheral(adc, base, 0x100, sp)
        sp = wd / "adc12common.py"
        sp.write_text(_REGFILE_SCRIPT)
        text += _python_peripheral("adc12common", 0x50000300, 0x100, sp)
        out = Path(workdir) / (Path(mcu.repl).stem + "_generated.repl")
        out.write_text(text)
        return "@" + str(out), cmds
    return mcu.repl, cmds


# ------------------------------------------------------------------ Renode discovery / version

def find_renode(path: str | None = None) -> str | None:
    """An explicit `path` is used alone (None if it is not executable); otherwise $RENODE,
    `renode` on PATH, then /opt/renode/renode."""
    if path:
        cands = [path]
    else:
        cands = [os.environ.get("RENODE"), shutil.which("renode"), *DEFAULT_RENODE_PATHS]
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return os.path.realpath(c)
    return None


def renode_root(renode: str) -> Path:
    return Path(os.path.realpath(renode)).parent


def renode_version(renode: str) -> str:
    try:
        out = subprocess.run([renode, "--version"], capture_output=True, text=True, timeout=60)
        m = re.search(r"v?(\d+\.\d+\.\d+[\w.]*)", out.stdout + out.stderr)
        return m.group(1) if m else "unknown"
    except Exception:  # pragma: no cover - defensive
        return "unknown"


def repl_uarts(repl_ref: str, renode: str | None) -> list[str]:
    """UART peripheral names in a .repl (follows `using`)."""
    def resolve(ref: str, base: Path | None) -> Path | None:
        ref = ref.strip().strip('"')
        if ref.startswith("@"):
            ref = ref[1:]
            if not os.path.isabs(ref) and renode:
                return renode_root(renode) / ref
        p = Path(ref)
        if not p.is_absolute() and base is not None:
            p = base / p
        return p

    names: list[str] = []
    seen: set[Path] = set()

    def walk(p: Path | None) -> None:
        if p is None or not p.exists() or p in seen:
            return
        seen.add(p)
        for line in p.read_text().splitlines():
            m = re.match(r'\s*using\s+"([^"]+)"', line)
            if m:
                walk(resolve(m.group(1), p.parent))
            m = re.match(r"^(\w+):\s*UART\.", line)
            if m and m.group(1) not in names:
                names.append(m.group(1))

    walk(resolve(repl_ref, None))
    return names


# ------------------------------------------------------------------ ELF symbols (no deps)

def elf_symbols(path: str | os.PathLike) -> dict[str, int]:
    """Function/object symbols of a little-endian ELF32 file -> address (thumb bit cleared)."""
    return {n: a for n, (a, _) in elf_symbol_table(path).items()}


def elf_symbol_table(path: str | os.PathLike) -> dict[str, tuple[int, int]]:
    """Function/object symbols of a little-endian ELF32 file -> (address, size)."""
    data = Path(path).read_bytes()
    if data[:4] != b"\x7fELF" or data[4] != 1:
        raise ValueError(f"{path}: not an ELF32 file")
    e_shoff, = struct.unpack_from("<I", data, 0x20)
    e_shentsize, e_shnum = struct.unpack_from("<HH", data, 0x2E)
    secs = [struct.unpack_from("<IIIIIIIIII", data, e_shoff + i * e_shentsize)
            for i in range(e_shnum)]
    out: dict[str, tuple[int, int]] = {}
    for s in secs:
        if s[1] != 2:                       # SHT_SYMTAB
            continue
        strtab = secs[s[6]]
        st_off = strtab[4]
        for j in range(s[5] // 16):
            name_off, value, size, info, other, shndx = struct.unpack_from(
                "<IIIBBH", data, s[4] + j * 16)
            if not name_off or (info & 0xF) not in (1, 2):
                continue
            end = data.index(b"\0", st_off + name_off)
            out[data[st_off + name_off:end].decode(errors="replace")] = (value & ~1, size)
    return out


def elf_entry_vectors(path: str | os.PathLike, count: int = 16) -> list[int]:
    """First `count` words of the vector table (lowest-address PT_LOAD segment)."""
    data = Path(path).read_bytes()
    e_phoff, = struct.unpack_from("<I", data, 0x1C)
    e_phentsize, e_phnum = struct.unpack_from("<HH", data, 0x2A)
    segs = []
    for i in range(e_phnum):
        p_type, p_offset, p_vaddr, p_paddr, p_filesz = struct.unpack_from(
            "<IIIII", data, e_phoff + i * e_phentsize)
        if p_type == 1 and p_filesz >= 4 * count:
            segs.append((p_paddr, p_offset))
    if not segs:
        return []
    _, off = min(segs)
    return [w & ~1 for w in struct.unpack_from(f"<{count}I", data, off)]


# ------------------------------------------------------------------ .resc and runner

@dataclass
class RenodeRun:
    ok: bool
    uart: dict[str, str]
    log: str
    stdout: str
    pc: int | None
    timed_out: bool
    returncode: int | None
    wall_s: float
    resc: str


def make_resc(elf: str, repl_ref: str, uarts: list[str], uart_dir: str, log_path: str,
              run_s: float, adc_cmds: list[str], extra: list[str] | None = None) -> str:
    lines = [
        f"logFile @{log_path}",
        'mach create "dut"',
        f"machine LoadPlatformDescription {repl_ref}",
        f"sysbus LoadELF @{elf}",
    ]
    for u in uarts:
        lines.append(f"sysbus.{u} CreateFileBackend @{os.path.join(uart_dir, u + '.txt')} true")
    lines += adc_cmds
    lines += extra or []
    lines += [
        f'emulation RunFor "{run_s:.6f}"',
        "sysbus.cpu PC",
        "quit",
    ]
    return "\n".join(lines) + "\n"


def run_renode(renode: str, elf: str, repl_ref: str, workdir: str, run_s: float,
               adc_cmds: list[str], timeout_s: float = 120.0,
               extra: list[str] | None = None) -> RenodeRun:
    wd = Path(workdir)
    uart_dir = wd / "uart"
    uart_dir.mkdir(parents=True, exist_ok=True)
    log_path = wd / "renode.log"
    uarts = repl_uarts(repl_ref, renode)
    resc = make_resc(elf, repl_ref, uarts, str(uart_dir), str(log_path), run_s, adc_cmds, extra)
    resc_path = wd / "run.resc"
    resc_path.write_text(resc)
    cmd = [renode, "--disable-xwt", "--console", "--plain", "-e", f"include @{resc_path}"]
    t0 = time.monotonic()
    timed_out = False
    rc: int | None = None
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s,
                              stdin=subprocess.DEVNULL, cwd=str(wd))
        stdout = proc.stdout + proc.stderr
        rc = proc.returncode
    except subprocess.TimeoutExpired as e:
        timed_out = True
        stdout = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) \
            else (e.stdout or "")
    wall = time.monotonic() - t0
    uart_txt = {}
    for u in uarts:
        f = uart_dir / (u + ".txt")
        if f.exists():
            uart_txt[u] = f.read_text(errors="replace")
    log = log_path.read_text(errors="replace") if log_path.exists() else ""
    pc = None
    after = stdout.split("emulation RunFor", 1)[-1]
    m = re.search(r"^\s*(?:\(\w+\)\s*)?(0x[0-9a-fA-F]+)\s*$", after, re.M)
    if m:
        pc = int(m.group(1), 16)
    ok = (not timed_out) and "Machine paused" in (log + stdout) and pc is not None
    return RenodeRun(ok=ok, uart=uart_txt, log=log, stdout=stdout, pc=pc, timed_out=timed_out,
                     returncode=rc, wall_s=wall, resc=resc)
