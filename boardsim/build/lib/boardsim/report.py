"""Human- and LLM-sized summaries of SimResults (shared by the CLI and the MCP server).

`key_numbers(result)` picks the few numbers a designer needs from each simulation's `data`
(never the big maps / netlists). `summarize(result)` is JSON-safe and compact.
"""
from __future__ import annotations

from typing import Any

from .model import SimResult, to_dict

_SEV_RANK = {"error": 0, "warning": 1, "info": 2}


def _top(d: dict[str, Any], key, n: int, reverse: bool = True) -> list[tuple[str, Any]]:
    return sorted(d.items(), key=lambda kv: key(kv[1]), reverse=reverse)[:n]


def key_numbers(res: SimResult, n: int = 8) -> dict[str, Any]:
    d = res.data or {}
    if d.get("skipped"):
        return {"skipped": d.get("reason", True)}
    s = res.sim
    out: dict[str, Any] = {}
    if s == "power":
        out["totals"] = d.get("totals")
        diss = d.get("dissipation_w") or {}
        out["top_dissipators_w"] = {k: round(v, 4) for k, v in _top(diss, lambda v: v, n)}
        out["undetermined"] = d.get("undetermined")
    elif s == "circuit":
        out["totals"] = d.get("totals")
        diss = d.get("dissipation_w") or {}
        out["top_dissipators_w"] = {k: round(v, 4) for k, v in _top(diss, lambda v: v, n)}
        nv = d.get("net_voltages_v") or {}
        if isinstance(nv, dict):
            out["net_voltages_v"] = {k: round(float(v), 4) for k, v in list(nv.items())[:40]
                                     if isinstance(v, (int, float))}
        out["unmodelled"] = [u.get("ref") for u in d.get("unmodelled") or []]
    elif s == "heat":
        comps = d.get("components") or {}
        out["board_max_c"] = d.get("board_max_c")
        out["hottest_parts"] = {k: {"tj_c": v["tj_c"], "power_w": v["power_w"],
                                    "margin_to_tj_max_c": v.get("margin_c")}
                                for k, v in _top(comps, lambda v: v["tj_c"], n)}
        out["layers"] = d.get("layers")
        out["energy_balance"] = d.get("energy_balance")
    elif s == "copper":
        out["total_loss_w"] = d.get("total_loss_w")
        nets = d.get("nets") or {}
        out["nets"] = {k: {"ir_drop_v": v.get("ir_drop_v"), "ir_drop_frac": v.get("ir_drop_frac"),
                           "loss_w": v.get("loss_w"), "load_current_a": v.get("load_current_a")}
                       for k, v in _top(nets, lambda v: abs(v.get("ir_drop_v") or 0), n)}
        out["most_utilised_tracks"] = [
            {k: t.get(k) for k in ("net", "layer", "current_a", "rating_a", "utilisation",
                                   "temp_rise_c")} for t in (d.get("tracks") or [])[:5]]
        out["most_utilised_vias"] = [
            {k: v.get(k) for k in ("net", "at", "current_a", "rating_a", "utilisation")}
            for v in (d.get("vias") or [])[:5]]
    elif s == "firmware":
        for k in ("mcu", "family", "uart_lines", "printed_voltages", "voltage_checks", "fault",
                  "adc_raw", "platform_approximate"):
            if k in d:
                out[k] = d[k]
    elif s == "case":
        for k in ("q_w", "internal_air_c", "internal_air_rise_c", "board_surface_c",
                  "wall_inner_max_c", "wall_outer_max_c", "material", "softening_limit_c",
                  "margin_to_softening_c", "converged"):
            if k in d:
                out[k] = d[k]
    elif s == "overall":
        for k in ("iterations", "converged", "total_dissipation_w", "copper_loss_w",
                  "effective_ambient_c", "hottest_part", "sims_run", "sims_skipped", "sims_failed",
                  "notes", "iteration_history"):
            if k in d:
                out[k] = d[k]
    return out


def summarize(res: SimResult, max_findings: int = 15, include_assumptions: bool = True) -> dict:
    fs = sorted(res.findings, key=lambda f: _SEV_RANK[f.severity])
    counts = {sev: sum(f.severity == sev for f in res.findings) for sev in _SEV_RANK}
    out: dict[str, Any] = {
        "sim": res.sim, "ok": res.ok, "summary": res.summary,
        "finding_counts": counts,
        "findings": [to_dict(f) for f in fs[:max_findings]],
        "findings_truncated": max(0, len(fs) - max_findings),
        "key_numbers": key_numbers(res),
        "uncertainty": res.uncertainty,
        "runtime_s": round(res.runtime_s, 3),
        "engine": res.engine,
    }
    if include_assumptions:
        out["assumptions"] = res.assumptions
    return out


# --------------------------------------------------------------------------- text table

def format_table(results: dict[str, SimResult], max_findings: int = 12) -> str:
    lines: list[str] = []
    w = 10
    lines.append(f"{'sim':<{w}}{'status':<8}{'time':>7}  summary")
    lines.append("-" * 78)
    for name, r in results.items():
        skipped = (r.data or {}).get("skipped")
        status = "skip" if skipped else ("ok" if r.ok else "FAIL")
        lines.append(f"{name:<{w}}{status:<8}{r.runtime_s:>6.1f}s  {r.summary}")
    ov = results.get("overall")
    if ov is not None:
        d = ov.data
        lines.append("")
        lines.append(f"Total dissipation {d.get('total_dissipation_w', 0):.3f} W"
                     + (f" (+{d['copper_loss_w']:.3f} W copper)" if d.get("copper_loss_w") else "")
                     + f", effective ambient {d.get('effective_ambient_c', 0):.1f} degC, "
                     f"{d.get('iterations')} thermal pass(es), "
                     f"{'converged' if d.get('converged') else 'NOT converged'}.")
        for n in d.get("notes") or []:
            lines.append(f"  note: {n}")
    ht = results.get("heat")
    if ht is not None and ht.data.get("components"):
        lines.append("")
        lines.append("Hottest parts            power W   Tj degC   margin")
        for ref, c in _top(ht.data["components"], lambda v: v["tj_c"], 6):
            m = c.get("margin_c")
            lines.append(f"  {ref:<20}{c['power_w']:>9.3f}{c['tj_c']:>10.1f}"
                         + (f"{m:>9.1f}" if m is not None else "      n/a"))
    pw = results.get("circuit") or results.get("power")
    if pw is not None and pw.data.get("dissipation_w"):
        lines.append("")
        lines.append(f"Largest losses ({pw.sim})")
        for ref, p in _top(pw.data["dissipation_w"], lambda v: v, 5):
            if p > 0:
                lines.append(f"  {ref:<20}{p:>9.3f} W")
    if ov is not None and ov.findings:
        lines.append("")
        lines.append("Findings (worst first)")
        for f in ov.findings[:max_findings]:
            lines.append(f"  {f.severity.upper():<8}{f.where}: {f.message}")
        extra = len(ov.findings) - max_findings
        if extra > 0:
            lines.append(f"  ... {extra} more in the JSON output")
    if ov is not None and ov.uncertainty:
        lines.append("")
        lines.append("Uncertainty: " + ov.uncertainty)
    return "\n".join(lines)
