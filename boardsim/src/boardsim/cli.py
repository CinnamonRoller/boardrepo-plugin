"""Command line: ``boardsim run | import | example-load``.

    boardsim run BOARD(.kicad_pcb|.json) LOAD.json [--sims power,heat] [--out results.json]
                 [--option heat.cell_mm=1.0 --option max_iter=5]
    boardsim import BOARD.kicad_pcb --out board.json
    boardsim example-load BOARD > load.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from .model import (Board, Load, LoadCase, Supply, board_from_json, load_case_from_json,
                    to_dict)

SIM_NAMES = ("power", "circuit", "heat", "copper", "firmware", "case")


# --------------------------------------------------------------------------- loading

def load_board(path: str | Path) -> Board:
    """A KiCad .kicad_pcb (optionally .gz; sibling schematic merged) or boardsim board JSON."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"board file not found: {p}")
    name = p.name.lower()
    if name.endswith(".json"):
        return board_from_json(p.read_text())
    if name.endswith((".kicad_pcb", ".kicad_pcb.gz")):
        from .io.kicad import load_project
        return load_project(p)
    raise ValueError(f"unsupported board file {p.name!r}: expected .kicad_pcb, .kicad_pcb.gz or .json")


def load_case(path: str | Path) -> LoadCase:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"load case file not found: {p}")
    return load_case_from_json(p.read_text())


def parse_options(pairs: list[str] | None) -> dict[str, Any]:
    """`k=v` and `sim.k=v` (-> options[sim][k]); values are JSON if they parse, else text."""
    out: dict[str, Any] = {}
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"--option needs key=value, got {item!r}")
        k, v = item.split("=", 1)
        try:
            val = json.loads(v)
        except ValueError:
            val = v
        if "." in k:
            sim, key = k.split(".", 1)
            out.setdefault(sim, {})[key] = val
        else:
            out[k] = val
    return out


# --------------------------------------------------------------------------- example load

_VOLT_RE = re.compile(r"(\d+)\s*[vV]\s*(\d+)?")
_POWER_NET_RE = re.compile(r"(^|[^A-Za-z])(vin|vbus|vbat|vcc|vdd|vsys|\d+v\d*)|^[+/]\s*\d", re.I)
_GND_RE = re.compile(r"gnd|vss|ground|^0v$", re.I)


def _volts_from_name(net: str) -> float | None:
    m = _VOLT_RE.search(net)
    if m:
        whole, frac = m.group(1), m.group(2)
        return float(f"{whole}.{frac}") if frac else float(whole)
    return None


def example_load(board: Board) -> LoadCase:
    """A template LoadCase for `board`: a guessed supply on a connector pin, ground, one
    placeholder load. A starting point to edit, not a statement about the design."""
    nets = [n for n in board.nets if n and not n.startswith("unconnected")]
    gnd = next((n for n in nets if _GND_RE.search(n)), "GND")
    conns = [c for c in board.components
             if c.params.get("kind") == "connector" or c.ref.startswith("J")]

    def power_nets():
        return [n for n in nets if not _GND_RE.search(n) and _POWER_NET_RE.search(n)]

    supply_net, at, gat = None, None, None
    pn = power_nets()
    for c in conns:                                   # prefer a power net that reaches a connector
        for pin, net in c.pins.items():
            if net in pn and at is None:
                supply_net, at = net, f"{c.ref}.{pin}"
        for pin, net in c.pins.items():
            if net == gnd and gat is None and at is not None and at.startswith(c.ref + "."):
                gat = f"{c.ref}.{pin}"
    if supply_net is None and pn:
        supply_net = pn[0]
    volts = _volts_from_name(supply_net) if supply_net else None
    supplies = []
    if supply_net:
        supplies.append(Supply(net=supply_net, voltage_v=volts if volts is not None else 5.0,
                               ground_net=gnd, at=at, ground_at=gat, current_limit_a=None))
    loads = []
    if supply_net:
        loads.append(Load(name="placeholder-load (edit me)", source=supply_net, sink=gnd,
                          current_a=0.1))
    return LoadCase(name=f"{board.name or 'board'}-template", ambient_c=25.0, airflow_m_s=0.0,
                    supplies=supplies, loads=loads)


# --------------------------------------------------------------------------- commands

def _cmd_run(args) -> int:
    from .coupled import run_all
    from .report import format_table
    board = load_board(args.board)
    load = load_case(args.load)
    options = parse_options(args.option)
    if args.sims:
        names = [s.strip() for s in args.sims.split(",") if s.strip()]
        bad = [s for s in names if s not in SIM_NAMES]
        if bad:
            print(f"boardsim: unknown simulation(s): {', '.join(bad)} "
                  f"(choose from {', '.join(SIM_NAMES)})", file=sys.stderr)
            return 2
        options["sims"] = names
    results = run_all(board, load, options)
    print(f"Board: {board.name}  ({len(board.components)} parts, "
          f"{len(board.copper_layers())} copper layers)   Load case: {load.name}")
    print(format_table(results))
    if args.out:
        payload = {"board": board.name, "load_case": to_dict(load), "options": options,
                   "results": {k: to_dict(v) for k, v in results.items()}}
        Path(args.out).write_text(json.dumps(payload, indent=1, default=str))
        print(f"\nFull results written to {args.out}")
    return 0 if results["overall"].ok else 1


def _cmd_import(args) -> int:
    board = load_board(args.board)
    text = json.dumps(to_dict(board), indent=1)
    if args.out:
        Path(args.out).write_text(text)
        print(f"{board.name}: {len(board.components)} components, {len(board.tracks)} tracks, "
              f"{len(board.vias)} vias, {len(board.zones)} zones, "
              f"{len(board.copper_layers())} copper layers -> {args.out}")
    else:
        print(text)
    return 0


def _cmd_example_load(args) -> int:
    board = load_board(args.board)
    lc = example_load(board)
    print(json.dumps(to_dict(lc), indent=2))
    if not lc.supplies:
        print("boardsim: no obvious supply net found; add a supply to the template.",
              file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="boardsim", description="Verified PCB simulation suite.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the coupled simulations on a board and load case")
    r.add_argument("board", help=".kicad_pcb (or .gz) or board .json")
    r.add_argument("load", help="LoadCase JSON (see `boardsim example-load`)")
    r.add_argument("--sims", help=f"comma list from: {','.join(SIM_NAMES)} (default: all applicable)")
    r.add_argument("--out", help="write full JSON results here")
    r.add_argument("--option", "-o", action="append", metavar="K=V",
                   help="option, e.g. max_iter=5 or heat.cell_mm=1.0 (repeatable)")
    r.set_defaults(fn=_cmd_run)
    i = sub.add_parser("import", help="convert a KiCad board to boardsim JSON")
    i.add_argument("board")
    i.add_argument("--out", help="output JSON (default: stdout)")
    i.set_defaults(fn=_cmd_import)
    e = sub.add_parser("example-load", help="print a template LoadCase for a board")
    e.add_argument("board")
    e.set_defaults(fn=_cmd_example_load)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (FileNotFoundError, ValueError, KeyError) as e:
        print(f"boardsim: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
