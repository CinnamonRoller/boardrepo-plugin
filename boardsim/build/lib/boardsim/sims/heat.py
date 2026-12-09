"""Heat: steady-state board temperatures and component junction temperatures.

run(board, load, options) -> SimResult (contract in docs/DESIGN.md). Method, sources,
accuracy and limits: docs/notes/heat.md. Engine pieces:

* heat_grid.py   -- outline mask, copper coverage rasterisation, loss-map resampling
* heat_solver.py -- layered finite-volume solver with convection/radiation iteration
* convection.py  -- natural/forced convection correlations and radiation

Options (all optional):
  cell_mm          grid cell size (default: 0.5 mm, coarsened so a layer has <= ~60k cells)
  supersample      coverage supersampling per cell side (default 4)
  orientation      "horizontal" (default) | "vertical"
  emissivity       surface emissivity of both faces (default 0.9, solder mask)
  emissivity_top / emissivity_bottom, component_emissivity (default 0.9)
  edges            include edge convection/radiation (default True)
  radiation        include radiation (default True)
  h_top_w_m2k / h_bottom_w_m2k / h_edge_w_m2k   fixed convective h overrides
  loss_map         {"cell_mm": float, "origin": [x, y], "layers": {layer: 2D list W/cell}}
  map_max_cells    longest side of the downsampled temperature maps (default 48)
  map_decimals     rounding of map values (default 2)
  tj_margin_c      warn when Tj is within this of tj_max (default 10)
  board_max_c      warn when the board exceeds this (default 105, FR-4 / solder-mask MOT)
  theta_jb_from_ja_fraction  fallback theta_JB = f * theta_JA when only theta_JA is known (0.5)
"""
from __future__ import annotations

import math
import time
import warnings

import numpy as np

from ..model import (COPPER_K_W_MK, FR4_K_INPLANE_W_MK, FR4_K_THROUGH_W_MK, Board, Finding,
                     LoadCase, SimResult)
from .heat_grid import CoveragePainter, Grid, make_grid, outline_mask, resample_cells, \
    shape_weights
from .heat_solver import Boundary, LumpedNode, PlaneStack, solve_stack

ENGINE = {"heat": "boardsim layered finite-volume solver 0.1", "linear_solver": "scipy SuperLU + PCG"}
PASSIVE_KINDS = {"resistor", "capacitor", "inductor", "fuse", "connector"}
SEMI_KINDS = {"diode", "mosfet", "bjt", "regulator_linear", "regulator_buck", "mcu", "ic", "led"}
DEFAULT_TJ_MAX_C = 125.0
MIN_DRILL_MM = 0.05       # drills below this are treated as missing ...
DEFAULT_DRILL_MM = 0.3    # ... and replaced by this


# ------------------------------------------------------------------ stack building

def _dielectric_k(layer) -> tuple[float, float]:
    """(in-plane, through-plane) conductivity of a dielectric layer."""
    k_th = layer.k_w_mk if layer.k_w_mk is not None else FR4_K_THROUGH_W_MK
    if layer.k_inplane_w_mk is not None:
        k_in = layer.k_inplane_w_mk
    else:
        k_in = layer.k_w_mk if layer.k_w_mk is not None else FR4_K_INPLANE_W_MK
    return k_in, k_th


def _copper_names(board: Board) -> list[str]:
    return [l.name for l in board.stackup if l.kind == "copper"]


def _resolve_layers(names: list[str], cu: list[str]) -> list[str]:
    """Map pad/via layer names (incl. "*.Cu", "F&B.Cu") to the board's copper layer names."""
    out: list[str] = []
    for n in names:
        if n in ("*.Cu", "*") or n.startswith("*."):
            out.extend(cu)
        elif n == "F&B.Cu":
            out.extend([cu[0], cu[-1]])
        elif n in cu:
            out.append(n)
        elif n == "F.Cu" and cu:
            out.append(cu[0])
        elif n == "B.Cu" and cu:
            out.append(cu[-1])
    seen = []
    for n in out:
        if n not in seen:
            seen.append(n)
    return seen


def build_stack(board: Board, cell_mm: float, ss: int = 4):
    """Rasterise a Board into a PlaneStack.

    Returns (stack, info) where info has plane kinds, copper plane index by layer name,
    coverage maps and via counts."""
    grid = make_grid(board.outline, cell_mm)
    mask = outline_mask(grid, board.outline)
    A = (grid.dx * 1e-3) ** 2
    stk = board.stackup
    if not stk:
        raise ValueError("board has an empty stackup")
    cu_names = _copper_names(board)
    # plane list: (name, kind, copper layer or None)
    planes: list[dict] = []
    if stk[0].kind == "dielectric" or not cu_names:
        planes.append({"name": "top_surface", "kind": "surface", "layer": None, "idx": -1})
    for i, l in enumerate(stk):
        if l.kind == "copper":
            planes.append({"name": l.name, "kind": "copper", "layer": l, "idx": i})
    if stk[-1].kind == "dielectric" or not cu_names:
        planes.append({"name": "bottom_surface", "kind": "surface", "layer": None,
                       "idx": len(stk)})
    P = len(planes)
    # positions (stack index) for gaps: dielectrics between consecutive planes
    def dielectrics_between(a, b):
        lo = planes[a]["idx"]
        hi = planes[b]["idx"]
        return [l for l in stk[max(lo + 1, 0):min(hi, len(stk))] if l.kind == "dielectric"]

    # coverage per copper plane
    coverage: dict[str, np.ndarray] = {}
    painters = {p["name"]: CoveragePainter(grid, ss) for p in planes if p["kind"] == "copper"}
    for t in board.tracks:
        for ln in _resolve_layers([t.layer], cu_names):
            painters[ln].capsule(t.start, t.end, t.width_mm)
    for z in board.zones:
        for ln in _resolve_layers([z.layer], cu_names):
            painters[ln].polygon(z.outline, z.holes)
    for pd in board.pads:
        lays = cu_names if pd.drill_mm else _resolve_layers(pd.layers, cu_names)
        for ln in lays:
            painters[ln].pad(pd.at, pd.size, pd.shape)
    plane_of = {p["name"]: i for i, p in enumerate(planes)}
    for v in board.vias:
        span = _via_span(v.layers, cu_names)
        for ln in span:
            painters[ln].circle(v.at, v.diameter_mm)
    for name, pnt in painters.items():
        coverage[name] = pnt.coverage()
    # sheet conductance per plane
    kt = []
    edge_t = []
    for i, p in enumerate(planes):
        half_d = 0.0
        t_share = 0.0
        for j in (i - 1, i + 1):
            if 0 <= j < P:
                a, b = (j, i) if j < i else (i, j)
                for d in dielectrics_between(a, b):
                    k_in, _ = _dielectric_k(d)
                    half_d += 0.5 * k_in * d.thickness_mm * 1e-3
                    t_share += 0.5 * d.thickness_mm * 1e-3
        if p["kind"] == "copper":
            l = p["layer"]
            k_cu = l.k_w_mk if l.k_w_mk is not None else COPPER_K_W_MK
            t = l.thickness_mm * 1e-3
            c = coverage[p["name"]]
            k_fill = FR4_K_INPLANE_W_MK
            arr = c * k_cu * t + (1 - c) * k_fill * t + half_d
            t_share += t
        else:
            arr = np.full(grid.shape, half_d)
        kt.append(arr)
        edge_t.append(t_share)
    # through-plane conductance per gap
    gz = []
    for i in range(P - 1):
        r = 0.0          # area resistance m^2K/W
        length = 0.0
        for j in (i, i + 1):
            p = planes[j]
            if p["kind"] == "copper":
                l = p["layer"]
                k_cu = l.k_w_mk if l.k_w_mk is not None else COPPER_K_W_MK
                r += 0.5 * l.thickness_mm * 1e-3 / k_cu
                length += 0.5 * l.thickness_mm * 1e-3
        for d in dielectrics_between(i, i + 1):
            _, k_th = _dielectric_k(d)
            r += d.thickness_mm * 1e-3 / k_th
            length += d.thickness_mm * 1e-3
        g = np.full(grid.shape, A / r if r > 0 else 1e3)
        gz.append((g, length))
    # via / plated-hole barrels
    n_barrels = 0
    barrels = [(v.at, v.drill_mm, v.plating_mm, _via_span(v.layers, cu_names)) for v in board.vias]
    barrels += [(pd.at, pd.drill_mm, 0.025, cu_names) for pd in board.pads if pd.drill_mm]
    gz_maps = [g.copy() for g, _ in gz]
    for at, drill, plating, span in barrels:
        if not span or drill is None:
            continue
        if drill < MIN_DRILL_MM:          # missing / bogus drill data -> default barrel
            drill = DEFAULT_DRILL_MM
        idxs = [plane_of[s] for s in span if s in plane_of]
        if len(idxs) < 2:
            continue
        lo, hi = min(idxs), max(idxs)
        ro = 0.5 * drill * 1e-3
        ri = max(0.0, ro - plating * 1e-3)
        a_b = math.pi * (ro * ro - ri * ri)
        iy, ix = grid.cell_of(*at)
        if not mask[iy, ix]:
            continue
        for gap in range(lo, hi):
            gz_maps[gap][iy, ix] += COPPER_K_W_MK * a_b / gz[gap][1]
        n_barrels += 1
    stack = PlaneStack(grid=grid, mask=mask, names=[p["name"] for p in planes], kt=kt,
                       gz=gz_maps, edge_t_m=edge_t)
    info = {"planes": planes, "plane_of": plane_of, "coverage": coverage, "barrels": n_barrels,
            "copper_names": cu_names}
    return stack, info


def _via_span(layers, cu_names):
    if not cu_names:
        return []
    a, b = layers if layers else (cu_names[0], cu_names[-1])
    ra = _resolve_layers([a], cu_names)
    rb = _resolve_layers([b], cu_names)
    if not ra or not rb:
        return list(cu_names)
    ia, ib = cu_names.index(ra[0]), cu_names.index(rb[0])
    lo, hi = min(ia, ib), max(ia, ib)
    return cu_names[lo:hi + 1]


# ------------------------------------------------------------------ components

def component_power(board: Board, load: LoadCase, ref: str) -> float:
    ov = load.overrides.get(ref, {})
    if "power_w" in ov:
        return float(ov["power_w"])
    if ref in load.dissipation_w:
        return float(load.dissipation_w[ref])
    c = board.component(ref)
    return float(c.params.get("power_w", 0.0) or 0.0)


def _body_size(comp, pads) -> tuple[float, float]:
    bs = comp.params.get("body_size_mm")
    if bs:
        w, h = float(bs[0]), float(bs[1])
        if abs(comp.rotation_deg) % 180 == 90:
            w, h = h, w
        return w, h
    if pads:
        xs = [p.at[0] for p in pads]
        ys = [p.at[1] for p in pads]
        w = max(xs) - min(xs)
        h = max(ys) - min(ys)
        # pads sit at the body edges for most SMD parts; keep a minimum
        return max(w, 1.0), max(h, 1.0)
    return 2.0, 2.0


def _footprint_weights(grid: Grid, comp, pads, ss) -> np.ndarray:
    shapes = [("pad", p.at, p.size, p.shape) for p in pads]
    if not shapes:
        w, h = _body_size(comp, pads)
        shapes = [("rect", comp.at, (w, h))]
    wts = shape_weights(grid, shapes, ss)
    if wts.sum() <= 0:   # smaller than resolvable: centre cell
        iy, ix = grid.cell_of(*comp.at)
        wts[iy, ix] = 1.0
    return wts


def _component_models(board, load, stack, info, opts):
    """Build lumped nodes / direct sources for every dissipating component."""
    grid, mask = stack.grid, stack.mask
    P = stack.n_planes
    ss = int(opts.get("supersample", 4))
    frac = float(opts.get("theta_jb_from_ja_fraction", 0.5))
    eps_c = float(opts.get("component_emissivity", 0.9))
    q_direct = [np.zeros(grid.shape) for _ in range(P)]
    nodes: list[LumpedNode] = []
    models: dict[str, dict] = {}
    pads_by_ref: dict[str, list] = {}
    for pd in board.pads:
        pads_by_ref.setdefault(pd.ref, []).append(pd)
    for comp in board.components:
        pw = component_power(board, load, comp.ref)
        prm = comp.params
        th_jb = prm.get("theta_jb_c_w")
        th_jc = prm.get("theta_jc_c_w")
        th_ja = prm.get("theta_ja_c_w")
        if pw == 0 and not (th_jb or th_jc or th_ja):
            continue
        plane = 0 if comp.side == "top" else P - 1
        pads = pads_by_ref.get(comp.ref, [])
        wts = _footprint_weights(grid, comp, pads, ss) * mask
        if wts.sum() <= 0:
            # part outside the board mask: snap to nearest board cell
            from scipy import ndimage
            _, (iy_, ix_) = ndimage.distance_transform_edt(~mask, return_indices=True)
            iy, ix = grid.cell_of(*comp.at)
            wts = np.zeros(grid.shape)
            wts[iy_[iy, ix], ix_[iy, ix]] = 1.0
        wn = wts / wts.sum()
        kind = prm.get("kind", "")
        model = {"power_w": pw, "plane": stack.names[plane], "weights": wn, "kind": kind}
        bw, bh = _body_size(comp, pads)
        if th_jb is None and th_ja is not None and kind not in PASSIVE_KINDS:
            th_jb_eff = frac * float(th_ja)
            model["model"] = f"theta_JB fallback = {frac:g} x theta_JA"
        elif th_jb is not None:
            th_jb_eff = float(th_jb)
            model["model"] = "theta_JB + theta_JC(top)" if th_jc else "theta_JB"
        else:
            th_jb_eff = None
            model["model"] = "heat into board at footprint (no package data)"
        if th_jb_eff is None or th_jb_eff <= 0:
            q_direct[plane] += pw * wn
        else:
            jn = LumpedNode(name=f"{comp.ref}:j", q_w=pw,
                            board_links=[(plane, wn / th_jb_eff)])
            nodes.append(jn)
            model["theta_jb_c_w"] = th_jb_eff
            if th_jc:
                area = bw * bh * 1e-6
                cn = LumpedNode(name=f"{comp.ref}:c", conv_area_m2=area,
                                conv_char_len_m=area / (2 * (bw + bh) * 1e-3), emissivity=eps_c)
                jn.node_links.append((cn.name, 1.0 / float(th_jc)))
                nodes.append(cn)
                model["theta_jc_c_w"] = float(th_jc)
                model["body_mm"] = [bw, bh]
        if th_ja is not None:
            model["theta_ja_c_w"] = float(th_ja)
        models[comp.ref] = model
    return q_direct, nodes, models


# ------------------------------------------------------------------ outputs

def downsample(arr: np.ndarray, max_cells: int, decimals: int = 2) -> tuple[list, float]:
    ny, nx = arr.shape
    f = max(1, int(math.ceil(max(nx, ny) / max_cells)))
    py, px = (-ny) % f, (-nx) % f
    a = np.pad(arr, ((0, py), (0, px)), constant_values=np.nan)
    a = a.reshape(a.shape[0] // f, f, a.shape[1] // f, f)
    with np.errstate(invalid="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        m = np.nanmean(a, axis=(1, 3))
    out = [[None if not np.isfinite(v) else round(float(v), decimals) for v in row] for row in m]
    return out, f


def _auto_cell(board: Board) -> float:
    pts = np.asarray(board.outline, dtype=float)
    ext = pts.max(axis=0) - pts.min(axis=0)
    return max(0.5, math.sqrt(float(ext[0] * ext[1]) / 60000.0))


def run(board: Board, load: LoadCase, options: dict | None = None) -> SimResult:
    t0 = time.perf_counter()
    opts = dict(options or {})
    try:
        cell = float(opts.get("cell_mm") or _auto_cell(board))
        stack, info = build_stack(board, cell, int(opts.get("supersample", 4)))
        grid, mask = stack.grid, stack.mask
        P = stack.n_planes
        q_direct, nodes, models = _component_models(board, load, stack, info, opts)
        q_planes = [q.copy() for q in q_direct]
        loss_note = None
        lm = opts.get("loss_map")
        if lm:
            moved_total = 0.0
            for lname, arr in (lm.get("layers") or {}).items():
                pname = _resolve_layers([lname], info["copper_names"])
                if not pname or pname[0] not in info["plane_of"]:
                    raise ValueError(f"loss_map layer {lname!r} is not a copper layer")
                res, moved = resample_cells(np.asarray(arr, float), lm.get("origin", [0, 0]),
                                            float(lm["cell_mm"]), grid, mask)
                q_planes[info["plane_of"][pname[0]]] += res
                moved_total += moved
            loss_note = f"copper loss map: {sum(float(np.sum(a)) for a in lm['layers'].values()):.3g} W" \
                        + (f" ({moved_total:.3g} W outside outline moved to nearest board cell)"
                           if moved_total > 1e-9 else "")
        eps = float(opts.get("emissivity", 0.9))
        bc = Boundary(
            ambient_c=load.ambient_c, airflow_m_s=load.airflow_m_s,
            orientation=opts.get("orientation", "horizontal"),
            emissivity_top=float(opts.get("emissivity_top", eps)),
            emissivity_bottom=float(opts.get("emissivity_bottom", eps)),
            edges=bool(opts.get("edges", True)), radiation=bool(opts.get("radiation", True)),
            h_top=opts.get("h_top_w_m2k"), h_bottom=opts.get("h_bottom_w_m2k"),
            h_edge=opts.get("h_edge_w_m2k"))
        sol = solve_stack(stack, q_planes, nodes, bc)
    except Exception as e:  # engine failure -> ok=False, never raise
        return SimResult(sim="heat", ok=False, summary=f"Heat solver failed: {e}",
                         engine=dict(ENGINE), runtime_s=time.perf_counter() - t0,
                         uncertainty="n/a", assumptions=[])
    return _report(board, load, opts, stack, info, models, sol, bc, loss_note, t0)


def _report(board, load, opts, stack, info, models, sol, bc, loss_note, t0) -> SimResult:
    findings: list[Finding] = []
    ta = load.ambient_c
    margin = float(opts.get("tj_margin_c", 10.0))
    comps = {}
    for ref, m in models.items():
        plane = stack.names.index(m["plane"])
        tmap = sol.t_planes[plane]
        tb = float(np.nansum(np.nan_to_num(tmap) * m["weights"]))
        tj = sol.t_nodes.get(f"{ref}:j", tb)
        tc = sol.t_nodes.get(f"{ref}:c")
        comp = board.component(ref)
        tjmax = comp.params.get("tj_max_c")
        assumed_max = False
        if tjmax is None and m["kind"] in SEMI_KINDS:
            tjmax, assumed_max = DEFAULT_TJ_MAX_C, True
        entry = {"power_w": m["power_w"], "tj_c": round(tj, 3), "board_under_c": round(tb, 3),
                 "case_top_c": None if tc is None else round(tc, 3), "model": m["model"],
                 "layer": m["plane"], "tj_max_c": tjmax, "tj_max_assumed": assumed_max}
        if "theta_ja_c_w" in m:
            entry["tj_datasheet_theta_ja_c"] = round(ta + m["power_w"] * m["theta_ja_c_w"], 3)
        if m["power_w"] > 0 and tj is not None:
            entry["theta_ja_effective_c_w"] = round((tj - ta) / m["power_w"], 3)
        if tjmax is not None:
            entry["margin_c"] = round(float(tjmax) - tj, 3)
            if tj > tjmax:
                findings.append(Finding("error", ref, f"junction {tj:.1f} degC exceeds Tj max "
                                        f"{tjmax:.0f} degC", tj, float(tjmax), "degC"))
            elif tj > tjmax - margin:
                findings.append(Finding("warning", ref, f"junction {tj:.1f} degC within {margin:g} "
                                        f"degC of Tj max {tjmax:.0f} degC", tj, float(tjmax), "degC"))
        if "fallback" in m["model"]:
            findings.append(Finding("info", ref, "only theta_JA known: theta_JB estimated as "
                                    f"{opts.get('theta_jb_from_ja_fraction', 0.5)} x theta_JA; "
                                    "junction temperature uncertain (+/-50% of rise)"))
        comps[ref] = entry
    layers = {}
    for name, t in zip(stack.names, sol.t_planes):
        layers[name] = {"max_c": round(float(np.nanmax(t)), 3), "min_c": round(float(np.nanmin(t)), 3),
                        "mean_c": round(float(np.nanmean(t)), 3)}
    bmax = max(v["max_c"] for v in layers.values())
    board_limit = float(opts.get("board_max_c", 105.0))
    if bmax > board_limit:
        iy, ix = np.unravel_index(np.argmax(np.nan_to_num(np.max(np.stack(sol.t_planes), axis=0), nan=-1e9)),
                                  stack.grid.shape)
        xc, yc = stack.grid.centers()
        findings.append(Finding("warning", f"board at ({xc[ix]:.1f}, {yc[iy]:.1f}) mm",
                                f"board reaches {bmax:.1f} degC (> {board_limit:g} degC)",
                                bmax, board_limit, "degC"))
    maps = {}
    mx = int(opts.get("map_max_cells", 48))
    for name, t in zip(stack.names, sol.t_planes):
        arr, f = downsample(t, mx, int(opts.get("map_decimals", 2)))
        maps[name] = arr
    p_in, p_out = sol.power_in_w, sol.power_out_w
    rel = abs(p_out - p_in) / p_in if p_in > 0 else 0.0
    if not sol.converged:
        findings.append(Finding("warning", "solver", "convection/radiation iteration did not "
                                "converge to 0.001 degC"))
    hot = max(comps.items(), key=lambda kv: kv[1]["tj_c"]) if comps else None
    summary = (f"Board {bmax:.1f} degC max at {ta:g} degC ambient, {p_in:.2f} W total"
               + (f"; hottest part {hot[0]} Tj {hot[1]['tj_c']:.1f} degC." if hot else "."))
    data = {
        "components": comps,
        "layers": layers,
        "board_max_c": bmax,
        "maps": {"cell_mm": stack.grid.dx * downsample(sol.t_planes[0], mx)[1],
                 "origin_mm": [stack.grid.x0, stack.grid.y0], "layers": maps},
        "heat_paths_w": {k: round(v, 6) for k, v in sol.heat_paths_w.items()},
        "h_w_m2k": {k: (round(float(v), 4) if not isinstance(v, dict) else
                        {a: round(float(b), 4) for a, b in v.items()}) for k, v in sol.h.items()},
        "energy_balance": {"power_in_w": p_in, "power_out_w": p_out, "rel_error": rel},
        "grid": {**stack.grid.to_dict(), "planes": stack.names, "via_barrels": info["barrels"],
                 "iterations": sol.iterations, "converged": sol.converged,
                 "unknowns": sol.solve_info["unknowns"]},
    }
    assumptions = [
        f"steady state, {bc.orientation} board in open {'still air' if load.airflow_m_s <= 0 else f'air at {load.airflow_m_s:g} m/s'}"
        f" at {ta:g} degC; radiation to surroundings at ambient (emissivity {bc.emissivity_top:g}/{bc.emissivity_bottom:g})",
        "natural convection from plate correlations using face-mean temperature (no enclosure, no neighbouring boards)",
        "copper conductivity 385 W/mK; FR-4 0.8 (in-plane) / 0.3 (through-plane) W/mK unless the stackup overrides",
        "partial copper coverage per cell treated as isotropic mixture; via barrels as copper shunts",
        "junction = theta_JB to board under pads (+ theta_JC to a convecting case top when given); "
        "parts without package data dissipate straight into the board at their pads",
        "component bodies do not shade the board surface beneath them",
        f"grid {stack.grid.dx:g} mm cells",
    ]
    if loss_note:
        assumptions.append(loss_note)
    return SimResult(
        sim="heat", ok=not any(f.severity == "error" for f in findings), summary=summary,
        findings=findings, data=data, assumptions=assumptions,
        uncertainty="junction rise above ambient: tends to read LOW, real rise likely "
                    "-5% to +30% of the reported value (JEDEC theta_JA validation: model "
                    "under-predicts by 9-17%, see docs/notes/heat.md); board rise +/-20% "
                    "(convection correlations)",
        engine=dict(ENGINE), runtime_s=time.perf_counter() - t0)


__all__ = ["run", "build_stack", "component_power", "downsample"]
