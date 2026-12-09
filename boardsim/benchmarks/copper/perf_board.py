"""Synthetic 100 x 100 mm 4-layer power board for the Copper performance benchmark.

    python benchmarks/copper/perf_board.py [cell_mm]     # prints timings

Nets: +12V (F.Cu pour over the left 60 %, In2.Cu full plane), GND (In1.Cu and B.Cu full planes
with anti-pads around +12V vias), 4 x 5 A loads fed from connector J1, 400 GND stitching vias,
60 +12V vias, a few +12V tracks. `stress=True` pours GND on all four layers (~1 M cells/net).
"""
from __future__ import annotations

import sys
import time

from boardsim.model import Board, Layer, Load, LoadCase, Pad, Supply, Track, Via, Zone


def _sq(cx, cy, r):
    return [(cx - r, cy - r), (cx + r, cy - r), (cx + r, cy + r), (cx - r, cy + r)]


def build(stress: bool = False) -> tuple[Board, LoadCase]:
    stack = [Layer("F.Cu", "copper", 0.035), Layer("pp1", "dielectric", 0.2),
             Layer("In1.Cu", "copper", 0.035), Layer("core", "dielectric", 1.065),
             Layer("In2.Cu", "copper", 0.035), Layer("pp2", "dielectric", 0.2),
             Layer("B.Cu", "copper", 0.035)]
    full = [(0.5, 0.5), (99.5, 0.5), (99.5, 99.5), (0.5, 99.5)]
    pads, vias, tracks = [], [], []
    pads += [Pad("J1", "1", "+12V", (3, 40), (3, 3), ["*.Cu"], drill_mm=1.2, shape="circle"),
             Pad("J1", "2", "GND", (3, 46), (3, 3), ["*.Cu"], drill_mm=1.2, shape="circle")]
    loads = []
    for k, (x, y) in enumerate([(90, 15), (90, 40), (90, 65), (90, 88)]):
        ref = f"U{k + 1}"
        pads += [Pad(ref, "1", "+12V", (x, y), (2.0, 1.5)), Pad(ref, "2", "GND", (x + 4, y), (2.0, 1.5))]
        loads.append(Load(f"load{k + 1}", f"{ref}.1", f"{ref}.2", current_a=5.0))
        tracks.append(Track("F.Cu", (58, y), (x, y), 2.0, "+12V"))   # feed from the pour edge
        for dx in (-1.5, 1.5):
            vias.append(Via((x + 4 + dx, y + 1.5), 0.3, 0.6, "GND"))
    v12 = []
    for i in range(6):
        for j in range(10):
            v12.append((10 + i * 8 + 0.5, 5 + j * 10 + 0.5))
    vias += [Via(p, 0.3, 0.6, "+12V") for p in v12]
    for i in range(20):
        for j in range(20):
            x, y = 2.5 + i * 5, 2.5 + j * 5
            if min(abs(x - px) + abs(y - py) for px, py in v12) > 1.5:
                vias.append(Via((x, y), 0.3, 0.6, "GND"))
    anti = [_sq(px, py, 0.6) for px, py in v12]
    zones = [Zone("F.Cu", "+12V", [(1, 1), (60, 1), (60, 99), (1, 99)], [_sq(3, 46, 2.0)]),
             Zone("In2.Cu", "+12V", full, [_sq(3, 46, 2.0)]),
             Zone("In1.Cu", "GND", full, anti + [_sq(3, 40, 2.0)]),
             Zone("B.Cu", "GND", full, anti + [_sq(3, 40, 2.0)])]
    if stress:
        zones = [Zone(n, "GND", full, anti + [_sq(3, 40, 2.0)]) for n in ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")]
        zones.append(Zone("F.Cu", "+12V", [(2, 38), (5, 38), (5, 42), (2, 42)]))
    board = Board("perf100", full, stack, pads=pads, tracks=tracks, vias=vias, zones=zones,
                  nets=["+12V", "GND"])
    lc = LoadCase(supplies=[Supply("+12V", 12.0, "GND", "J1.1", "J1.2")], loads=loads)
    return board, lc


if __name__ == "__main__":
    from boardsim.sims import copper
    cell = float(sys.argv[1]) if len(sys.argv) > 1 else 0.2
    for stress in (False, True):
        b, lc = build(stress)
        t = time.perf_counter()
        r = copper.run(b, lc, {"cell_mm": cell})
        dt = time.perf_counter() - t
        print(f"stress={stress} cell={cell} mm: {dt:.2f} s  {r.summary}")
        for n, d in r.data["nets"].items():
            print(f"   {n}: {d['mesh']['nodes']} nodes, {d['mesh'].get('method')}, "
                  f"it={d['mesh'].get('iterations')}, net time {d['runtime_s']} s "
                  f"(solve {d['mesh']['solve_s']} s)")
