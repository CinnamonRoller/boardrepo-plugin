"""Layered finite-volume steady-state thermal solver for a PCB ("2.5D").

Model
-----
* The board is a stack of *planes* (one per copper layer, plus a bare "surface" plane when the
  stack starts/ends with dielectric). Each plane is a 2D grid of square cells (Grid).
* In-plane conduction: each cell carries a sheet conductance ``kt`` = sum(k_i * t_i) [W/K]
  (copper share by coverage + its share of the neighbouring dielectric). Conductance between
  neighbouring cells is the series (harmonic) combination of the two half-cells, which for
  square cells is G = 2 kt1 kt2 / (kt1 + kt2).
* Through-plane: ``gz[p]`` [W/K per cell] couples plane p to p+1 (dielectric in series,
  plus via barrels in parallel).
* Lumped nodes (component junctions / cases) attach to board cells with given conductances,
  to each other, and optionally to ambient through a convecting/radiating area.
* Boundary: convection (correlations in boardsim.convection, h from face-mean temperature)
  and radiation (exact secant h per cell) from top face, bottom face and edges.
  Non-linear in T -> fixed-point iteration on h. The first matrix is factorised (sparse LU in
  a nested-dissection ordering); later iterations use preconditioned CG with that LU.

Everything here is SI except the Grid (mm). Public functions: build_matrix, solve_stack.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as spla

from .. import convection as cv
from .heat_grid import Grid


@dataclass
class PlaneStack:
    grid: Grid
    mask: np.ndarray                    # (ny, nx) bool, board cells
    names: list[str]                    # plane names, top to bottom
    kt: list[np.ndarray]                # per plane (ny, nx) sheet conductance k*t [W/K]
    gz: list[np.ndarray]                # per plane gap (P-1 entries), (ny, nx) [W/K]
    edge_t_m: list[float]               # thickness share of each plane for edge convection [m]

    @property
    def n_planes(self) -> int:
        return len(self.kt)


@dataclass
class LumpedNode:
    """An extra thermal node (e.g. a component junction or case top)."""
    name: str
    q_w: float = 0.0
    board_links: list[tuple[int, np.ndarray]] = field(default_factory=list)  # (plane, G map W/K)
    node_links: list[tuple[str, float]] = field(default_factory=list)        # (other, G W/K)
    conv_area_m2: float = 0.0           # area convecting + radiating to ambient
    conv_char_len_m: float = 0.0        # A/P of that area
    emissivity: float = 0.9
    g_amb_w_k: float = 0.0              # extra fixed conductance to ambient


@dataclass
class Boundary:
    ambient_c: float = 25.0
    airflow_m_s: float = 0.0
    orientation: str = "horizontal"     # "horizontal" | "vertical"
    emissivity_top: float = 0.9
    emissivity_bottom: float = 0.9
    edges: bool = True
    radiation: bool = True
    surroundings_c: float | None = None  # radiation sink temperature (default ambient)
    h_top: float | None = None           # fixed convective h overrides (W/m^2K)
    h_bottom: float | None = None
    h_edge: float | None = None
    h_nodes: float | None = None
    char_len_m: float | None = None      # A/P of the board (computed from the mask if None)
    height_m: float | None = None        # vertical extent when orientation="vertical"
    flow_len_m: float | None = None      # length along the airflow


@dataclass
class StackSolution:
    t_planes: list[np.ndarray]          # degC, NaN outside the board
    t_nodes: dict[str, float]
    h: dict[str, float]                 # convective h used (W/m^2K) + mean radiative h
    heat_paths_w: dict[str, float]
    power_in_w: float
    power_out_w: float
    iterations: int
    converged: bool
    solve_info: dict


# ------------------------------------------------------------------ ordering

def nested_dissection_order(ny: int, nx: int, leaf: int = 64) -> np.ndarray:
    """Flat cell indices of an ny x nx grid in nested-dissection order (separators last)."""
    out: list[np.ndarray] = []

    def rec(y0, y1, x0, x1):
        h, w = y1 - y0, x1 - x0
        if h <= 0 or w <= 0:
            return
        if h * w <= leaf or (h <= 2 and w <= 2):
            yy, xx = np.mgrid[y0:y1, x0:x1]
            out.append((yy * nx + xx).ravel())
            return
        if w >= h:
            m = x0 + w // 2
            rec(y0, y1, x0, m)
            rec(y0, y1, m + 1, x1)
            out.append(np.arange(y0, y1) * nx + m)
        else:
            m = y0 + h // 2
            rec(y0, m, x0, x1)
            rec(m + 1, y1, x0, x1)
            out.append(m * nx + np.arange(x0, x1))

    rec(0, ny, 0, nx)
    return np.concatenate(out)


# ------------------------------------------------------------------ assembly

@dataclass
class _System:
    K: sp.csr_matrix                    # conduction Laplacian (no boundary)
    pos: np.ndarray                     # (ny*nx,) rank of each active cell, -1 outside
    n_cells: int
    n_planes: int
    node_names: list[str]
    face_area_m2: float                 # one cell face
    edge_sides: np.ndarray              # (n_cells,) number of exposed sides, rank order
    cell_flat: np.ndarray               # (n_cells,) flat cell index of each rank

    def uidx(self, plane: int, rank) -> np.ndarray:
        return np.asarray(rank) * self.n_planes + plane

    @property
    def n_board(self) -> int:
        return self.n_cells * self.n_planes

    @property
    def n(self) -> int:
        return self.n_board + len(self.node_names)


def _harm(a, b):
    s = a + b
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(s > 0, 2.0 * a * b / np.where(s > 0, s, 1.0), 0.0)


def build_matrix(stack: PlaneStack, nodes: list[LumpedNode]) -> _System:
    g = stack.grid
    ny, nx = g.shape
    P = stack.n_planes
    mask = stack.mask
    order = nested_dissection_order(ny, nx)
    order = order[mask.ravel()[order]]
    pos = -np.ones(ny * nx, dtype=np.int64)
    pos[order] = np.arange(order.size)
    n_cells = order.size
    posg = pos.reshape(ny, nx)
    rows, cols, vals = [], [], []

    def link(ua, ub, gv):
        keep = gv > 0
        rows.append(ua[keep]); cols.append(ub[keep]); vals.append(gv[keep])

    for p in range(P):
        kt = stack.kt[p]
        # x neighbours
        both = mask[:, :-1] & mask[:, 1:]
        gv = _harm(kt[:, :-1], kt[:, 1:])[both]
        link(posg[:, :-1][both] * P + p, posg[:, 1:][both] * P + p, gv)
        both = mask[:-1, :] & mask[1:, :]
        gv = _harm(kt[:-1, :], kt[1:, :])[both]
        link(posg[:-1, :][both] * P + p, posg[1:, :][both] * P + p, gv)
    for p in range(P - 1):
        gz = stack.gz[p][mask]
        r = posg[mask]
        link(r * P + p, r * P + p + 1, gz)
    names = [nd.name for nd in nodes]
    nb = n_cells * P
    for j, nd in enumerate(nodes):
        u = nb + j
        for plane, gmap in nd.board_links:
            m = (gmap > 0) & mask
            if not m.any():
                continue
            r = posg[m]
            link(np.full(r.size, u), r * P + plane, gmap[m])
        for other, gv in nd.node_links:
            if gv > 0:
                k = names.index(other)
                link(np.array([u]), np.array([nb + k]), np.array([gv]))
    r = np.concatenate(rows) if rows else np.zeros(0, int)
    c = np.concatenate(cols) if cols else np.zeros(0, int)
    v = np.concatenate(vals) if vals else np.zeros(0)
    n = nb + len(nodes)
    diag = np.bincount(r, v, n) + np.bincount(c, v, n)
    K = sp.coo_matrix((np.concatenate([-v, -v, diag]),
                       (np.concatenate([r, c, np.arange(n)]),
                        np.concatenate([c, r, np.arange(n)]))), shape=(n, n)).tocsr()
    # exposed sides per cell for edge convection
    pad = np.pad(mask, 1, constant_values=False)
    sides = (4 - (pad[:-2, 1:-1].astype(int) + pad[2:, 1:-1] + pad[1:-1, :-2] + pad[1:-1, 2:]))
    edge_sides = sides.ravel()[order].astype(float)
    return _System(K=K, pos=pos, n_cells=n_cells, n_planes=P, node_names=names,
                   face_area_m2=(g.dx * 1e-3) ** 2, edge_sides=edge_sides, cell_flat=order)


# ------------------------------------------------------------------ boundary conductances

def _board_geometry(stack: PlaneStack, bc: Boundary) -> tuple[float, float, float]:
    g = stack.grid
    dx = g.dx * 1e-3
    area = stack.mask.sum() * dx * dx
    m = stack.mask
    perim = (4 * m.sum() - 2 * ((m[:, 1:] & m[:, :-1]).sum() + (m[1:, :] & m[:-1, :]).sum())) * dx
    ys, xs = np.nonzero(stack.mask)
    ext_x = (xs.max() - xs.min() + 1) * dx
    ext_y = (ys.max() - ys.min() + 1) * dx
    # staircase perimeter overestimates diagonal edges by up to 4/pi; fine for A/P
    lc = bc.char_len_m if bc.char_len_m else area / perim
    height = bc.height_m if bc.height_m else ext_y
    flow = bc.flow_len_m if bc.flow_len_m else ext_x
    return lc, height, flow


def _boundary_vector(sys_: _System, stack: PlaneStack, nodes: list[LumpedNode], bc: Boundary,
                     theta: np.ndarray, geom) -> tuple[np.ndarray, dict, dict]:
    """Return (B, h_info, parts) where B is the boundary conductance per unknown (W/K) and
    parts maps path name -> conductance vector (for heat-path accounting)."""
    P = sys_.n_planes
    nc = sys_.n_cells
    ta = bc.ambient_c
    tsur = ta if bc.surroundings_c is None else bc.surroundings_c
    lc, height, flow = geom
    A = sys_.face_area_m2
    tb = theta[:sys_.n_board].reshape(nc, P) + ta
    top_t, bot_t = tb[:, 0], tb[:, P - 1]

    def hconv(face, t_mean, fixed):
        if fixed is not None:
            return float(fixed)
        return cv.plate_face_h(t_mean, ta, face=face, orientation=bc.orientation,
                               char_len_horizontal_m=lc, height_m=height, flow_len_m=flow,
                               airflow_m_s=bc.airflow_m_s)

    h_top = hconv("top", float(top_t.mean()), bc.h_top)
    h_bot = hconv("bottom", float(bot_t.mean()), bc.h_bottom)
    parts: dict[str, np.ndarray] = {}
    n = sys_.n

    def vec(idx, g):
        v = np.zeros(n)
        np.add.at(v, idx, g)
        return v

    ranks = np.arange(nc)
    parts["top_convection"] = vec(ranks * P, np.full(nc, h_top * A))
    parts["bottom_convection"] = vec(ranks * P + P - 1, np.full(nc, h_bot * A))
    hr_top_mean = hr_bot_mean = 0.0
    if bc.radiation:
        hr_t = cv.h_radiation(top_t, tsur, bc.emissivity_top)
        hr_b = cv.h_radiation(bot_t, tsur, bc.emissivity_bottom)
        parts["top_radiation"] = vec(ranks * P, hr_t * A)
        parts["bottom_radiation"] = vec(ranks * P + P - 1, hr_b * A)
        hr_top_mean, hr_bot_mean = float(hr_t.mean()), float(hr_b.mean())
    h_edge = 0.0
    if bc.edges:
        es = sys_.edge_sides
        ecells = es > 0
        t_edge = float(tb[ecells].mean()) if ecells.any() else ta
        h_edge = hconv("edge", t_edge, bc.h_edge)
        dxm = stack.grid.dx * 1e-3
        ge = np.zeros(n)
        gr = np.zeros(n)
        for p in range(P):
            area = es * dxm * stack.edge_t_m[p]
            ge[ranks * P + p] += h_edge * area
            if bc.radiation:
                eps = 0.5 * (bc.emissivity_top + bc.emissivity_bottom)
                gr[ranks * P + p] += cv.h_radiation(tb[:, p], tsur, eps) * area
        parts["edge_convection"] = ge
        if bc.radiation:
            parts["edge_radiation"] = gr
    # lumped nodes
    gn = np.zeros(n)
    gnr = np.zeros(n)
    h_nodes = {}
    for j, nd in enumerate(nodes):
        u = sys_.n_board + j
        gn[u] += nd.g_amb_w_k
        if nd.conv_area_m2 > 0:
            t = float(theta[u]) + ta
            if bc.h_nodes is not None:
                hc = bc.h_nodes
            else:
                hc = cv.plate_face_h(t, ta, face="top", orientation=bc.orientation,
                                     char_len_horizontal_m=max(nd.conv_char_len_m, 1e-4),
                                     height_m=max(nd.conv_char_len_m, 1e-4) * 4,
                                     flow_len_m=max(nd.conv_char_len_m, 1e-4) * 4,
                                     airflow_m_s=bc.airflow_m_s)
            gn[u] += hc * nd.conv_area_m2
            if bc.radiation:
                gnr[u] += float(cv.h_radiation(t, tsur, nd.emissivity)) * nd.conv_area_m2
            h_nodes[nd.name] = hc
    parts["component_convection"] = gn
    if bc.radiation:
        parts["component_radiation"] = gnr
    B = sum(parts.values())
    info = {"top_convection_w_m2k": h_top, "bottom_convection_w_m2k": h_bot,
            "edge_convection_w_m2k": h_edge, "top_radiation_mean_w_m2k": hr_top_mean,
            "bottom_radiation_mean_w_m2k": hr_bot_mean,
            "char_len_mm": lc * 1e3}
    return B, info, {"parts": parts, "h_nodes": h_nodes}


# ------------------------------------------------------------------ solve

def solve_stack(stack: PlaneStack, q_planes: list[np.ndarray], nodes: list[LumpedNode] | None,
                bc: Boundary, tol_c: float = 1e-3, max_iter: int = 60,
                direct_limit: int = 40000) -> StackSolution:
    """Solve steady state. q_planes: W per cell per plane (ny, nx). Returns StackSolution."""
    t0 = time.perf_counter()
    nodes = nodes or []
    if bc.surroundings_c is not None and bc.surroundings_c != bc.ambient_c:
        raise NotImplementedError("radiation surroundings != ambient not supported yet")
    sys_ = build_matrix(stack, nodes)
    P, nc = sys_.n_planes, sys_.n_cells
    n = sys_.n
    q = np.zeros(n)
    for p in range(P):
        qp = np.asarray(q_planes[p], dtype=float) if p < len(q_planes) and q_planes[p] is not None \
            else np.zeros(stack.grid.shape)
        lost = float(qp[~stack.mask].sum())
        if abs(lost) > 1e-12:
            raise ValueError(f"plane {p}: {lost} W of source outside the board mask")
        q[np.arange(nc) * P + p] += qp.ravel()[sys_.cell_flat]
    for j, nd in enumerate(nodes):
        q[sys_.n_board + j] += nd.q_w
    p_in = float(q.sum())
    geom = _board_geometry(stack, bc)
    # initial guess: lumped board at h = 10 W/m^2K both faces
    area = nc * sys_.face_area_m2
    theta = np.full(n, max(p_in, 0.0) / (10.0 * 2 * area) if area > 0 else 0.0)
    t_build = time.perf_counter() - t0
    lu = None
    it = 0
    converged = False
    n_cg = 0
    n_fact = 0
    B = parts = info = None
    for it in range(1, max_iter + 1):
        B, info, extra = _boundary_vector(sys_, stack, nodes, bc, theta, geom)
        A = (sys_.K + sp.diags(B)).tocsc()
        if n <= direct_limit:
            new = spla.spsolve(A, q, permc_spec="MMD_AT_PLUS_A")
        else:
            new = None
            if lu is not None:
                M = spla.LinearOperator(A.shape, lu.solve, dtype=float)
                new, cginfo = spla.cg(A, q, x0=theta, M=M, rtol=1e-11, maxiter=40)
                n_cg += 1
                if cginfo != 0:
                    new = None
            if new is None:
                lu = spla.splu(A, permc_spec="NATURAL", diag_pivot_thresh=0.0,
                               options=dict(SymmetricMode=True))
                n_fact += 1
                new = lu.solve(q)
        change = float(np.max(np.abs(new - theta))) if n else 0.0
        theta = new
        fixed_h = (not bc.radiation) and all(
            v is not None for v in (bc.h_top, bc.h_bottom, bc.h_edge if bc.edges else 0.0)) \
            and (bc.h_nodes is not None or not any(nd.conv_area_m2 > 0 for nd in nodes))
        if fixed_h or change < tol_c:
            converged = True
            break
    # accounting with the conductances used in the final solve
    paths = {k: float(np.dot(v, theta)) for k, v in extra["parts"].items()}
    p_out = float(np.dot(B, theta))
    ta = bc.ambient_c
    t_planes = []
    for p in range(P):
        arr = np.full(stack.grid.shape, np.nan)
        arr.ravel()[sys_.cell_flat] = theta[np.arange(nc) * P + p] + ta
        t_planes.append(arr)
    t_nodes = {nd.name: float(theta[sys_.n_board + j] + ta) for j, nd in enumerate(nodes)}
    info = dict(info)
    info["component_convection_w_m2k"] = extra["h_nodes"]
    return StackSolution(
        t_planes=t_planes, t_nodes=t_nodes, h=info, heat_paths_w=paths, power_in_w=p_in,
        power_out_w=p_out, iterations=it, converged=converged,
        solve_info={"unknowns": n, "build_s": t_build, "total_s": time.perf_counter() - t0,
                    "factorisations": n_fact, "pcg_solves": n_cg})


def uniform_stack(grid: Grid, mask: np.ndarray, kt_planes: list[float],
                  gz_gaps: list[float] | None = None,
                  edge_t_m: list[float] | None = None) -> PlaneStack:
    """Convenience: homogeneous planes (for analytic benchmarks)."""
    sh = grid.shape
    P = len(kt_planes)
    gz_gaps = gz_gaps or []
    return PlaneStack(grid=grid, mask=mask, names=[f"P{i}" for i in range(P)],
                      kt=[np.full(sh, float(k)) for k in kt_planes],
                      gz=[np.full(sh, float(gv)) for gv in gz_gaps],
                      edge_t_m=edge_t_m or [0.0] * P)


__all__ = ["PlaneStack", "LumpedNode", "Boundary", "StackSolution", "solve_stack",
           "build_matrix", "nested_dissection_order", "uniform_stack"]
