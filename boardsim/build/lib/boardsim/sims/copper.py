"""Copper: DC current distribution, IR drop, current density and overload checks.

Public API
----------
run(board, load, options)                      -> SimResult (contract in docs/DESIGN.md)
ipc2152_current(width_mm, thickness_mm, temp_rise_c, internal=True)  -> A
ipc2152_area_mil2(current_a, temp_rise_c)      -> mil^2
ipc2152_temp_rise(current_a, width_mm, thickness_mm, internal=True)  -> degC
ipc2221_current(width_mm, thickness_mm, temp_rise_c, internal=False) -> A
ipc2221_width_mm(current_a, thickness_mm, temp_rise_c, internal=False) -> mm
via_barrel_resistance(drill_mm, plating_mm, length_mm, temp_c=20)    -> ohm
via_current_rating(drill_mm, plating_mm, temp_rise_c)                -> A
copper_resistivity(temp_c)                     -> ohm*m
The mesh engine (Grid, Canvas, Port, Link, solve_mesh) lives in copper_mesh.py.

See docs/notes/copper.md for method, sources, accuracy and limitations.
"""
from __future__ import annotations

import math
import time
from collections import defaultdict

import numpy as np
import scipy
from scipy.ndimage import uniform_filter

from boardsim.model import (COPPER_CONDUCTIVITY_S_M, COPPER_TEMP_COEFF_PER_C, Board, Finding,
                            LoadCase, Pad, SimResult)
from boardsim.sims.copper_mesh import Canvas, Grid, Link, MeshSolution, Port, cells_in_shape, solve_mesh

__all__ = ["run", "ipc2152_current", "ipc2152_area_mil2", "ipc2152_temp_rise", "ipc2221_current",
           "ipc2221_width_mm", "via_barrel_resistance", "via_current_rating", "copper_resistivity",
           "Grid", "Canvas", "Port", "Link", "solve_mesh", "MeshSolution"]

MIL_MM = 0.0254
RHO20 = 1.0 / COPPER_CONDUCTIVITY_S_M  # ohm*m at 20 degC

MIN_DRILL_MM = 0.05           # drills below this are treated as missing data
DEFAULT_DRILL_MM = 0.3

DEFAULTS = {
    "cell_mm": None,              # None = adaptive (min solved-net track width / 3, 0.1..0.25 mm)
    "supersample": 4,             # coverage sub-samples per cell edge
    "max_cells_per_net": 3_000_000,
    "temp_rise_c": 10.0,          # allowed IPC-2152 temperature rise -> warning above
    "temp_rise_error_c": 40.0,    # rating at this rise exceeded -> error
    "ir_drop_warn_frac": 0.03,    # IR drop > 3 % of the supply -> warning
    "copper_temp_c": None,        # uniform copper temperature (default: ambient)
    "temperature_map": None,      # see notes: {"origin_mm","cell_mm","values_c" | "layers"}
    "loss_map_cell_mm": 1.0,
    "current_density_window_mm": 1.0,
    "solver": "auto",             # "auto" | "direct" | "amg"
    "rtol": 1e-10,
    "max_track_records": 2000,
}


# ======================================================================= standards formulas

def copper_resistivity(temp_c: float | np.ndarray = 20.0):
    """Copper resistivity (ohm*m), linear temperature coefficient referenced to 20 degC."""
    return RHO20 * (1.0 + COPPER_TEMP_COEFF_PER_C * (np.asarray(temp_c, dtype=float) - 20.0))


def ipc2221_current(width_mm: float, thickness_mm: float, temp_rise_c: float,
                    internal: bool = False) -> float:
    """IPC-2221 (ex IPC-D-275) conductor current: I = k * dT^0.44 * A^0.725, A in mil^2,
    k = 0.048 external / 0.024 internal."""
    k = 0.024 if internal else 0.048
    area = width_mm * thickness_mm / MIL_MM ** 2
    return k * temp_rise_c ** 0.44 * area ** 0.725


def ipc2221_width_mm(current_a: float, thickness_mm: float, temp_rise_c: float,
                     internal: bool = False) -> float:
    k = 0.024 if internal else 0.048
    area = (current_a / (k * temp_rise_c ** 0.44)) ** (1 / 0.725)
    return area * MIL_MM ** 2 / thickness_mm


def _k1k2(temp_rise_c: float) -> tuple[float, float]:
    k1 = 117.555 * temp_rise_c ** -0.913 + 1.15
    k2 = 0.84 * temp_rise_c ** -0.108 + 1.159
    return k1, k2


def ipc2152_area_mil2(current_a: float, temp_rise_c: float) -> float:
    """Required cross-section (mil^2) from the curve fit of the IPC-2152 generic chart
    (Fig. 5-2 basis): A = (117.555*dT^-0.913 + 1.15) * I^(0.84*dT^-0.108 + 1.159)."""
    k1, k2 = _k1k2(temp_rise_c)
    return k1 * abs(current_a) ** k2


def ipc2152_current(width_mm: float, thickness_mm: float, temp_rise_c: float,
                    internal: bool = True) -> float:
    """Current (A) that raises a conductor of the given cross-section by temp_rise_c,
    from the IPC-2152 chart fit (inverse of ipc2152_area_mil2).

    IPC-2152's generic chart is used for both internal and external conductors (it is the
    conservative internal/still-air case); ``internal`` is accepted for API symmetry and
    recorded, but applies no modifier (no board-thickness / plane / copper-weight modifiers).
    """
    if width_mm <= 0 or thickness_mm <= 0 or temp_rise_c <= 0:
        return 0.0
    area = width_mm * thickness_mm / MIL_MM ** 2
    k1, k2 = _k1k2(temp_rise_c)
    return (area / k1) ** (1.0 / k2)


def ipc2152_temp_rise(current_a: float, width_mm: float, thickness_mm: float,
                      internal: bool = True) -> float:
    """Temperature rise (degC) the IPC-2152 chart fit predicts (bisection on dT)."""
    i = abs(current_a)
    if i == 0 or width_mm <= 0 or thickness_mm <= 0:
        return 0.0
    lo, hi = 1e-3, 1e4
    if ipc2152_current(width_mm, thickness_mm, hi) < i:
        return float("inf")
    for _ in range(80):
        mid = math.sqrt(lo * hi)
        if ipc2152_current(width_mm, thickness_mm, mid) < i:
            lo = mid
        else:
            hi = mid
    return math.sqrt(lo * hi)


def _barrel_area_mm2(drill_mm: float, plating_mm: float, finished_hole: bool = True) -> float:
    d = drill_mm if finished_hole else drill_mm - 2 * plating_mm
    return math.pi * (d + plating_mm) * plating_mm


def via_barrel_resistance(drill_mm: float, plating_mm: float, length_mm: float,
                          temp_c: float = 20.0, finished_hole: bool = True) -> float:
    """R = rho*L / (pi*(d+t)*t), d = finished hole diameter, t = plating thickness."""
    a = _barrel_area_mm2(drill_mm, plating_mm, finished_hole) * 1e-6
    return float(copper_resistivity(temp_c)) * length_mm * 1e-3 / a


def via_current_rating(drill_mm: float, plating_mm: float, temp_rise_c: float,
                       finished_hole: bool = True) -> float:
    """Via rating: barrel treated as an external conductor of width pi*(d+t) and thickness t
    (same cross-section as the barrel) in the IPC-2152 chart fit."""
    d = drill_mm if finished_hole else drill_mm - 2 * plating_mm
    return ipc2152_current(math.pi * (d + plating_mm), plating_mm, temp_rise_c, internal=False)


# ======================================================================= board helpers

def _expand_layers(names, copper_names) -> list[str]:
    out = []
    for n in names:
        if n == "*.Cu":
            out += copper_names
        elif n == "F&B.Cu":
            out += [copper_names[0], copper_names[-1]]
        elif n in copper_names:
            out.append(n)
    return list(dict.fromkeys(out))


def _resolve_endpoint(board: Board, ep: str):
    """-> (net, pads, kind) ; kind = 'pad' for REF.PIN, 'net' for a net name."""
    if "." in ep:
        ref, pin = ep.split(".", 1)
        pads = [p for p in board.pads if p.ref == ref and str(p.pin) == pin]
        if pads:
            return pads[0].net, pads, "pad"
    pads = [p for p in board.pads if p.net == ep]
    conn = []
    for p in pads:
        try:
            if board.component(p.ref).params.get("kind") == "connector":
                conn.append(p)
        except KeyError:
            pass
    return ep, (conn or pads), "net"


def _pad_shape(p: Pad) -> str:
    s = (p.shape or "rect").lower()
    return s if s in ("circle", "oval") else "rect"


def _fill_pad(cv: Canvas, p: Pad) -> None:
    (x, y), (w, h) = p.at, p.size
    s = _pad_shape(p)
    if s == "circle":
        cv.capsule((x, y), (x, y), min(w, h) / 2)
    elif s == "oval":
        r = min(w, h) / 2
        if w >= h:
            cv.capsule((x - w / 2 + r, y), (x + w / 2 - r, y), r)
        else:
            cv.capsule((x, y - h / 2 + r), (x, y + h / 2 - r), r)
    else:
        cv.rect(x, y, w, h)


def _layer_z(board: Board) -> dict[str, float]:
    z, out = 0.0, {}
    for l in board.stackup:
        if l.kind == "copper":
            out[l.name] = z + l.thickness_mm / 2
        z += l.thickness_mm
    return out


# ======================================================================= run

def run(board: Board, load: LoadCase, options: dict | None = None) -> SimResult:
    t_start = time.perf_counter()
    opt = dict(DEFAULTS)
    opt.update(options or {})
    findings: list[Finding] = []
    assumptions = [
        "DC, 2.5D: each copper layer is a sheet of uniform thickness; no current crowding "
        "through the copper thickness, no skin effect.",
        "Copper resistivity 1/5.8e7 ohm*m at 20 degC, linear tempco "
        f"{COPPER_TEMP_COEFF_PER_C}/degC.",
        "Pads named as supply/load endpoints are equipotential contacts (connector pin or "
        "component lead soldered over the whole pad).",
        "Via/plated-hole barrels are lumped resistances R = rho*L/(pi*(d+t)*t) between layer "
        "mid-planes, d = drill taken as finished hole; via lands are equipotential.",
        "Through-hole pins named as endpoints connect all their layers (pin + solder fill).",
        "Current ratings from the IPC-2152 generic-chart curve fit (no board/plane modifiers): "
        "conservative for external traces and boards with planes.",
    ]
    copper = board.copper_layers()
    if not copper:
        return SimResult("copper", False, "Board has no copper layers in its stackup.",
                         assumptions=assumptions, engine=_engine())
    cnames = [l.name for l in copper]
    lidx = {n: i for i, n in enumerate(cnames)}
    thick = np.array([l.thickness_mm for l in copper])
    zmid = _layer_z(board)
    nl = len(cnames)
    t_amb = load.ambient_c if opt["copper_temp_c"] is None else float(opt["copper_temp_c"])
    if opt["copper_temp_c"] is None and not load.temperatures_c and not opt["temperature_map"]:
        assumptions.append(f"Copper at ambient temperature {t_amb} degC (no temperature data).")

    # ---------------------------------------------------------------- terminals per net
    net_v = {}
    for s in load.supplies:
        net_v.setdefault(s.net, s.voltage_v)
        net_v.setdefault(s.ground_net, 0.0)
    rail_v = defaultdict(float)
    for s in load.supplies:
        rail_v[s.net] = max(rail_v[s.net], abs(s.voltage_v))
        rail_v[s.ground_net] = max(rail_v[s.ground_net], abs(s.voltage_v))
    vknown = dict(net_v)
    vknown.update(load.net_voltages_v)

    terms: dict[str, list[dict]] = defaultdict(list)

    def add_term(ep, voltage, current, label):
        net, pads, kind = _resolve_endpoint(board, ep)
        if not pads:
            findings.append(Finding("warning", ep, f"endpoint '{ep}' ({label}) matches no pad; "
                                    "ignored."))
            return None
        if kind == "net":
            findings.append(Finding("info", ep, f"{label}: endpoint is a net name; current "
                                    f"spread over {len(pads)} pad(s) of that net."))
        terms[net].append({"name": f"{label}@{ep}", "pads": pads, "voltage": voltage,
                           "current": current, "ep": ep})
        return net

    for s in load.supplies:
        add_term(s.at or s.net, s.voltage_v, 0.0, f"supply {s.net}")
        add_term(s.ground_at or s.ground_net, 0.0, 0.0, f"return {s.ground_net}")
    load_info = {}
    for ld in load.loads:
        src_net = _resolve_endpoint(board, ld.source)[0]
        snk_net = _resolve_endpoint(board, ld.sink)[0]
        cur = ld.current_a
        if cur is None:
            dv = vknown.get(src_net, None)
            dv = None if dv is None else dv - vknown.get(snk_net, 0.0)
            if dv and ld.power_w is not None:
                cur = ld.power_w / dv
            elif dv and ld.resistance_ohm:
                cur = dv / ld.resistance_ohm
        if cur is None:
            findings.append(Finding("warning", ld.name, "load current unknown (no current_a and "
                                    "no voltage to convert power/resistance); load ignored."))
            continue
        a = add_term(ld.source, None, -cur, f"load {ld.name} out")
        b = add_term(ld.sink, None, +cur, f"load {ld.name} in")
        load_info[ld.name] = {"current_a": cur, "source": ld.source, "sink": ld.sink,
                              "source_net": a, "sink_net": b}

    solve_nets = []
    for net, tl in terms.items():
        if not any(t["current"] != 0 for t in tl):
            continue
        if not any(t["voltage"] is not None for t in tl):
            tot = sum(t["current"] for t in tl)
            mx = max(abs(t["current"]) for t in tl)
            if abs(tot) > 1e-6 * mx:
                findings.append(Finding("warning", f"net {net}", "net has load current but no "
                                        f"supply/return and the currents do not balance "
                                        f"({tot:+.3g} A); net not solved.", value=tot, unit="A"))
                continue
        solve_nets.append(net)

    # ---------------------------------------------------------------- grid size
    tr_by_net = defaultdict(list)
    for t in board.tracks:
        tr_by_net[t.net].append(t)
    zn_by_net = defaultdict(list)
    for z in board.zones:
        zn_by_net[z.net].append(z)
    pd_by_net = defaultdict(list)
    for p in board.pads:
        pd_by_net[p.net].append(p)
    vi_by_net = defaultdict(list)
    for v in board.vias:
        vi_by_net[v.net].append(v)

    bboxes = {}
    for net in solve_nets:
        xs, ys = [], []
        for t in tr_by_net[net]:
            for (x, y) in (t.start, t.end):
                xs += [x - t.width_mm / 2, x + t.width_mm / 2]
                ys += [y - t.width_mm / 2, y + t.width_mm / 2]
        for z in zn_by_net[net]:
            p = np.asarray(z.outline, float)
            if len(p):
                xs += [p[:, 0].min(), p[:, 0].max()]
                ys += [p[:, 1].min(), p[:, 1].max()]
        for p in pd_by_net[net]:
            xs += [p.at[0] - p.size[0] / 2, p.at[0] + p.size[0] / 2]
            ys += [p.at[1] - p.size[1] / 2, p.at[1] + p.size[1] / 2]
        for v in vi_by_net[net]:
            xs += [v.at[0] - v.diameter_mm / 2, v.at[0] + v.diameter_mm / 2]
            ys += [v.at[1] - v.diameter_mm / 2, v.at[1] + v.diameter_mm / 2]
        bboxes[net] = (min(xs), min(ys), max(xs), max(ys))

    if board.outline:
        bo = np.asarray(board.outline, float)
        gx0, gy0 = float(bo[:, 0].min()), float(bo[:, 1].min())
        gx1, gy1 = float(bo[:, 0].max()), float(bo[:, 1].max())
    else:
        gx0 = gy0 = gx1 = gy1 = 0.0
    for bb in bboxes.values():
        gx0, gy0 = min(gx0, bb[0]), min(gy0, bb[1])
        gx1, gy1 = max(gx1, bb[2]), max(gy1, bb[3])

    if opt["cell_mm"]:
        h = float(opt["cell_mm"])
    else:
        widths = [t.width_mm for n in solve_nets for t in tr_by_net[n]]
        h = float(np.clip(min(widths) / 3 if widths else 0.25, 0.1, 0.25))
    for net in solve_nets:
        bb = bboxes[net]
        ncells = nl * ((bb[2] - bb[0]) / h + 2) * ((bb[3] - bb[1]) / h + 2)
        if ncells > opt["max_cells_per_net"]:
            h = h * math.sqrt(ncells / opt["max_cells_per_net"])
    ss = int(opt["supersample"])

    # global loss-map grid
    lm_h = float(opt["loss_map_cell_mm"])
    lm_grid = Grid.covering(gx0, gy0, gx1, gy1, lm_h, gx0, gy0)
    loss_map = np.zeros((nl, lm_grid.ny, lm_grid.nx))

    allowed = float(opt["temp_rise_c"])
    err_rise = float(opt["temp_rise_error_c"])
    nets_out, vias_out, tracks_out = {}, [], []
    total_loss = 0.0
    term_v = {}  # (net, ep) -> V

    for net in solve_nets:
        t_net = time.perf_counter()
        bb = bboxes[net]
        pad_m = h
        grid = Grid.covering(bb[0] - pad_m, bb[1] - pad_m, bb[2] + pad_m, bb[3] + pad_m, h, gx0, gy0)
        tracks, zones, pads, vias = tr_by_net[net], zn_by_net[net], pd_by_net[net], vi_by_net[net]

        # --- rasterise
        canv = [Canvas(grid, ss) for _ in range(nl)]
        zcanv = [None] * nl
        for z in zones:
            if z.layer not in lidx:
                continue
            li = lidx[z.layer]
            canv[li].polygon([z.outline] + list(z.holes))
            if zcanv[li] is None:
                zcanv[li] = Canvas(grid, ss)
            zcanv[li].polygon([z.outline] + list(z.holes))
        for t in tracks:
            if t.layer in lidx:
                canv[lidx[t.layer]].capsule(t.start, t.end, t.width_mm / 2)
        pad_layers = {}
        for p in pads:
            pl = _expand_layers(p.layers, cnames)
            pad_layers[id(p)] = pl
            for ln in pl:
                _fill_pad(canv[lidx[ln]], p)
        # barrels: vias + plated through-hole pads
        barrels = []
        n_default_drill = 0

        def _drill(d, what):
            nonlocal n_default_drill
            if d is None or d < MIN_DRILL_MM:
                n_default_drill += 1
                return DEFAULT_DRILL_MM
            return d
        for v in vias:
            a, b = (lidx.get(v.layers[0], 0), lidx.get(v.layers[1], nl - 1))
            a, b = min(a, b), max(a, b)
            barrels.append({"kind": "via", "obj": v, "at": v.at, "drill": _drill(v.drill_mm, "via"),
                            "t": v.plating_mm, "land": v.diameter_mm, "span": list(range(a, b + 1)),
                            "ends": (a, b), "shape": "circle", "size": (v.diameter_mm,) * 2})
        for p in pads:
            if p.drill_mm and len(pad_layers[id(p)]) > 1:
                ls = sorted(lidx[n] for n in pad_layers[id(p)])
                barrels.append({"kind": "pth", "obj": p, "at": p.at, "drill": _drill(p.drill_mm, "pth"),
                                "t": 0.025, "land": min(p.size), "span": list(range(ls[0], ls[-1] + 1)),
                                "ends": (ls[0], ls[-1]), "shape": _pad_shape(p), "size": p.size,
                                "layers": set(ls)})
        if n_default_drill:
            findings.append(Finding("info", f"net {net}", f"{n_default_drill} via/plated hole(s) "
                                    f"have a missing or <{MIN_DRILL_MM} mm drill; assumed "
                                    f"{DEFAULT_DRILL_MM} mm drill (missing data).",
                                    value=DEFAULT_DRILL_MM, unit="mm"))
        for br in barrels:
            if br["kind"] == "via":
                for li in br["ends"]:
                    canv[li].capsule(br["at"], br["at"], br["land"] / 2)
        cov = np.stack([c.coverage() for c in canv])
        cov[cov < 0.02] = 0.0
        temp = _temperature_field(grid, nl, cnames, t_amb, load, board, opt)
        sigma = 1.0 / copper_resistivity(temp)
        cond = sigma * (thick[:, None, None] * 1e-3) * cov

        # --- ports
        ports, links = [], []
        term_names = []
        for k, tm in enumerate(terms[net]):
            cells = []
            for p in tm["pads"]:
                for ln in _expand_layers(p.layers, cnames):
                    li = lidx[ln]
                    iy, ix = cells_in_shape(grid, _pad_shape(p), p.at[0], p.at[1], *p.size)
                    m = cond[li, iy, ix] > 0
                    iy, ix = iy[m], ix[m]
                    if iy.size == 0:
                        cy, cx = grid.cell_of(*p.at)
                        if cond[li, cy, cx] > 0:
                            iy, ix = np.array([cy]), np.array([cx])
                    cells.append((li, iy, ix))
            share = 1.0
            nm = f"T{k}:{tm['name']}"
            term_names.append(nm)
            ports.append(Port(nm, cells, voltage=tm["voltage"], current=tm["current"] * share))
        for bi, br in enumerate(barrels):
            x, y = br["at"]
            cy, cx = grid.cell_of(x, y)
            names = []
            for li in br["span"]:
                if br["kind"] == "via":
                    iy, ix = cells_in_shape(grid, "circle", x, y, br["land"], br["land"])
                else:
                    iy, ix = cells_in_shape(grid, br["shape"], x, y, *br["size"])
                m = cond[li, iy, ix] > 0
                iy, ix = iy[m], ix[m]
                connected = (li in br["ends"]) or (br["kind"] == "pth" and li in br["layers"]) \
                    or iy.size > 0
                if connected and iy.size == 0 and cond[li, cy, cx] > 0:
                    iy, ix = np.array([cy]), np.array([cx])
                nm = f"B{bi}@{li}"
                ports.append(Port(nm, [(li, iy, ix)] if connected else [], loc=(li, cy, cx)))
                names.append((li, nm))
            for (la, na), (lb, nb) in zip(names[:-1], names[1:]):
                L = abs(zmid[cnames[lb]] - zmid[cnames[la]])
                r = via_barrel_resistance(br["drill"], br["t"], L, float(temp[la, cy, cx]))
                br["r"] = br.get("r", 0.0) + r
                links.append(Link(na, nb, 1.0 / r, name=f"B{bi}:{la}-{lb}", deposit=(la, cy, cx)))

        try:
            sol = solve_mesh(grid, cond, ports, links, method=opt["solver"], rtol=opt["rtol"])
        except ValueError as e:
            findings.append(Finding("error", f"net {net}", f"supply terminals shorted: {e}"))
            continue
        total_loss += sol.total_loss_w

        # --- terminals, IR drop
        tv = {}
        ref_vs = []
        for nm, tm in zip(term_names, terms[net]):
            v = sol.port_v[nm]
            tv[tm["ep"]] = v
            term_v[(net, tm["ep"])] = v
            if tm["voltage"] is not None:
                ref_vs.append(tm["voltage"])
        if ref_vs:
            ref = float(np.mean(ref_vs))
            drops = [abs(v - ref) for v in tv.values() if not np.isnan(v)]
        else:
            vv = [v for v in tv.values() if not np.isnan(v)]
            ref = None
            drops = [max(vv) - min(vv)] if vv else [0.0]
        ir = max(drops) if drops else 0.0
        vc = sol.v[~np.isnan(sol.v)]
        open_terms = [ep for ep, v in tv.items() if np.isnan(v)]
        for ep in open_terms:
            findings.append(Finding("error", f"net {net}", f"terminal {ep} is not connected by "
                                    "copper to the rest of the net's current path."))
        imb = sol.info.get("imbalance_a", {})
        if any(abs(x) > 1e-6 for x in imb.values()):
            findings.append(Finding("error", f"net {net}", "copper islands carry unbalanced "
                                    "current (a terminal is isolated from the supply).",
                                    value=max(abs(x) for x in imb.values()), unit="A"))
        rv = rail_v.get(net, 0.0)
        frac = ir / rv if rv else None
        if frac is not None and frac > opt["ir_drop_warn_frac"]:
            findings.append(Finding("warning", f"net {net}", f"IR drop {ir*1e3:.1f} mV is "
                                    f"{frac*100:.1f}% of the {rv:g} V supply.", value=ir,
                                    limit=opt["ir_drop_warn_frac"] * rv, unit="V"))

        # --- current density
        kx, ky = sol.sheet_current()
        kmag = np.hypot(kx, ky)
        jmap = kmag / thick[:, None, None]
        win = max(1, int(round(opt["current_density_window_mm"] / h)))
        act = (cond > 0).astype(float)
        j_stats = {}
        jlim_win = opt["current_density_window_mm"]
        port_mask = np.zeros_like(act, dtype=bool)
        for p in ports:
            for (li, iy, ix) in p.cells:
                port_mask[li, iy, ix] = True
        for li in range(nl):
            if not act[li].any():
                continue
            jl = jmap[li][act[li] > 0]
            num = uniform_filter(jmap[li] * act[li], size=win, mode="constant")
            den = uniform_filter(act[li], size=win, mode="constant")
            jsm = np.where(den > 0.25, num / np.maximum(den, 1e-12), 0.0)
            j_stats[cnames[li]] = {
                "max_a_mm2": float(jl.max()), "p99_a_mm2": float(np.percentile(jl, 99)),
                "mean_a_mm2": float(jl.mean()), "max_windowed_a_mm2": float(jsm.max()),
                "copper_cells": int(act[li].sum())}
            if zcanv[li] is not None:
                zmask = (zcanv[li].coverage() > 0.5) & ~port_mask[li]
                if zmask.any():
                    jz = np.where(zmask, jsm, 0.0)
                    jmax = float(jz.max())
                    t_l = float(thick[li])
                    jlim = ipc2152_current(jlim_win, t_l, allowed) / (jlim_win * t_l)
                    j_stats[cnames[li]]["pour_max_windowed_a_mm2"] = jmax
                    j_stats[cnames[li]]["pour_limit_a_mm2"] = jlim
                    if jmax > jlim:
                        iy, ix = np.unravel_index(int(np.argmax(jz)), jz.shape)
                        x, y = grid.xc()[ix], grid.yc()[iy]
                        findings.append(Finding(
                            "warning", f"pour {cnames[li]} net {net} near ({x:.1f}, {y:.1f})",
                            f"current density {jmax:.1f} A/mm^2 (averaged over "
                            f"{jlim_win:g} mm) exceeds {jlim:.1f} A/mm^2, the IPC-2152 "
                            f"{allowed:g} degC density of a {jlim_win:g} mm wide conductor - "
                            "likely a neck in the pour.", value=jmax, limit=jlim, unit="A/mm^2"))

        # --- vias / barrels
        for bi, br in enumerate(barrels):
            seg = [abs(v) for k, v in sol.link_i.items() if k.startswith(f"B{bi}:")]
            cur = max(seg) if seg else 0.0
            d, t = br["drill"], br["t"]
            rating = via_current_rating(d, t, allowed)
            rating_err = via_current_rating(d, t, err_rise)
            rise = ipc2152_temp_rise(cur, math.pi * (d + t), t) if cur > 0 else 0.0
            rec = {"net": net, "kind": br["kind"], "at": [float(br["at"][0]), float(br["at"][1])],
                   "drill_mm": d, "plating_mm": t, "resistance_ohm": br.get("r"),
                   "current_a": cur, "rating_a": rating,
                   "utilisation": cur / rating if rating else None, "temp_rise_c": rise}
            if br["kind"] == "pth":
                rec["ref"] = f"{br['obj'].ref}.{br['obj'].pin}"
            vias_out.append(rec)
            where = (f"{'via' if br['kind'] == 'via' else 'plated hole ' + rec.get('ref', '')} at "
                     f"({br['at'][0]:.2f}, {br['at'][1]:.2f}) net {net}")
            if cur > rating_err:
                findings.append(Finding("error", where, f"barrel current {cur:.2f} A exceeds the "
                                        f"{err_rise:g} degC IPC-2152 rating {rating_err:.2f} A "
                                        f"(est. rise {rise:.0f} degC).", cur, rating_err, "A"))
            elif cur > rating:
                findings.append(Finding("warning", where, f"barrel current {cur:.2f} A exceeds the "
                                        f"{allowed:g} degC IPC-2152 rating {rating:.2f} A "
                                        f"(est. rise {rise:.0f} degC).", cur, rating, "A"))

        # --- tracks
        for t in tracks:
            if t.layer not in lidx:
                continue
            li = lidx[t.layer]
            cur = sol.line_current(li, t.start, t.end, t.width_mm / 2)
            internal = 0 < li < nl - 1
            tt = float(thick[li])
            rating = ipc2152_current(t.width_mm, tt, allowed, internal)
            rating_err = ipc2152_current(t.width_mm, tt, err_rise, internal)
            rise = ipc2152_temp_rise(cur, t.width_mm, tt, internal)
            rec = {"net": net, "layer": t.layer, "start": list(t.start), "end": list(t.end),
                   "width_mm": t.width_mm, "current_a": abs(cur), "rating_a": rating,
                   "ipc2221_rating_a": ipc2221_current(t.width_mm, tt, allowed, internal),
                   "utilisation": abs(cur) / rating if rating else None, "temp_rise_c": rise}
            tracks_out.append(rec)
            where = (f"track {t.layer} ({t.start[0]:.2f},{t.start[1]:.2f})-({t.end[0]:.2f},"
                     f"{t.end[1]:.2f}) net {net} w={t.width_mm:g} mm")
            if abs(cur) > rating_err:
                findings.append(Finding("error", where, f"{abs(cur):.2f} A exceeds the "
                                        f"{err_rise:g} degC IPC-2152 rating {rating_err:.2f} A "
                                        f"(est. rise {rise:.0f} degC).", abs(cur), rating_err, "A"))
            elif abs(cur) > rating:
                findings.append(Finding("warning", where, f"{abs(cur):.2f} A exceeds the "
                                        f"{allowed:g} degC IPC-2152 rating {rating:.2f} A "
                                        f"(est. rise {rise:.0f} degC).", abs(cur), rating, "A"))

        # --- loss map accumulation (bin cell centres into the coarse grid)
        jx = np.clip(((grid.xc() - lm_grid.x0) / lm_h).astype(int), 0, lm_grid.nx - 1)
        jy = np.clip(((grid.yc() - lm_grid.y0) / lm_h).astype(int), 0, lm_grid.ny - 1)
        flat_idx = (jy[:, None] * lm_grid.nx + jx[None, :]).ravel()
        for li in range(nl):
            loss_map[li] += np.bincount(flat_idx, sol.loss[li].ravel(),
                                        minlength=lm_grid.nx * lm_grid.ny).reshape(lm_grid.ny, lm_grid.nx)

        inj = sum(t["current"] for t in terms[net] if t["current"] > 0)
        nets_out[net] = {
            "ir_drop_v": ir, "ir_drop_frac": frac, "reference_v": ref,
            "supply_rail_v": rv or None,
            "max_voltage_spread_v": float(vc.max() - vc.min()) if vc.size else 0.0,
            "loss_w": sol.total_loss_w, "load_current_a": float(inj),
            "terminals_v": {k: (None if np.isnan(v) else v) for k, v in tv.items()},
            "terminal_currents_a": {tm["ep"]: sol.port_i[nm] for nm, tm in zip(term_names, terms[net])},
            "current_density": j_stats, "cell_mm": h,
            "mesh": {k: v for k, v in sol.info.items() if k != "imbalance_a"},
            "runtime_s": round(time.perf_counter() - t_net, 3),
        }

    # ---------------------------------------------------------------- loads
    loads_out = {}
    for name, li in load_info.items():
        vs = term_v.get((li["source_net"], li["source"]))
        vk = term_v.get((li["sink_net"], li["sink"]))
        rec = dict(li)
        if vs is not None and vk is not None and not (np.isnan(vs) or np.isnan(vk)):
            nominal = vknown.get(li["source_net"], None)
            nominal = None if nominal is None else nominal - vknown.get(li["sink_net"], 0.0)
            rec["voltage_at_load_v"] = vs - vk
            rec["nominal_v"] = nominal
            if nominal:
                rec["drop_frac"] = 1 - (vs - vk) / nominal
                if rec["drop_frac"] > opt["ir_drop_warn_frac"]:
                    findings.append(Finding("warning", f"load {name}", f"load sees "
                                            f"{vs - vk:.3f} V of nominal {nominal:g} V "
                                            f"({rec['drop_frac']*100:.1f}% copper drop, supply "
                                            "and return together).", vs - vk, None, "V"))
        loads_out[name] = rec

    # ---------------------------------------------------------------- output
    tracks_out.sort(key=lambda r: -(r["utilisation"] or 0))
    vias_out.sort(key=lambda r: -(r["utilisation"] or 0))
    ntr = len(tracks_out)
    data = {
        "nets": nets_out, "loads": loads_out,
        "vias": vias_out, "tracks": tracks_out[: opt["max_track_records"]],
        "tracks_total": ntr, "total_loss_w": total_loss,
        "loss_map": {
            "origin_mm": [lm_grid.x0, lm_grid.y0], "origin": [lm_grid.x0, lm_grid.y0],
            "cell_mm": lm_h, "nx": lm_grid.nx,
            "ny": lm_grid.ny, "units": "W per cell", "indexing": "values[layer][iy][ix], cell "
            "(iy,ix) spans x0+ix*cell..x0+(ix+1)*cell, y0+iy*cell..(+y down)",
            "layers": {cnames[li]: np.round(loss_map[li], 9).tolist() for li in range(nl)},
            "total_w": float(loss_map.sum()),
            "note": "via barrel loss is deposited in the upper layer of each barrel segment",
        },
        "grid": {"cell_mm": h, "supersample": ss},
        "skipped_nets_without_current": sorted(set(terms) - set(solve_nets)),
    }
    if not solve_nets:
        summary = "No net carries load current (define supplies and loads with REF.PIN endpoints)."
    else:
        worst = max(nets_out.items(), key=lambda kv: kv[1]["ir_drop_v"], default=None)
        nwarn = sum(f.severity == "warning" for f in findings)
        nerr = sum(f.severity == "error" for f in findings)
        summary = (f"Solved {len(nets_out)} net(s) at {h:.3g} mm cells: total copper loss "
                   f"{total_loss:.3g} W; worst IR drop {worst[1]['ir_drop_v']*1e3:.1f} mV on "
                   f"{worst[0]}; {nerr} error(s), {nwarn} warning(s).") if worst else "Nothing solved."
    ok = not any(f.severity == "error" for f in findings) and bool(nets_out or not solve_nets)
    return SimResult(
        sim="copper", ok=ok, summary=summary, findings=findings, data=data,
        assumptions=assumptions,
        uncertainty=("Resistance/IR drop: discretisation error <1-2% at default cells on the "
                     "analytic benchmarks, dominated in practice by copper thickness tolerance "
                     "(+/-10-20%) and plating thickness. Current ratings / temperature rises from "
                     "the IPC-2152 chart fit: +/-25% (board-dependent, conservative)."),
        engine=_engine(), runtime_s=round(time.perf_counter() - t_start, 3))


def _engine() -> dict:
    return {"name": "boardsim.copper 2.5D resistive mesh (finite volume) + lumped vias",
            "numpy": np.__version__, "scipy": scipy.__version__,
            "limits": "IPC-2152 chart fit (smps.us); IPC-2221 k=0.048/0.024"}


def _temperature_field(grid: Grid, nl: int, cnames, t0: float, load: LoadCase, board: Board,
                       opt: dict) -> np.ndarray:
    temp = np.full((nl, grid.ny, grid.nx), float(t0))
    if load.temperatures_c:
        xc, yc = grid.xc(), grid.yc()
        for ref, tc in load.temperatures_c.items():
            pads = [p for p in board.pads if p.ref == ref]
            if not pads:
                continue
            x0 = min(p.at[0] - p.size[0] / 2 for p in pads) - 1
            x1 = max(p.at[0] + p.size[0] / 2 for p in pads) + 1
            y0 = min(p.at[1] - p.size[1] / 2 for p in pads) - 1
            y1 = max(p.at[1] + p.size[1] / 2 for p in pads) + 1
            mx = (xc >= x0) & (xc <= x1)
            my = (yc >= y0) & (yc <= y1)
            m = my[:, None] & mx[None, :]
            temp[:, m] = np.maximum(temp[:, m], tc)
    tm = opt.get("temperature_map")
    if tm:
        ox, oy = tm.get("origin_mm", tm.get("origin", (0.0, 0.0)))
        c = float(tm["cell_mm"])
        layers = tm.get("layers")
        for li in range(nl):
            vals = layers.get(cnames[li]) if layers else tm.get("values_c")
            if vals is None:
                continue
            vals = np.asarray(vals, float)
            jx = np.floor((grid.xc() - ox) / c).astype(int)
            jy = np.floor((grid.yc() - oy) / c).astype(int)
            okx = (jx >= 0) & (jx < vals.shape[1])
            oky = (jy >= 0) & (jy < vals.shape[0])
            sub = vals[np.ix_(jy[oky], jx[okx])]
            blk = temp[li][np.ix_(oky, okx)]
            temp[li][np.ix_(oky, okx)] = np.where(np.isnan(sub), blk, sub)
    return temp
