"""Compare our ngspice runner against other simulators' published reference outputs.

Supported gold formats:
  * ngspice regression suite ``.out`` files (stdout of ``ngspice -b``; the ``Index ...``
    tables written by ``.print``)
  * Xyce regression suite ``.prn`` files (``Index TIME V(1) ...`` + "End of Xyce" line)

The circuit is run through :func:`boardsim.spice.runner.run_netlist` (raw-file path, so the
raw parser is exercised too), every gold column is re-evaluated from our raw vectors
(``v(a)``, ``v(a,b)``, ``i(vx)``, ``vx#branch``, ``vdb()``, ``vm()``, ``vp()``, ``db()``,
``ph()``, ``mag()``, ``{expression}``) and interpolated onto the gold sweep / time points.

Error metric per column: max |ours - gold| / full_scale, full_scale = max(ptp(gold), max|gold|)
(absolute floor 1e-9).  Phase columns compare the wrapped angle difference / pi.
"""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field

import numpy as np

from .raw import RawPlot
from .runner import run_netlist

# ------------------------------------------------------------------ gold parsers


@dataclass
class GoldTable:
    kind: str                                   # "tran" | "ac" | "dc"
    scale_name: str | None
    scale: np.ndarray | None
    cols: dict[str, np.ndarray] = field(default_factory=dict)


def _kind_of_scale(name: str) -> str:
    n = name.lower()
    if n == "time":
        return "tran"
    if n == "frequency":
        return "ac"
    return "dc"


def parse_ngspice_out(text: str) -> dict[str, GoldTable]:
    """Index tables of an ngspice batch stdout, merged per analysis kind."""
    tables: dict[str, dict] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("Index") and len(line.split()) >= 3:
            heads = line.split()[1:]
            kind = _kind_of_scale(heads[0])
            t = tables.setdefault(kind, {"scale_name": heads[0], "scale": {}, "cols": {}})
            i += 1
            while i < len(lines) and lines[i].startswith("-"):
                i += 1
            while i < len(lines):
                vals = _row_values(lines[i])
                if vals is None:
                    break
                idx, vals = vals
                if len(vals) >= len(heads):
                    t["scale"][idx] = vals[0]
                    for h, v in zip(heads[1:], vals[1:len(heads)]):
                        t["cols"].setdefault(h, {})[idx] = v
                i += 1
            continue
        i += 1
    out: dict[str, GoldTable] = {}
    for kind, t in tables.items():
        idxs = sorted(t["scale"])
        if not idxs:
            continue
        scale = np.real(np.array([t["scale"][k] for k in idxs]))
        cols = {}
        for h, d in t["cols"].items():
            if all(k in d for k in idxs):
                cols[h] = np.array([d[k] for k in idxs])
                if np.iscomplexobj(cols[h]) and not np.any(cols[h].imag):
                    cols[h] = cols[h].real
        out[kind] = GoldTable(kind, t["scale_name"], scale, cols)
    return out


def _row_values(line: str):
    """'12  1.0e3,  0.0  4.9e-1, -1.5e-2' -> (12, [1000.0, (0.49-0.015j)]); None if not a row."""
    parts = line.split()
    if not parts or not parts[0].isdigit():
        return None
    try:
        idx = int(parts[0])
        vals: list = []
        k = 1
        while k < len(parts):
            p = parts[k]
            if p.endswith(",") and k + 1 < len(parts):
                vals.append(complex(float(p[:-1]), float(parts[k + 1])))
                k += 2
            else:
                vals.append(float(p))
                k += 1
    except ValueError:
        return None
    vals = [v.real if isinstance(v, complex) and v.imag == 0 and i == 0 else v
            for i, v in enumerate(vals)]
    return idx, vals


def parse_xyce_prn(text: str, kind: str) -> GoldTable | None:
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines or not lines[0].startswith("Index"):
        return None
    heads = _split_prn_header(lines[0])[1:]
    rows = []
    for l in lines[1:]:
        if l.startswith("End"):
            break
        parts = l.split()
        try:
            rows.append([float(p) for p in parts[1:1 + len(heads)]])
        except ValueError:
            return None
    if not rows:
        return None
    arr = np.array(rows)
    cols = {h: arr[:, j] for j, h in enumerate(heads)}
    if kind in ("tran", "ac"):
        sname = heads[0]
        return GoldTable(kind, sname, cols.pop(sname), cols)
    return GoldTable(kind, None, None, cols)


def _split_prn_header(line: str) -> list[str]:
    """Split a header on whitespace but keep {expressions with spaces} together."""
    out, buf, depth = [], "", 0
    for ch in line:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch.isspace() and depth == 0:
            if buf:
                out.append(buf)
                buf = ""
        else:
            buf += ch
    if buf:
        out.append(buf)
    return out


# ------------------------------------------------------------------ vector evaluation

_FUNCS = {"abs": np.abs, "sqrt": np.sqrt, "exp": np.exp, "log": np.log, "ln": np.log,
          "log10": np.log10, "sin": np.sin, "cos": np.cos, "tan": np.tan, "atan": np.arctan,
          "pow": np.power, "min": np.minimum, "max": np.maximum}


class _Missing(Exception):
    pass


def _vec(plot: RawPlot, name: str) -> np.ndarray:
    n = name.lower()
    for cand in (n, n.replace(":", ".")):
        if cand in plot:
            return plot[cand]
    raise _Missing(name)


def _node_v(plot: RawPlot, node: str) -> np.ndarray:
    node = node.strip().lower().replace(":", ".")
    if node in ("0", "gnd", "gnd!"):
        return np.zeros(len(plot))
    return _vec(plot, f"v({node})")


def _branch_i(plot: RawPlot, dev: str) -> np.ndarray:
    dev = dev.strip().lower().replace(":", ".")
    for cand in (f"i({dev})", f"{dev}#branch", f"@{dev}[i]", f"i(v.{dev})"):
        if cand in plot:
            return plot[cand]
    raise _Missing(f"i({dev})")


def _basic(plot: RawPlot, fn: str, args: str) -> np.ndarray:
    fn = fn.lower()
    if fn.startswith("v") and fn in ("v", "vr", "vi", "vm", "vdb", "vp"):
        parts = [a for a in args.split(",")]
        val = _node_v(plot, parts[0])
        if len(parts) > 1:
            val = val - _node_v(plot, parts[1])
        return _post(fn[1:], val)
    if fn in ("i", "ir", "ii", "im", "idb", "ip"):
        return _post(fn[1:], _branch_i(plot, args))
    raise _Missing(fn)


def _post(suffix: str, val: np.ndarray) -> np.ndarray:
    return {"": val, "r": np.real(val), "i": np.imag(val), "m": np.abs(val),
            "db": 20 * np.log10(np.maximum(np.abs(val), 1e-300)),
            "p": np.angle(val)}[suffix]


_ATOM = re.compile(r"\b(v|vr|vi|vm|vdb|vp|i|ir|ii|im|idb|ip)\(([^()]*)\)", re.IGNORECASE)


def eval_column(plot: RawPlot, expr: str) -> np.ndarray:
    """Evaluate a .print column (ngspice or Xyce spelling) on our raw vectors."""
    e = expr.strip()
    if e.startswith("{") and e.endswith("}"):
        e = e[1:-1]
    if re.fullmatch(r"[\w.:]+#branch", e, re.IGNORECASE):
        return _branch_i(plot, e[:-7])
    if e.startswith("@"):
        return _vec(plot, e)
    env: dict = {}

    def sub(m):
        key = f"_a{len(env)}"
        env[key] = _basic(plot, m.group(1), m.group(2))
        return key

    e2 = _ATOM.sub(sub, e)
    # outer functions: db(), ph(), mag(), real(), imag()
    wrappers = {"db": lambda x: 20 * np.log10(np.maximum(np.abs(x), 1e-300)),
                "ph": np.angle, "mag": np.abs, "real": np.real, "imag": np.imag,
                "re": np.real, "im": np.imag}
    if re.search(r"[^\w\s.+\-*/()e,]", e2):
        raise _Missing(expr)
    names = set(re.findall(r"[A-Za-z_]\w*", e2)) - set(env) - set(_FUNCS) - set(wrappers)
    names -= {"e"}
    if names:
        raise _Missing(expr)
    e2 = e2.replace("^", "**")
    return eval(e2, {"__builtins__": {}}, {**env, **_FUNCS, **wrappers})  # noqa: S307


def _is_phase(expr: str) -> bool:
    return bool(re.match(r"\s*\{?\s*(ph|vp|ip|cph)\(", expr, re.IGNORECASE))


def column_error(gold: np.ndarray, ours: np.ndarray, phase: bool = False) -> float:
    gold = np.asarray(gold)
    ours = np.asarray(ours)
    if phase:
        d = np.abs((np.real(ours) - np.real(gold) + math.pi) % (2 * math.pi) - math.pi)
        return float(np.max(d) / math.pi)
    if np.iscomplexobj(gold):
        fs = max(float(np.max(np.abs(gold))), 1e-9)
    else:
        ours = np.real(ours)
        fs = max(float(np.ptp(gold)), float(np.max(np.abs(gold))), 1e-9)
    return float(np.max(np.abs(ours - gold)) / fs)


# ------------------------------------------------------------------ Xyce -> ngspice

_XYCE_UNSUPPORTED = [
    (r"^\s*\.step\b", ".step parameter sweeps (no ngspice equivalent in batch netlists)"),
    (r"^\s*\.(hb|mpde|sens|noise|lin|fft|four)\b", "analysis type not compared"),
    (r"^\s*\.(measure|meas)\b", ".measure output not in .prn"),
    (r"^\s*\.global_param\b", "Xyce .global_param"),
    (r"^\s*\.(sampling|embeddedsampling|pce|data)\b", "Xyce UQ / .data"),
    (r"^\s*y\w*\s", "Xyce Y-devices"),
    (r"^\s*\.dc\s+(dec|oct|list)\b", ".dc dec/oct/list form"),
    (r"\bfile\s*=", "file-based sources"),
    (r"^\s*\.include\b|^\s*\.inc\b|^\s*\.lib\b", "external include files (kept out of the subset)"),
    (r"^\s*\.ic\b|^\s*\.nodeset\b", ".ic/.nodeset differ between simulators"),
    (r"^\s*\.preprocess\b", "Xyce .preprocess"),
    (r"^\s*\.options\s+(device|timeint)\b.*\b(newexcess|maxord|method|newlte)\b", None),
]


def xyce_to_ngspice(text: str) -> tuple[str | None, str, str]:
    """Translate a (simple) Xyce netlist to ngspice. Returns (netlist|None, analysis, reason)."""
    lines = text.replace("\r\n", "\n").split("\n")
    # join continuation lines first
    joined: list[str] = []
    for l in lines:
        if l.startswith("+") and joined:
            joined[-1] += " " + l[1:]
        else:
            joined.append(l)
    out = [joined[0]]
    analysis = None
    for l in joined[1:]:
        s = l.strip()
        low = s.lower()
        if not s or s.startswith("*"):
            continue
        if ";" in s:
            s = s.split(";")[0]
            low = s.lower()
        for pat, why in _XYCE_UNSUPPORTED:
            if why and re.search(pat, s, re.IGNORECASE):
                return None, "", why
        if low.startswith((".options", ".option")):
            # keep only the circuit-temperature settings; solver options differ per simulator
            keep = re.findall(r"\b(temp|tnom)\s*=\s*([-+\w.]+)", s, flags=re.IGNORECASE)
            if keep:
                out.append(".options " + " ".join(f"{k}={v}" for k, v in keep))
            continue
        if low.startswith((".print", ".op", ".result", ".save")):
            continue
        if low.startswith(".tran"):
            parts = s.split()
            nums = [p for p in parts[1:] if not p.lower().startswith(("noop", "uic", "schedule"))]
            tstep = _spice_num(nums[0]) if nums else 0.0
            tstop = _spice_num(nums[1])
            tstart = _spice_num(nums[2]) if len(nums) > 2 else 0.0
            if tstep <= 0 or tstep > tstop / 50:
                tstep = tstop / 1000
            tmax = min(tstep, (tstop - tstart) / 500)
            s = f".tran {tstep:g} {tstop:g} {tstart:g} {tmax:g}" + (
                " uic" if "uic" in low else "")
            analysis = "tran"
        elif low.startswith(".dc"):
            s = re.sub(r"^\.dc\s+lin\s+", ".dc ", s, flags=re.IGNORECASE)
            analysis = "dc"
        elif low.startswith(".ac"):
            analysis = "ac"
        elif low.startswith(".end") and not low.startswith(".ends"):
            continue
        # Xyce subcircuit node separators / params syntax
        s = re.sub(r"\bparams:\s*", "", s, flags=re.IGNORECASE)
        # Xyce reads "1A" as one ampere; SPICE reads the suffix A as atto (1e-18)
        s = re.sub(r"(?<![\w.])(\d+\.?\d*(?:[eE][+-]?\d+)?)A(?![\w])", r"\1", s, flags=re.IGNORECASE)
        out.append(s)
    if analysis is None:
        return None, "", "no .tran/.dc analysis"
    out.append(".end")
    return "\n".join(out), analysis, ""


def _spice_num(s: str) -> float:
    from .models import parse_value
    v = parse_value(s)
    if v is None:
        raise ValueError(s)
    return v


# ------------------------------------------------------------------ running a case


@dataclass
class CaseResult:
    name: str
    suite: str
    status: str                                 # "pass" | "fail" | "excluded" | "error"
    max_error: float | None = None
    tolerance: float | None = None
    columns: dict[str, float] = field(default_factory=dict)
    skipped_columns: list[str] = field(default_factory=list)
    reason: str = ""
    analyses: list[str] = field(default_factory=list)


DEFAULT_TOL = {"ngspice": {"dc": 2e-3, "ac": 2e-3, "tran": 2e-2},
               "xyce": {"dc": 5e-3, "ac": 5e-3, "tran": 2e-2}}


def _compare(name, suite, gold: dict[str, GoldTable], res, tol) -> CaseResult:
    cr = CaseResult(name, suite, "pass")
    worst = 0.0
    tmax = 0.0
    for kind, g in gold.items():
        plot = res.raw.plot({"tran": "transient", "ac": "ac analysis", "dc": "dc transfer"}[kind])
        if plot is None:
            cr.skipped_columns += [f"{kind}:{c}" for c in g.cols]
            continue
        cr.analyses.append(kind)
        for col, gv in g.cols.items():
            try:
                ov = np.asarray(eval_column(plot, col))
            except (_Missing, SyntaxError, NameError, TypeError, ZeroDivisionError, KeyError):
                cr.skipped_columns.append(f"{kind}:{col}")
                continue
            if ov.ndim == 0:
                ov = np.full(len(plot), ov)
            if kind == "tran":
                x = np.real(plot.scale)
                ov = np.interp(g.scale, x, np.real(ov))
            elif kind == "ac":
                if len(ov) != len(gv):
                    x = np.real(plot.scale)
                    ov = (np.interp(g.scale, x, np.real(ov)) +
                          1j * np.interp(g.scale, x, np.imag(ov)))
                if not np.iscomplexobj(gv):
                    ov = np.real(ov)
            else:
                if len(ov) != len(gv):
                    cr.skipped_columns.append(f"{kind}:{col} (sweep length {len(ov)} vs {len(gv)})")
                    continue
                ov = np.real(ov)
            err = column_error(gv, ov, phase=_is_phase(col))
            cr.columns[f"{kind}:{col}"] = err
            worst = max(worst, err / tol[kind])
            tmax = max(tmax, tol[kind])
    if not cr.columns:
        cr.status = "excluded"
        cr.reason = "no comparable columns (" + ", ".join(cr.skipped_columns[:4]) + ")"
        return cr
    cr.max_error = max(cr.columns.values())
    cr.tolerance = tmax
    cr.status = "pass" if worst <= 1.0 else "fail"
    return cr


def run_ngspice_case(cir_path: str, out_path: str, tol: dict | None = None,
                     timeout: float = 120) -> CaseResult:
    name = os.path.relpath(cir_path, os.path.dirname(os.path.dirname(cir_path)))
    tol = tol or DEFAULT_TOL["ngspice"]
    text = open(cir_path, errors="replace").read()
    gold = parse_ngspice_out(open(out_path, errors="replace").read())
    if re.search(r"^\s*\.control", text, re.IGNORECASE | re.MULTILINE):
        return CaseResult(name, "ngspice", "excluded", reason="uses .control scripting")
    if not gold:
        return CaseResult(name, "ngspice", "excluded", reason="no .print tables in gold output")
    ats = sorted({m.lower() for t in gold.values() for c in t.cols
                  for m in re.findall(r"@[\w.]+\[\w+\]", c)})
    if ats:
        text = re.sub(r"(?im)^\.end\s*$", f".save all {' '.join(ats)}\n.end", text)
    res = run_netlist(text, timeout=timeout, include_files=None,
                      cwd_files=_siblings(cir_path))
    if not res.ok:
        return CaseResult(name, "ngspice", "error", reason=res.error[:200])
    return _compare(name, "ngspice", gold, res, tol)


def run_xyce_case(cir_path: str, prn_path: str, tol: dict | None = None,
                  timeout: float = 120) -> CaseResult:
    name = os.path.basename(cir_path)
    tol = tol or DEFAULT_TOL["xyce"]
    text = open(cir_path, errors="replace").read()
    net, kind, why = xyce_to_ngspice(text)
    if net is None:
        return CaseResult(name, "xyce", "excluded", reason=why)
    gold = parse_xyce_prn(open(prn_path, errors="replace").read(), kind)
    if gold is None:
        return CaseResult(name, "xyce", "excluded", reason="unreadable .prn")
    res = run_netlist(net, timeout=timeout)
    if not res.ok:
        return CaseResult(name, "xyce", "error", reason=res.error[:200])
    return _compare(name, "xyce", {kind: gold}, res, tol)


def _siblings(cir_path: str) -> dict[str, bytes]:
    """Small files next to a netlist (models / includes it may reference)."""
    d = os.path.dirname(cir_path)
    out = {}
    for f in os.listdir(d):
        p = os.path.join(d, f)
        if os.path.isfile(p) and os.path.getsize(p) < 2_000_000 and not f.endswith((".out", ".prn")):
            with open(p, "rb") as fh:
                out[f] = fh.read()
    return out
