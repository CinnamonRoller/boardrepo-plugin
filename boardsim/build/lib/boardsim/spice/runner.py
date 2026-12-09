"""Run ngspice in batch mode and parse its raw output.

    res = run_netlist(text)                       # analyses taken from the netlist
    res = run_netlist(text, ".tran 1u 1m")        # replace the netlist's analysis cards
    res.ok, res.raw.plot("transient")["v(out)"]

ngspice is optional: if it is not on PATH (or ``$BOARDSIM_NGSPICE``), every call returns
``ok=False`` with ``error`` explaining why instead of raising.  Each run happens in its own
temporary directory (so no ``.spiceinit`` in the caller's cwd is picked up) with a timeout.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from functools import lru_cache

from .raw import RawFile, parse_raw

ANALYSIS_CARDS = (".op", ".dc", ".tran", ".ac", ".noise", ".tf", ".pz", ".sens", ".disto", ".four")

# stdout/stderr lines that mean the run did not produce trustworthy numbers
_FATAL_PATTERNS = re.compile(
    r"(error|fatal|singular matrix|timestep too small|no such|unknown (?:model|subckt|parameter)|"
    r"could not find|unable to find|iteration limit reached|gmin stepping failed|"
    r"source stepping failed|doanalyses: )",
    re.IGNORECASE,
)
_BENIGN = re.compile(r"(warning: .*no dc value|note: |simulation interrupted due to error!?\s*$)",
                     re.IGNORECASE)


@dataclass
class NgspiceResult:
    ok: bool
    raw: RawFile | None = None
    stdout: str = ""
    stderr: str = ""
    returncode: int | None = None
    error: str = ""
    warnings: list[str] = field(default_factory=list)
    version: str = ""
    runtime_s: float = 0.0
    netlist: str = ""

    def plot(self, kind: str):
        return self.raw.plot(kind) if self.raw else None


def find_ngspice() -> str | None:
    exe = os.environ.get("BOARDSIM_NGSPICE")
    if exe and (os.path.isfile(exe) or shutil.which(exe)):
        return shutil.which(exe) or exe
    return shutil.which("ngspice")


@lru_cache(maxsize=4)
def _version_of(exe: str) -> str:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    m = re.search(r"ngspice-([\w.+-]+)", out.stdout + out.stderr)
    return f"ngspice-{m.group(1)}" if m else "unknown"


def ngspice_version() -> str | None:
    """'ngspice-42' style string, or None when ngspice is not installed."""
    exe = find_ngspice()
    return _version_of(exe) if exe else None


def engine_info() -> dict[str, str]:
    v = ngspice_version()
    return {"ngspice": v or "not installed", "ngspice_path": find_ngspice() or ""}


def _split_lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").split("\n")


def replace_analyses(text: str, analysis: str | list[str]) -> str:
    """Drop the netlist's analysis cards (outside .control) and insert `analysis` before .end."""
    cards = [analysis] if isinstance(analysis, str) else list(analysis)
    out: list[str] = []
    in_control = False
    inserted = False
    for i, line in enumerate(_split_lines(text)):
        low = line.strip().lower()
        if i > 0 and low.startswith(".control"):
            in_control = True
        if in_control:
            out.append(line)
            if low.startswith(".endc"):
                in_control = False
            continue
        if i > 0 and low.split(" ")[0] in ANALYSIS_CARDS:
            continue
        if i > 0 and low.startswith(".end") and not low.startswith(".ends") and not inserted:
            out.extend(cards)
            inserted = True
        out.append(line)
    if not inserted:
        out.extend(cards)
        out.append(".end")
    return "\n".join(out)


def _ensure_end(text: str) -> str:
    lines = [l for l in _split_lines(text)]
    for l in lines[1:]:
        s = l.strip().lower()
        if s.startswith(".end") and not s.startswith((".ends", ".endc", ".endl", ".endif")):
            return text
    return text.rstrip("\n") + "\n.end\n"


def run_netlist(text: str, analysis: str | list[str] | None = None, *, timeout: float = 120.0,
                ascii: bool = False, include_files: dict[str, str] | None = None,
                cwd_files: dict[str, bytes] | None = None) -> NgspiceResult:
    """Run a complete SPICE netlist (first line = title) through ngspice in batch mode.

    `analysis`: optional analysis card(s) replacing those in the netlist.
    `ascii`: ask ngspice for an ASCII raw file (default binary; both are parsed).
    `include_files` / `cwd_files`: extra files written next to the netlist (for .include/.lib).
    """
    t0 = time.perf_counter()
    if analysis:
        text = replace_analyses(text, analysis)
    text = _ensure_end(text)
    exe = find_ngspice()
    if not exe:
        return NgspiceResult(ok=False, error="ngspice not found on PATH (install ngspice or set "
                             "BOARDSIM_NGSPICE)", netlist=text)
    version = _version_of(exe)
    with tempfile.TemporaryDirectory(prefix="boardsim_spice_") as td:
        for name, content in (include_files or {}).items():
            with open(os.path.join(td, name), "w") as f:
                f.write(content)
        for name, content in (cwd_files or {}).items():
            with open(os.path.join(td, name), "wb") as f:
                f.write(content)
        cir = os.path.join(td, "circuit.cir")
        rawp = os.path.join(td, "out.raw")
        with open(cir, "w") as f:
            f.write(text)
        env = dict(os.environ)
        env.pop("SPICE_ASCIIRAWFILE", None)
        if ascii:
            env["SPICE_ASCIIRAWFILE"] = "1"
        try:
            proc = subprocess.run([exe, "-b", "-r", rawp, cir], cwd=td, capture_output=True,
                                  text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL,
                                  errors="replace")
        except subprocess.TimeoutExpired as e:
            return NgspiceResult(ok=False, error=f"ngspice timed out after {timeout:g} s",
                                 stdout=(e.stdout or "") if isinstance(e.stdout, str) else "",
                                 version=version, runtime_s=time.perf_counter() - t0,
                                 netlist=text)
        except OSError as e:
            return NgspiceResult(ok=False, error=f"could not start ngspice: {e}", version=version,
                                 netlist=text)
        raw = None
        raw_err = ""
        if os.path.exists(rawp) and os.path.getsize(rawp) > 0:
            try:
                with open(rawp, "rb") as f:
                    raw = parse_raw(f.read())
            except Exception as e:  # pragma: no cover - corrupt raw
                raw_err = f"could not parse raw file: {e}"
    msgs = [l.strip() for l in (proc.stdout + "\n" + proc.stderr).splitlines() if l.strip()]
    problems = [m for m in msgs if _FATAL_PATTERNS.search(m) and not _BENIGN.search(m)]
    warnings = [m for m in msgs if m.lower().startswith("warning")]
    ok = proc.returncode == 0 and raw is not None and len(raw.plots) > 0 and not raw_err
    error = ""
    if not ok:
        error = raw_err or "; ".join(problems[:5]) or (
            f"ngspice exit code {proc.returncode}" if proc.returncode else "ngspice produced no output")
    elif problems:
        # numbers exist, but ngspice complained: keep them, flag it
        warnings = problems + warnings
    return NgspiceResult(ok=ok, raw=raw, stdout=proc.stdout, stderr=proc.stderr,
                         returncode=proc.returncode, error=error, warnings=warnings,
                         version=version, runtime_s=time.perf_counter() - t0, netlist=text)
