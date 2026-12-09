"""JEDEC thermal test boards (JESD51-3 low-K 1s, JESD51-7 high-K 2s2p) and package footprints,
used to validate the Heat solver against datasheet theta_JA (benchmarks/heat/jedec/).

Board geometry (see benchmarks/heat/jedec/README.md for sources and the assumptions):
  76.2 x 114.3 x 1.6 mm FR-4 (SPRA953C; JESD51-3/-7 board for packages < 27 mm),
  2 oz (0.071 mm) signal traces 25 mm long from each lead (SZZA017A Table 1: 0.0028 in thick,
  0.98 in long), high-K: two 1 oz (0.0356 mm) solid internal planes (SZZA017A: 0.0014 in),
  square 74.2 x 74.2 mm centred, assumed 0.5 mm below each surface, not connected to the package (no thermal vias).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..model import Board, Component, Layer, LoadCase, Pad, Track, Zone

BOARD_W = 114.3
BOARD_H = 76.2
TRACE_LEN = 25.0
TRACE_T = 0.071
PLANE_T = 0.0356
PLANE_SIZE = 74.2       # internal planes are 74.2 x 74.2 mm squares, centred (JESD51-5/-7 board; ABLIC
                        # thermal-resistance page lists the same JEDEC-sized board), NOT full-board


@dataclass
class PackageSpec:
    name: str
    body_mm: tuple[float, float]                      # (x, y)
    pads: list[tuple[float, float, float, float]]     # (dx, dy, w, h) relative to centre
    trace_w_mm: float = 0.25


def _dual_row(n_per_side, pitch, x_pad, pad_w, pad_h):
    pads = []
    y0 = -(n_per_side - 1) * pitch / 2
    for side in (-1, 1):
        for i in range(n_per_side):
            pads.append((side * x_pad, y0 + i * pitch, pad_w, pad_h))
    return pads


# KiCad standard footprints (IPC-7351 nominal), dimensions in mm
PACKAGES: dict[str, PackageSpec] = {
    "SOIC-8": PackageSpec("SOIC-8", (3.9, 4.9), _dual_row(4, 1.27, 2.475, 1.95, 0.6)),
    "SOIC-14": PackageSpec("SOIC-14", (3.9, 8.65), _dual_row(7, 1.27, 2.475, 1.95, 0.6)),
    "TSSOP-8": PackageSpec("TSSOP-8", (4.4, 3.0), _dual_row(4, 0.65, 2.8625, 1.475, 0.4)),
    "SOT-23-5": PackageSpec("SOT-23-5", (1.6, 2.9),
                            [(-1.1375, -0.95, 1.325, 0.6), (-1.1375, 0.0, 1.325, 0.6),
                             (-1.1375, 0.95, 1.325, 0.6), (1.1375, -0.95, 1.325, 0.6),
                             (1.1375, 0.95, 1.325, 0.6)]),
    "SOT-223": PackageSpec("SOT-223", (6.5, 3.5),
                           [(-2.3, 3.15, 1.5, 2.0), (0.0, 3.15, 1.5, 2.0), (2.3, 3.15, 1.5, 2.0),
                            (0.0, -3.15, 3.8, 2.0)]),
}


def jedec_stackup(kind: str = "high") -> list[Layer]:
    if kind == "high":
        d_outer = 0.5 - TRACE_T          # plane centred ~0.5 mm below each surface
        d_core = 1.6 - 2 * TRACE_T - 2 * d_outer - 2 * PLANE_T
        return [Layer("F.Cu", "copper", TRACE_T), Layer("pp1", "dielectric", d_outer),
                Layer("In1.Cu", "copper", PLANE_T), Layer("core", "dielectric", d_core),
                Layer("In2.Cu", "copper", PLANE_T), Layer("pp2", "dielectric", d_outer),
                Layer("B.Cu", "copper", TRACE_T)]
    if kind == "low":
        return [Layer("F.Cu", "copper", TRACE_T), Layer("core", "dielectric", 1.6 - TRACE_T)]
    raise ValueError(kind)


def jedec_board(package: str | PackageSpec, kind: str = "high", *, theta_jb: float | None = None,
                theta_jc: float | None = None, theta_ja: float | None = None,
                power_w: float = 1.0, trace_w_mm: float | None = None,
                plane_size_mm: float | None = PLANE_SIZE) -> tuple[Board, LoadCase]:
    """A JEDEC test board with one package at its centre dissipating ``power_w``."""
    pk = PACKAGES[package] if isinstance(package, str) else package
    cx, cy = BOARD_W / 2, BOARD_H / 2
    outline = [(0, 0), (BOARD_W, 0), (BOARD_W, BOARD_H), (0, BOARD_H)]
    tw = trace_w_mm if trace_w_mm is not None else pk.trace_w_mm
    pads, tracks = [], []
    for i, (dx, dy, w, h) in enumerate(pk.pads):
        at = (cx + dx, cy + dy)
        pads.append(Pad("U1", str(i + 1), f"N{i + 1}", at, (w, h), ["F.Cu"]))
        # trace leaves the pad outward along the pad's dominant offset axis
        if abs(dx) >= abs(dy):
            s = 1 if dx > 0 else -1
            end = (at[0] + s * TRACE_LEN, at[1])
        else:
            s = 1 if dy > 0 else -1
            end = (at[0], at[1] + s * TRACE_LEN)
        tracks.append(Track("F.Cu", at, end, tw, f"N{i + 1}"))
    zones = []
    if kind == "high":
        if plane_size_mm is None:           # full-board planes (previous, non-JEDEC model)
            x0, x1, y0, y1 = 1.0, BOARD_W - 1.0, 1.0, BOARD_H - 1.0
        else:
            hs = plane_size_mm / 2
            x0, x1, y0, y1 = cx - hs, cx + hs, cy - hs, cy + hs
        poly = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        zones = [Zone("In1.Cu", "GND", poly), Zone("In2.Cu", "PWR", poly)]
    params = {"kind": "ic", "body_size_mm": list(pk.body_mm), "power_w": power_w}
    if theta_jb is not None:
        params["theta_jb_c_w"] = theta_jb
    if theta_jc is not None:
        params["theta_jc_c_w"] = theta_jc
    if theta_ja is not None:
        params["theta_ja_c_w"] = theta_ja
    comp = Component("U1", footprint=pk.name, at=(cx, cy), params=params)
    board = Board(name=f"JEDEC {'JESD51-7 2s2p' if kind == 'high' else 'JESD51-3 1s'} {pk.name}",
                  outline=outline, stackup=jedec_stackup(kind), components=[comp], pads=pads,
                  tracks=tracks, zones=zones)
    load = LoadCase(name="JESD51-2 still air", ambient_c=25.0, airflow_m_s=0.0)
    return board, load


@dataclass
class DatasheetPart:
    part: str
    package: str
    theta_ja: float
    theta_jc_top: float
    theta_jb: float
    source: str
    extra: dict = field(default_factory=dict)


# TI datasheet "Thermal Information" tables (JEDEC high-K, JESD51-7 board, still air).
DATASHEET_PARTS: list[DatasheetPart] = [
    DatasheetPart("LM358B", "SOIC-8", 124.7, 66.9, 67.9, "TI SLOS068AB (Oct 2024), D package"),
    DatasheetPart("TLV9062", "SOIC-8", 157.6, 104.6, 99.7, "TI SBOS839N, D package"),
    DatasheetPart("LM358B", "TSSOP-8", 171.7, 68.8, 99.2, "TI SLOS068AB, PW package"),
    DatasheetPart("TLV9062", "TSSOP-8", 205.1, 93.7, 135.7, "TI SBOS839N, PW package"),
    DatasheetPart("SN74HC04", "SOIC-14", 133.6, 89.0, 89.5, "TI SCLS078H, D package"),
    DatasheetPart("SN74LVC1G04", "SOT-23-5", 357.1, 263.7, 264.4, "TI SCES214AF, DBV package"),
    DatasheetPart("LM1117", "SOT-223", 61.6, 42.5, 10.4, "TI SNOS412Q, DCY package"),
    DatasheetPart("LM317 (legacy)", "SOT-223", 66.8, 43.2, 16.9, "TI SLVS044Z, DCY package"),
    DatasheetPart("LM317 (new chip)", "SOT-223", 59.6, 39.3, 8.4, "TI SLVS044Z, DCY package"),
]
