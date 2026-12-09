"""Coupled run: all six simulations, fed into each other (docs/DESIGN.md "Coupling order").

    run_all(board, load, options=None) -> dict[str, SimResult]

Order: Power estimate -> Circuit (refines dissipation and net voltages) -> Heat; temperatures
go back into Circuit/Power (Rds(on) rises with temperature) until the largest component
temperature change is < ``tol_c`` (default 1 degC) or ``max_iter`` (default 10) is reached ->
Copper (with Heat's temperature map; its loss map is fed into a final Heat pass) -> Firmware
(net voltages from Circuit) -> Case (internal air temperature; Heat is then re-run with that
ambient).

Inputs are never mutated (the LoadCase is deep-copied). A failing simulation is recorded as an
``ok=False`` result and the run continues. The returned dict also holds ``"overall"``.

Options (all optional)::

    {"sims": ["power", "heat"],       # subset to run (upstream estimators are added if needed)
     "max_iter": 10, "tol_c": 1.0,
     "heat": {"cell_mm": 1.0}, "copper": {...}, ...}   # per-sim options, by sim name
"""
from __future__ import annotations

import copy
import time
import traceback
from typing import Any, Callable

from .model import Board, Finding, LoadCase, SimResult

ALL_SIMS = ("power", "circuit", "heat", "copper", "firmware", "case")
_SEV_RANK = {"error": 0, "warning": 1, "info": 2}


# --------------------------------------------------------------------------- helpers

def _sim_funcs() -> dict[str, Callable]:
    """Imported lazily so one broken module cannot stop the others from loading."""
    from .sims import case, circuit, copper, firmware, heat, power
    return {"power": power.run, "circuit": circuit.run, "heat": heat.run,
            "copper": copper.run, "firmware": firmware.run, "case": case.run}


def _failed(sim: str, exc: BaseException, t0: float) -> SimResult:
    tb = traceback.format_exc(limit=6)
    return SimResult(sim=sim, ok=False, summary=f"{sim} crashed: {type(exc).__name__}: {exc}",
                     findings=[Finding("error", sim, f"simulation crashed: {exc}")],
                     data={"traceback": tb}, uncertainty="n/a (no result)",
                     runtime_s=time.perf_counter() - t0)


def _skipped(sim: str, why: str) -> SimResult:
    return SimResult(sim=sim, ok=True, summary=f"{sim} skipped: {why}",
                     findings=[Finding("info", sim, f"skipped: {why}")],
                     data={"skipped": True, "reason": why}, uncertainty="n/a")


def _max_dt(new: dict[str, float], old: dict[str, float], default: float) -> float:
    if not new:
        return 0.0
    return max(abs(t - old.get(ref, default)) for ref, t in new.items())


class _Ctx:
    def __init__(self, board: Board, load: LoadCase, options: dict | None):
        self.board = board
        self.user_load = load
        self.work = copy.deepcopy(load)                  # never touch the caller's LoadCase
        self.options = dict(options or {})
        self.funcs = _sim_funcs()
        self.results: dict[str, SimResult] = {}
        self.skipped: dict[str, str] = {}
        self.notes: list[str] = []
        self.user_diss = dict(load.dissipation_w)        # user-supplied values stay fixed
        self.passes: dict[str, int] = {}

    def sim_opts(self, name: str, **extra) -> dict:
        o = self.options.get(name)
        o = dict(o) if isinstance(o, dict) else {}
        for k, v in extra.items():
            o.setdefault(k, v)
        return o

    def call(self, name: str, work: LoadCase | None = None, **extra) -> SimResult:
        t0 = time.perf_counter()
        try:
            res = self.funcs[name](self.board, work or self.work, self.sim_opts(name, **extra))
            if not isinstance(res, SimResult):
                raise TypeError(f"{name}.run returned {type(res).__name__}, not SimResult")
        except Exception as e:                           # noqa: BLE001 - must never crash the run
            res = _failed(name, e, t0)
        self.passes[name] = self.passes.get(name, 0) + 1
        return res


# --------------------------------------------------------------------------- electrical

def _electrical(ctx: _Ctx, want_circuit: bool) -> tuple[dict[str, float], str]:
    """Update work.dissipation_w / net_voltages_v from Power (+ Circuit). Returns (diss, source)."""
    w = ctx.work
    diss: dict[str, float] = {}
    source = "none"
    # Power treats net_voltages_v as known rails, so give it only the user's own values,
    # not the node voltages Circuit solved on an earlier pass.
    pw_load = copy.copy(w)
    pw_load.net_voltages_v = dict(ctx.user_load.net_voltages_v)
    pw = ctx.call("power", work=pw_load)
    ctx.results["power"] = pw
    if pw.data.get("dissipation_w"):
        diss.update(pw.data["dissipation_w"])
        source = "power"
    if want_circuit:
        if "circuit" in ctx.skipped:
            pass
        elif not w.supplies:
            ctx.skipped["circuit"] = "load case has no supplies, so there is nothing to simulate"
        else:
            cr = ctx.call("circuit", include_netlist=False)
            if cr.data.get("dissipation_w") is None and cr.data.get("net_voltages_v") is None:
                ctx.skipped["circuit"] = f"not simulated: {cr.summary}"
                if "traceback" in cr.data:               # a crash is recorded, not just skipped
                    ctx.results["circuit"] = cr
                    del ctx.skipped["circuit"]
                else:
                    ctx.results.pop("circuit", None)
            else:
                ctx.results["circuit"] = cr
                diss.update(cr.data.get("dissipation_w") or {})
                nv = cr.data.get("net_voltages_v") or {}
                w.net_voltages_v.update({k: float(v) for k, v in nv.items()})
                source = "circuit"
    diss.update(ctx.user_diss)
    w.dissipation_w = diss
    return diss, source


def _thermal_loop(ctx: _Ctx, want_circuit: bool, tol_c: float, max_iter: int,
                  history: list[dict], loss_map: dict | None = None) -> tuple[bool, int]:
    """Electrical <-> Heat fixed-point iteration. Returns (converged, iterations)."""
    w = ctx.work
    prev_diss: dict[str, float] | None = None
    converged = False
    it = 0
    for it in range(1, max_iter + 1):
        diss, source = _electrical(ctx, want_circuit)
        unchanged = (prev_diss is not None and
                     max((abs(diss.get(k, 0.0) - prev_diss.get(k, 0.0))
                          for k in set(diss) | set(prev_diss)), default=0.0) < 1e-6)
        if unchanged and "heat" in ctx.results:
            history.append({"iteration": it, "max_dt_c": 0.0,
                            "total_dissipation_w": sum(diss.values()), "source": source})
            converged = True
            break
        prev_diss = dict(diss)
        extra = {"loss_map": loss_map} if loss_map else {}
        ht = ctx.call("heat", **extra)
        ctx.results["heat"] = ht
        comps = ht.data.get("components")
        if not comps:                                    # heat failed: nothing to iterate on
            history.append({"iteration": it, "max_dt_c": None,
                            "total_dissipation_w": sum(diss.values()), "source": source})
            return False, it
        temps = {r: float(c["tj_c"]) for r, c in comps.items() if c.get("tj_c") is not None}
        dt = _max_dt(temps, w.temperatures_c, w.ambient_c)
        w.temperatures_c.update(temps)
        history.append({"iteration": it, "max_dt_c": dt, "total_dissipation_w": sum(diss.values()),
                        "source": source})
        if dt < tol_c:
            converged = True
            break
    return converged, it


# --------------------------------------------------------------------------- main

def run_all(board: Board, load: LoadCase, options: dict | None = None) -> dict[str, SimResult]:
    t_start = time.perf_counter()
    ctx = _Ctx(board, load, options)
    w = ctx.work
    opts = ctx.options
    max_iter = int(opts.get("max_iter", 10))
    tol_c = float(opts.get("tol_c", 1.0))

    requested = opts.get("sims")
    explicit = requested is not None
    sel = list(ALL_SIMS) if not explicit else [s for s in ALL_SIMS if s in set(requested)]
    unknown = sorted(set(requested or []) - set(ALL_SIMS))
    if unknown:
        ctx.notes.append(f"unknown simulation name(s) ignored: {', '.join(unknown)}")
    if "firmware" in sel and w.firmware is None:
        ctx.skipped["firmware"] = "no firmware in the load case"
    if "case" in sel and w.enclosure is None:
        ctx.skipped["case"] = "no enclosure in the load case (board sees the room ambient)"
    sel = [s for s in sel if s not in ctx.skipped]
    added: list[str] = []
    if explicit:
        # upstream estimators that the selected sims depend on
        if {"heat", "case"} & set(sel) and "power" not in sel:
            sel.append("power"); added.append("power")
        if "firmware" in sel and "circuit" not in sel:
            sel.append("circuit"); added.append("circuit")
        if added:
            ctx.notes.append(f"also ran {', '.join(added)} (inputs of the selected simulations)")

    want_circuit = "circuit" in sel
    want_power = "power" in sel
    want_heat = "heat" in sel
    history: list[dict] = []
    converged = True
    iterations = 0
    ambient0 = w.ambient_c

    # ---- 1-3: electrical <-> heat
    if want_heat:
        converged, iterations = _thermal_loop(ctx, want_circuit, tol_c, max_iter, history)
        if not converged:
            ctx.notes.append(f"Heat/electrical iteration did not reach {tol_c:g} degC in "
                             f"{iterations} iteration(s)")
    elif want_power or want_circuit:
        _electrical(ctx, want_circuit)
        iterations = 1
        history.append({"iteration": 1, "max_dt_c": None,
                        "total_dissipation_w": sum(w.dissipation_w.values()),
                        "source": "circuit" if "circuit" in ctx.results else "power"})
    if "power" in ctx.results and not want_power:
        ctx.results.pop("power")                         # only ran as an input
    if "circuit" in ctx.results and not want_circuit:
        ctx.results.pop("circuit")

    # ---- 4: copper, with Heat's temperature map
    loss_map = None
    if "copper" in sel:
        extra: dict[str, Any] = {}
        ht = ctx.results.get("heat")
        if ht is not None and ht.data.get("maps"):
            m = ht.data["maps"]
            extra["temperature_map"] = {"origin_mm": m["origin_mm"], "cell_mm": m["cell_mm"],
                                        "layers": m["layers"]}
        cu = ctx.call("copper", **extra)
        ctx.results["copper"] = cu
        lm = cu.data.get("loss_map")
        if lm and float(lm.get("total_w", 0.0)) > 0:
            loss_map = lm

    # ---- 5: firmware
    if "firmware" in sel:
        for s in w.supplies:                              # no Circuit voltages: use the rails
            w.net_voltages_v.setdefault(s.net, s.voltage_v)
            w.net_voltages_v.setdefault(s.ground_net, 0.0)
        ctx.results["firmware"] = ctx.call("firmware")

    # ---- 6: case, then Heat again with the enclosure's internal air as ambient
    copper_loss = float(loss_map["total_w"]) if loss_map else 0.0
    effective_ambient = ambient0
    if "case" in sel:
        def case_power() -> float:
            return sum(w.dissipation_w.values()) + copper_loss
        extra = {} if "power_w" in ctx.sim_opts("case") else {"power_w": case_power()}
        cs = ctx.call("case", **extra)
        ctx.results["case"] = cs
        air = cs.data.get("internal_air_c")
        if air is not None and want_heat:
            effective_ambient = float(air)
            w.ambient_c = effective_ambient
            w.airflow_m_s = 0.0                           # air inside a box is not the room's
            conv2, it2 = _thermal_loop(ctx, want_circuit, tol_c, max_iter, history, loss_map)
            iterations += it2
            converged = converged and conv2
            loss_map = None                               # already included
            new_p = case_power()
            if "power_w" not in ctx.sim_opts("case") and abs(new_p - extra["power_w"]) > 0.01 * max(
                    extra["power_w"], 1e-9):
                ctx.results["case"] = ctx.call("case", power_w=new_p)   # Rds(on) drifted: refresh
                air2 = ctx.results["case"].data.get("internal_air_c")
                ctx.notes.append(f"case re-run once after Heat changed losses "
                                 f"({extra['power_w']:.3g} -> {new_p:.3g} W); internal air "
                                 f"{effective_ambient:.1f} -> {air2:.1f} degC")
            ctx.notes.append(
                f"Heat re-run with ambient = case internal air {effective_ambient:.1f} degC "
                "and still air (airflow 0) inside the enclosure")
        elif air is not None:
            effective_ambient = float(air)
    elif loss_map is not None and want_heat:
        # copper loss as heat sources on the final pass
        conv2, it2 = _thermal_loop(ctx, want_circuit, tol_c, max_iter, history, loss_map)
        iterations += it2
        converged = converged and conv2
        ctx.notes.append(f"Heat re-run with {copper_loss:.3g} W of copper (I^2R) loss as sources")
    ctx.results["overall"] = _overall(ctx, sel, history, iterations, converged, tol_c,
                                      effective_ambient, copper_loss, t_start)
    order = [s for s in ALL_SIMS if s in ctx.results] + ["overall"]
    return {k: ctx.results[k] for k in order}


# --------------------------------------------------------------------------- overall

def _overall(ctx: _Ctx, sel: list[str], history: list[dict], iterations: int, converged: bool,
             tol_c: float, effective_ambient: float, copper_loss: float,
             t_start: float) -> SimResult:
    res = {k: v for k, v in ctx.results.items() if k != "overall"}
    findings: list[Finding] = []
    for name, r in res.items():
        for f in r.findings:
            if f.severity == "info":
                continue
            findings.append(Finding(f.severity, f"[{name}] {f.where}", f.message, f.value,
                                    f.limit, f.unit))
        if not r.ok and not any(f.severity == "error" for f in r.findings):
            findings.append(Finding("error", f"[{name}]", r.summary))
    for name, why in ctx.skipped.items():
        findings.append(Finding("info", f"[{name}]", f"skipped: {why}"))
    findings.sort(key=lambda f: _SEV_RANK[f.severity])
    n_err = sum(f.severity == "error" for f in findings)
    n_warn = sum(f.severity == "warning" for f in findings)
    runtimes = {k: round(v.runtime_s, 3) for k, v in res.items()}
    failed = [k for k, v in res.items() if not v.ok]
    diss = ctx.work.dissipation_w
    hot = None
    ht = res.get("heat")
    if ht is not None and ht.data.get("components"):
        hot = max(ht.data["components"].items(), key=lambda kv: kv[1].get("tj_c", -1e9))
    data = {
        "sims_run": list(res),
        "sims_skipped": dict(ctx.skipped),
        "sims_failed": failed,
        "iterations": iterations,
        "converged": bool(converged),
        "tolerance_c": tol_c,
        "iteration_history": history,
        "total_dissipation_w": round(sum(diss.values()), 6),
        "copper_loss_w": round(copper_loss, 6),
        "effective_ambient_c": effective_ambient,
        "hottest_part": None if hot is None else {"ref": hot[0], "tj_c": hot[1]["tj_c"]},
        "temperatures_c": dict(ctx.work.temperatures_c),
        "dissipation_w": dict(diss),
        "net_voltages_v": dict(ctx.work.net_voltages_v),
        "sim_summaries": {k: v.summary for k, v in res.items()},
        "sim_ok": {k: v.ok for k, v in res.items()},
        "runtime_by_sim_s": runtimes,
        "passes_by_sim": dict(ctx.passes),
        "notes": list(ctx.notes),
        "error_count": n_err,
        "warning_count": n_warn,
    }
    parts = [f"{len(res)} simulation(s) run"]
    if ctx.skipped:
        parts.append(f"{len(ctx.skipped)} skipped ({', '.join(ctx.skipped)})")
    if failed:
        parts.append(f"FAILED: {', '.join(failed)}")
    if "heat" in res:
        parts.append(f"thermal iteration {'converged' if converged else 'NOT converged'} in "
                     f"{iterations} pass(es)")
    if hot:
        parts.append(f"hottest part {hot[0]} {hot[1]['tj_c']:.1f} degC")
    parts.append(f"{n_err} error(s), {n_warn} warning(s)")
    assumptions = ["Each simulation's own assumptions apply (see its result).",
                   "Coupling: Rds(on)(T) via Heat temperatures; copper I^2R loss added to Heat on "
                   "the final pass; Circuit voltages drive Firmware ADC inputs; Case internal air "
                   "becomes Heat's ambient."]
    unc = "; ".join(f"{k}: {v.uncertainty}" for k, v in res.items()
                    if v.uncertainty and v.uncertainty != "n/a")
    return SimResult(sim="overall", ok=(n_err == 0 and not failed),
                     summary="; ".join(parts) + ".", findings=findings, data=data,
                     assumptions=assumptions, uncertainty=unc,
                     engine={"boardsim.coupled": "1"},
                     runtime_s=time.perf_counter() - t_start)
