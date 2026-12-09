"""boardsim MCP server (stdio).

    python -m boardsim.mcp_server          # speaks MCP on stdin/stdout
    claude mcp add boardsim -- python -m boardsim.mcp_server

Needs the official MCP Python SDK (`pip install "boardsim[mcp]"`); works with mcp 1.x
(`FastMCP`) and 2.x (`MCPServer`). Tools return compact summaries, findings and key numbers,
never full temperature maps or netlists; write the full JSON with the CLI (`--out`) if needed.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from .cli import SIM_NAMES, example_load, load_board
from .model import Board, LoadCase, load_case_from_json, to_dict
from .report import summarize

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # pragma: no cover - mcp 1.x
    try:
        from mcp.server.fastmcp import FastMCP as _Server
    except ImportError as _e:  # pragma: no cover
        raise SystemExit('The MCP SDK is not installed. Run: pip install "boardsim[mcp]"') from _e

INSTRUCTIONS = """\
boardsim simulates a PCB design (KiCad .kicad_pcb or boardsim JSON) under a load case: power
budget, circuit (ngspice), copper current/IR drop, board heat, firmware (Renode) and
enclosure air temperature, coupled together. Results are screening estimates with stated
uncertainty (typically +/-10-25 %), not certification. Heat currently reads 10-18 % low on
JEDEC datasheet theta_JA checks. Part parameters come from KiCad fields: parts without
resistance/Rds(on)/theta_JA/current data are estimated or skipped, and each result lists what was
assumed. Workflow: import_board -> (write a LoadCase JSON; `example_load` gives a template) ->
simulate -> explain_result for method and limits. Always relay the uncertainty and the
assumptions to the user together with the numbers.
"""

_SIM_INFO: dict[str, dict[str, str]] = {
    "power": {
        "what": "Power budget: input power, per-part losses and rail currents, idle or full load.",
        "method": "Analytic per-part loss models (I^2R, Rds(on)(Tj), regulator efficiency/dropout, "
                  "Vf*I) from component params and the load case. No SPICE; milliseconds.",
        "accuracy": "Equals a hand calculation within 0.5 % and equals Circuit within 0.2 % per "
                    "part on the example board. Real boards: +/-10-20 % per part from "
                    "datasheet-typical parameters.",
        "needs": "Supplies + loads in the load case; component params (kind, resistance_ohm, "
                 "rds_on_ohm, efficiency, current_a/quiescent_a, ...).",
        "limits": "Voltage drops along rails ignored; one efficiency number per regulator; parts "
                  "without enough data count as 0 W (listed in data.undetermined).",
    },
    "circuit": {
        "what": "Node voltages, branch currents and part dissipation from the board's circuit.",
        "method": "Netlist built from board components, solved by ngspice (DC op, optional "
                  "dc/tran). Regulators are ideal behavioural sources; MOSFETs default to "
                  "Rds(on)(Tj) switches.",
        "accuracy": "Analytic circuits within 0.5 %; 42 of 49 ngspice-42 reference cases and "
                    "70-83 % of Xyce regression circuits reproduced. Model error dominates: "
                    "+/-10-20 % on losses with datasheet-typical values.",
        "needs": "At least one supply; pins/nets on components. Skipped if ngspice is missing "
                 "or the load case has no supplies.",
        "limits": "No ripple, loop dynamics, current limit, thermal shutdown. Parts that cannot "
                  "be modelled are listed in data.unmodelled and as a warning.",
    },
    "heat": {
        "what": "Temperature of every part and board region (junction, case, board maps).",
        "method": "Own layered finite-volume board model (copper coverage per layer, vias, "
                  "convection + radiation, package theta_JB/theta_JC) over the real copper.",
        "accuracy": "Analytic cases 1e-9..3 %; energy balance 1e-12. Against nine JEDEC "
                    "datasheet theta_JA rows it reads 10-18 % LOW on rise above ambient "
                    "(systematic; real parts may be ~15 % hotter). Quoted +/-25 % on junction "
                    "rise.",
        "needs": "Per-part power (from Power/Circuit), part positions, theta_JA/JC/JB when known "
                 "(otherwise theta_JB is guessed from theta_JA, +/-50 % on that rise).",
        "limits": "Still air by default; no shading by parts; no part-to-part radiation; no "
                  "enclosure effects (the Case simulation raises Heat's ambient).",
    },
    "copper": {
        "what": "Current in traces, pours and vias; IR drop; copper loss; IPC-2152 utilisation.",
        "method": "Own 2D resistive-mesh DC solver over the real copper with via barrels; "
                  "temperature-dependent resistivity; IPC-2152/2221 current ratings.",
        "accuracy": "Straight traces, parallel traces, via barrel and via arrays within 1 % of "
                    "hand calculation; corners/discs within 1 %; tilted traces up to +2.4 % "
                    "from grid staircasing. Via current ratings are rough.",
        "needs": "Supplies and loads with REF.PIN endpoints that match pads (net-name endpoints "
                 "spread current over all pads of the net).",
        "limits": "DC only; uniform copper thickness; pad shapes are bounding boxes; bad via "
                  "drills in source files may be treated as missing data.",
    },
    "firmware": {
        "what": "Runs the board's firmware in the Renode MCU emulator with ADC inputs set from "
                "the circuit's net voltages; checks UART output and voltage readings.",
        "method": "Renode (STM32G0/F0 have working ADC models) with ideal 12-bit ADC at the "
                  "chosen Vref; firmware built with arm-none-eabi-gcc when sources are given.",
        "accuracy": "ADC codes exact within 1 LSB for the ideal converter; reproduces Renode's "
                    "published F072 ADC values. No offset, gain, INL, noise or source impedance.",
        "needs": "load_case.firmware (elf or source_dir, mcu, adc_pins map). Skipped otherwise.",
        "limits": "STM32F4/nRF52840 run but have no ADC model; STM32G4 platform is approximate; "
                  "timing is instruction-count based.",
    },
    "case": {
        "what": "Air temperature inside the enclosure and wall temperatures vs material limits.",
        "method": "Lumped thermal network board -> internal air -> walls -> outside (natural "
                  "convection + radiation, vents), with a material database.",
        "accuracy": "Textbook examples within 1 %; sealed-cabinet curves -10 % to +5 % "
                    "(+30 % if the board lies flat); wall heat flux -8 % to +19 %. No measured "
                    "data for small 3D-printed boxes. Material limits are typical values: check "
                    "your filament's datasheet.",
        "needs": "load_case.enclosure (inner size, wall, material, vents). Skipped otherwise.",
        "limits": "Single well-mixed air node (cavity alt-model reported as a spread); no "
                  "airflow inside the box beyond vents.",
    },
}

# last coupled run per server session, so explain_result can drill down
_LAST: dict[str, Any] = {"results": None, "board": None}
_BOARD_CACHE: dict[tuple[str, float], Board] = {}


def _board(path: str) -> Board:
    p = Path(path).expanduser()
    key = (str(p.resolve()), p.stat().st_mtime if p.exists() else 0.0)
    if key not in _BOARD_CACHE:
        _BOARD_CACHE[key] = load_board(p)
    return _BOARD_CACHE[key]


def _load(load_case_json: str | dict) -> LoadCase:
    if isinstance(load_case_json, dict):
        load_case_json = json.dumps(load_case_json)
    return load_case_from_json(load_case_json)


def _board_summary(b: Board) -> dict:
    from collections import Counter
    kinds = Counter(c.params.get("kind", "other") for c in b.components)
    xs = [p[0] for p in b.outline] or [0]
    ys = [p[1] for p in b.outline] or [0]
    conns = {c.ref: {"value": c.value, "pins": {pin: net for pin, net in c.pins.items() if net}}
             for c in b.components if c.params.get("kind") == "connector"}
    lacking = sorted(c.ref for c in b.components
                     if c.params.get("kind") in ("mosfet", "regulator_linear", "regulator_buck",
                                                 "ic", "mcu")
                     and not any(k in c.params for k in ("theta_ja_c_w", "power_w", "current_a",
                                                         "quiescent_a", "efficiency",
                                                         "rds_on_ohm")))
    return {
        "name": b.name, "source": b.source,
        "size_mm": [round(max(xs) - min(xs), 2), round(max(ys) - min(ys), 2)],
        "copper_layers": [l.name for l in b.copper_layers()],
        "thickness_mm": round(b.thickness_mm(), 3),
        "components": len(b.components), "component_kinds": dict(kinds),
        "tracks": len(b.tracks), "vias": len(b.vias), "zones": len(b.zones),
        "pads": len(b.pads), "nets": len(b.nets),
        "net_names_sample": b.nets[:60],
        "connectors": dict(list(conns.items())[:12]),
        "parts_without_electrical_or_thermal_params": lacking[:40],
        "note": "Parts listed without parameters are modelled with generic defaults or skipped; "
                "add KiCad symbol fields (e.g. rds_on_ohm, theta_ja_c_w, efficiency) or "
                "load-case overrides for trustworthy numbers.",
    }


def _run(board_path: str, load_case_json: str | dict, sims: list[str] | None,
         options: dict | None, include_all: bool) -> dict:
    from .coupled import run_all
    try:
        board = _board(board_path)
        load = _load(load_case_json)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}
    opts = dict(options or {})
    if sims:
        bad = [s for s in sims if s not in SIM_NAMES]
        if bad:
            return {"error": f"unknown simulation(s) {bad}; choose from {list(SIM_NAMES)}"}
        opts["sims"] = list(sims)
    results = run_all(board, load, opts)
    _LAST["results"], _LAST["board"] = results, board.name
    out = {"overall": summarize(results["overall"], max_findings=25, include_assumptions=False),
           "simulations": {k: summarize(v) for k, v in results.items() if k != "overall"}}
    out["how_to_read"] = ("Report the uncertainty and assumptions next to the numbers; "
                          "call explain_result(sim) for method, verified accuracy and details.")
    return out


def build_server() -> Any:
    mcp = _Server("boardsim", instructions=INSTRUCTIONS)

    @mcp.tool()
    def list_simulations() -> dict:
        """List the six simulations with what each answers, its method and its verified
        accuracy. Accuracy figures come from benchmarks against hand calculations, reference
        simulators and datasheets; they are not guarantees for any particular board."""
        return {"simulations": {k: {"what": v["what"], "method": v["method"],
                                    "accuracy": v["accuracy"]} for k, v in _SIM_INFO.items()},
                "coupling": "Power -> Circuit -> Heat (iterated with temperature-dependent "
                            "Rds(on) until < 1 degC change) -> Copper (loss feeds Heat) -> "
                            "Firmware (circuit voltages) -> Case (internal air becomes Heat's "
                            "ambient)."}

    @mcp.tool()
    async def import_board(path: str) -> dict:
        """Read a KiCad .kicad_pcb (a sibling .kicad_sch is merged for part values and fields)
        or a boardsim board .json, and summarise it: size, layers, part kinds, connectors,
        nets and which key parts lack parameters. Importer limits: pads are bounding boxes
        (round pads slightly oversized), no netlist-level import, bad via drills are kept as-is.
        Also returns a template load case to edit. Paths are on the machine running the server."""
        try:
            b = await asyncio.to_thread(_board, path)
        except Exception as e:  # noqa: BLE001
            return {"error": f"{type(e).__name__}: {e}"}
        return {"board": _board_summary(b), "template_load_case": to_dict(example_load(b)),
                "template_note": "The supply/load in the template are guesses: edit them."}

    @mcp.tool()
    async def simulate(board_path: str, load_case_json: str, sims: list[str] | None = None,
                       options: dict | None = None) -> dict:
        """Run the coupled simulation of a board under a load case and return per-simulation
        summaries, findings (worst first) and key numbers, not full maps.

        load_case_json is a JSON LoadCase: {"ambient_c": 25, "airflow_m_s": 0,
        "supplies": [{"net": "+12V", "voltage_v": 12, "ground_net": "GND", "at": "J1.1"}],
        "loads": [{"name": "motor", "source": "J2.1", "sink": "J2.2", "current_a": 2.0}],
        "overrides": {"Q3": {"power_w": 1.2}}, "enclosure": {"inner_size_mm": [80,60,30],
        "wall_mm": 2.5, "material": "PETG", "vents_area_mm2": 0}, "firmware": {...}}.
        sims: subset of power, circuit, heat, copper, firmware, case (default all that apply;
        needed upstream estimates are added). options: e.g. {"max_iter": 10, "tol_c": 1,
        "heat": {"cell_mm": 1.0}}.

        These are screening estimates: typically +/-10-25 % (Heat reads ~15 % low on JEDEC
        checks, so real junction temperatures may be hotter). Every result lists its
        assumptions and uncertainty; relay them with the numbers."""
        return await asyncio.to_thread(_run, board_path, load_case_json, sims, options, False)

    @mcp.tool()
    async def simulate_one(sim: str, board_path: str, load_case_json: str,
                           options: dict | None = None) -> dict:
        """Run a single simulation (power, circuit, heat, copper, firmware or case) with the
        inputs exactly as given and no coupling. Use it for fast what-ifs. Without the coupled
        loop, Heat only knows the per-part power you provide (overrides[ref].power_w or
        dissipation_w), and Firmware only the net voltages you put in net_voltages_v. Accuracy and
        assumptions as for `simulate`; see list_simulations."""
        if sim not in SIM_NAMES:
            return {"error": f"unknown simulation {sim!r}; choose from {list(SIM_NAMES)}"}

        def go() -> dict:
            try:
                board = _board(board_path)
                load = _load(load_case_json)
            except Exception as e:  # noqa: BLE001
                return {"error": f"{type(e).__name__}: {e}"}
            from .coupled import _Ctx
            ctx = _Ctx(board, load, {sim: options} if options else {})
            res = ctx.call(sim)
            _LAST["results"] = {**(_LAST["results"] or {}), sim: res}
            return summarize(res)
        return await asyncio.to_thread(go)

    @mcp.tool()
    def explain_result(sim: str, section: str | None = None) -> dict:
        """Explain a simulation: method, what inputs it needs, verified accuracy and known
        limits, plus (if a simulate call ran in this server session) that run's full findings,
        assumptions and, with `section`, one part of its detailed data (e.g. section="components"
        for heat, "tracks" or "nets" for copper). Use it to answer "why", "how much do I trust
        this" and "what would change the answer"."""
        info = _SIM_INFO.get(sim)
        if info is None:
            return {"error": f"unknown simulation {sim!r}; choose from {list(_SIM_INFO)}"}
        out: dict[str, Any] = dict(info)
        res = (_LAST["results"] or {}).get(sim)
        if res is None:
            out["last_run"] = None
            return out
        out["last_run"] = {"board": _LAST["board"], "ok": res.ok, "summary": res.summary,
                           "findings": [to_dict(f) for f in res.findings],
                           "assumptions": res.assumptions, "uncertainty": res.uncertainty,
                           "data_sections": sorted(res.data)}
        if section:
            val = res.data.get(section)
            text = json.dumps(to_dict(val), default=str)
            out["section"] = {section: val if len(text) < 20000 else
                              {"truncated": True, "size_chars": len(text), "preview": text[:4000]}}
        return out

    return mcp


mcp = build_server()


def main() -> None:
    mcp.run()          # stdio transport


if __name__ == "__main__":
    main()
