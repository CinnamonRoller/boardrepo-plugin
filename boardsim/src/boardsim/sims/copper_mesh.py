"""Copper engine internals: rasterisation and the 2.5D resistive-mesh DC solver.

Everything here is geometry/physics only (no Board/LoadCase), so benchmarks can drive it
directly. Units: geometry in mm, conductance in S, current in A, voltage in V.

Model
-----
Each copper layer is a regular grid of square cells of side ``h`` (mm).  A cell carries a
*sheet conductance* ``g = sigma * t * coverage`` (S, i.e. conductance of one square), where
``coverage`` in [0, 1] is the fraction of the cell covered by copper (supersampled).
Neighbouring cells are joined by the series conductance of their two half cells,
``G = 2 g1 g2 / (g1 + g2)`` (the conductance of a half square is 2 g).

*Ports* are equipotential cell groups (pads, via lands, connector pins) or lumped nodes with
no cells (via barrel nodes on layers where the via has no land).  A port may have a fixed
voltage (Dirichlet) and/or an injected current (A, positive = into the copper).  The face
between a port cell and a free cell uses only the free half-cell (``G = 2 g_free``): the port
is equipotential up to its cell faces.  *Links* are lumped conductances between ports (via
barrel segments).  Ports whose cells overlap are merged (union-find).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as spla
from scipy.sparse.csgraph import connected_components

# ------------------------------------------------------------------ grid & rasteriser


@dataclass(frozen=True)
class Grid:
    """Regular cell grid. Cell (iy, ix) spans x0+ix*h .. x0+(ix+1)*h (same for y)."""
    x0: float
    y0: float
    h: float
    nx: int
    ny: int

    def xc(self) -> np.ndarray:
        return self.x0 + (np.arange(self.nx) + 0.5) * self.h

    def yc(self) -> np.ndarray:
        return self.y0 + (np.arange(self.ny) + 0.5) * self.h

    def cell_of(self, x: float, y: float) -> tuple[int, int]:
        """(iy, ix) of the cell containing a point (clipped to the grid)."""
        ix = int(np.clip(np.floor((x - self.x0) / self.h), 0, self.nx - 1))
        iy = int(np.clip(np.floor((y - self.y0) / self.h), 0, self.ny - 1))
        return iy, ix

    @staticmethod
    def covering(xmin: float, ymin: float, xmax: float, ymax: float, h: float,
                 align_x0: float = 0.0, align_y0: float = 0.0) -> "Grid":
        """Smallest grid aligned to (align_x0, align_y0) + k*h covering the box."""
        ix0 = int(np.floor((xmin - align_x0) / h + 1e-9))
        iy0 = int(np.floor((ymin - align_y0) / h + 1e-9))
        ix1 = int(np.ceil((xmax - align_x0) / h - 1e-9))
        iy1 = int(np.ceil((ymax - align_y0) / h - 1e-9))
        return Grid(align_x0 + ix0 * h, align_y0 + iy0 * h, h,
                    max(ix1 - ix0, 1), max(iy1 - iy0, 1))


class Canvas:
    """Supersampled boolean raster of one layer; ``coverage()`` gives per-cell fractions."""

    def __init__(self, grid: Grid, ss: int = 4):
        self.grid, self.ss = grid, int(ss)
        self.hs = grid.h / self.ss
        self.a = np.zeros((grid.ny * self.ss, grid.nx * self.ss), dtype=bool)

    # sub-sample index window covering [lo, hi] along an axis
    def _win(self, lo: float, hi: float, origin: float, n: int) -> tuple[int, int]:
        i0 = int(np.floor((lo - origin) / self.hs - 0.5))
        i1 = int(np.ceil((hi - origin) / self.hs + 0.5))
        return max(i0, 0), min(i1, n)

    def capsule(self, a, b, radius: float) -> None:
        """Stadium: all points within ``radius`` of segment a-b (a == b gives a disc)."""
        g = self.grid
        ax, ay = a
        bx, by = b
        x0, x1 = self._win(min(ax, bx) - radius, max(ax, bx) + radius, g.x0, self.a.shape[1])
        y0, y1 = self._win(min(ay, by) - radius, max(ay, by) + radius, g.y0, self.a.shape[0])
        if x0 >= x1 or y0 >= y1:
            return
        xs = g.x0 + (np.arange(x0, x1) + 0.5) * self.hs
        ys = g.y0 + (np.arange(y0, y1) + 0.5) * self.hs
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        px = xs[None, :] - ax
        py = ys[:, None] - ay
        if l2 > 0:
            tt = np.clip((px * dx + py * dy) / l2, 0.0, 1.0)
            ex, ey = px - tt * dx, py - tt * dy
        else:
            ex, ey = px, py
        self.a[y0:y1, x0:x1] |= (ex * ex + ey * ey) <= radius * radius

    def rect(self, cx: float, cy: float, w: float, hgt: float) -> None:
        g = self.grid
        x0 = int(np.ceil((cx - w / 2 - g.x0) / self.hs - 0.5))
        x1 = int(np.ceil((cx + w / 2 - g.x0) / self.hs - 0.5))
        y0 = int(np.ceil((cy - hgt / 2 - g.y0) / self.hs - 0.5))
        y1 = int(np.ceil((cy + hgt / 2 - g.y0) / self.hs - 0.5))
        x0, y0 = max(x0, 0), max(y0, 0)
        x1, y1 = min(x1, self.a.shape[1]), min(y1, self.a.shape[0])
        if x0 < x1 and y0 < y1:
            self.a[y0:y1, x0:x1] = True

    def polygon(self, rings: list, value: bool = True) -> None:
        """Even-odd fill of one or more closed rings (outline + holes together)."""
        fill = polygon_mask(rings, self.grid.x0, self.grid.y0, self.hs,
                            self.a.shape[1], self.a.shape[0])
        if fill is None:
            return
        rows, block = fill
        if value:
            self.a[rows] |= block
        else:
            self.a[rows] &= ~block

    def coverage(self) -> np.ndarray:
        g, s = self.grid, self.ss
        return self.a.reshape(g.ny, s, g.nx, s).mean(axis=(1, 3))


def polygon_mask(rings, x0, y0, hs, ncols, nrows):
    """Scanline even-odd rasterisation of sample centres x0+(j+.5)hs. Returns (row slice,
    bool block) or None."""
    xa, ya, xb, yb = [], [], [], []
    for ring in rings:
        p = np.asarray(ring, dtype=float)
        if len(p) < 3:
            continue
        q = np.roll(p, -1, axis=0)
        xa.append(p[:, 0]); ya.append(p[:, 1]); xb.append(q[:, 0]); yb.append(q[:, 1])
    if not xa:
        return None
    xa, ya, xb, yb = (np.concatenate(v) for v in (xa, ya, xb, yb))
    keep = ya != yb
    xa, ya, xb, yb = xa[keep], ya[keep], xb[keep], yb[keep]
    if xa.size == 0:
        return None
    r0 = max(int(np.floor((min(ya.min(), yb.min()) - y0) / hs - 0.5)), 0)
    r1 = min(int(np.ceil((max(ya.max(), yb.max()) - y0) / hs + 0.5)), nrows)
    if r0 >= r1:
        return None
    out = np.zeros((r1 - r0, ncols), dtype=bool)
    ne = xa.size
    chunk = max(1, int(2_000_000 // ne))
    slope = (xb - xa) / (yb - ya)
    for c0 in range(r0, r1, chunk):
        c1 = min(c0 + chunk, r1)
        yc = y0 + (np.arange(c0, c1) + 0.5) * hs
        cond = (ya[None, :] <= yc[:, None]) != (yb[None, :] <= yc[:, None])
        r, e = np.nonzero(cond)
        if r.size == 0:
            continue
        xs = xa[e] + (yc[r] - ya[e]) * slope[e]
        order = np.lexsort((xs, r))
        r, xs = r[order], xs[order]
        rin, xin, xout = r[0::2], xs[0::2], xs[1::2]
        js = np.clip(np.ceil((xin - x0) / hs - 0.5), 0, ncols).astype(np.int64)
        je = np.clip(np.ceil((xout - x0) / hs - 0.5), 0, ncols).astype(np.int64)
        nr = c1 - c0
        w = ncols + 1
        diff = np.bincount(rin * w + js, minlength=nr * w) - np.bincount(rin * w + je, minlength=nr * w)
        out[c0 - r0:c1 - r0] = np.cumsum(diff.reshape(nr, w), axis=1)[:, :ncols] > 0
    return slice(r0, r1), out


def cells_in_shape(grid: Grid, shape: str, cx: float, cy: float, w: float, hgt: float,
                   ) -> tuple[np.ndarray, np.ndarray]:
    """(iy, ix) of cells whose centre lies inside a pad-like shape (rect/circle/oval)."""
    h = grid.h
    ix0 = max(int(np.floor((cx - w / 2 - grid.x0) / h)), 0)
    ix1 = min(int(np.ceil((cx + w / 2 - grid.x0) / h)) + 1, grid.nx)
    iy0 = max(int(np.floor((cy - hgt / 2 - grid.y0) / h)), 0)
    iy1 = min(int(np.ceil((cy + hgt / 2 - grid.y0) / h)) + 1, grid.ny)
    if ix0 >= ix1 or iy0 >= iy1:
        return np.zeros(0, int), np.zeros(0, int)
    X, Y = np.meshgrid(grid.x0 + (np.arange(ix0, ix1) + 0.5) * h,
                       grid.y0 + (np.arange(iy0, iy1) + 0.5) * h)
    dx, dy = X - cx, Y - cy
    if shape == "circle":
        r = min(w, hgt) / 2
        m = dx * dx + dy * dy <= r * r
    elif shape == "oval":
        r = min(w, hgt) / 2
        hx, hy = max(w / 2 - r, 0), max(hgt / 2 - r, 0)
        ex = np.maximum(np.abs(dx) - hx, 0)
        ey = np.maximum(np.abs(dy) - hy, 0)
        m = ex * ex + ey * ey <= r * r
    else:
        m = (np.abs(dx) <= w / 2) & (np.abs(dy) <= hgt / 2)
    iy, ix = np.nonzero(m)
    return iy + iy0, ix + ix0


# ------------------------------------------------------------------ solver data types


@dataclass
class Port:
    """Equipotential node. ``cells`` = list of (layer index, iy array, ix array)."""
    name: str
    cells: list = field(default_factory=list)
    voltage: float | None = None
    current: float = 0.0
    loc: tuple[int, int, int] | None = None   # (layer, iy, ix) for nodes without cells


@dataclass
class Link:
    """Lumped conductance between two ports (e.g. one via barrel segment)."""
    a: str
    b: str
    g: float
    name: str = ""
    deposit: tuple[int, int, int] | None = None  # (layer, iy, ix) cell that receives its loss


@dataclass
class MeshSolution:
    grid: Grid
    v: np.ndarray            # (nl, ny, nx) cell voltage, NaN where no (connected) copper
    ix: np.ndarray           # (nl, ny, nx-1) current through x faces, +x direction (A)
    iy: np.ndarray           # (nl, ny-1, nx) current through y faces, +y direction (A)
    loss: np.ndarray         # (nl, ny, nx) Joule loss per cell incl. deposited link loss (W)
    port_v: dict
    port_i: dict             # net current injected at each port (A); for Dirichlet = reaction
    link_i: dict             # current a->b per link name (A)
    link_loss: dict
    total_loss_w: float
    info: dict

    def sheet_current(self) -> tuple[np.ndarray, np.ndarray]:
        """Cell-centred sheet current density (Kx, Ky) in A/mm (average of opposite faces)."""
        h = self.grid.h
        nl, ny, nx = self.v.shape
        kx = np.zeros((nl, ny, nx))
        ky = np.zeros((nl, ny, nx))
        kx[:, :, 1:] += self.ix
        kx[:, :, :-1] += self.ix
        ky[:, 1:, :] += self.iy
        ky[:, :-1, :] += self.iy
        return kx / (2 * h), ky / (2 * h)

    def line_current(self, layer: int, p0, p1, half_width: float) -> float:
        """Current crossing the cross-section of a straight conductor from p0 to p1, measured
        at its midpoint over +-half_width (+ h/2) and counted positive along p0->p1."""
        g = self.grid
        p0, p1 = np.asarray(p0, float), np.asarray(p1, float)
        d = p1 - p0
        L = float(np.hypot(*d))
        if L == 0:
            return 0.0
        u = d / L
        n = np.array([-u[1], u[0]])
        m = (p0 + p1) / 2
        span = half_width + g.h / 2
        k = max(int(np.ceil(2 * span / (g.h / 8))), 8)
        s = (np.arange(k) + 0.5) / k * 2 * span - span
        pts = m[None, :] + s[:, None] * n[None, :]
        jx = np.floor((pts[:, 0] - g.x0) / g.h).astype(int)
        jy = np.floor((pts[:, 1] - g.y0) / g.h).astype(int)
        ok = (jx >= 0) & (jx < g.nx) & (jy >= 0) & (jy < g.ny)
        kx, ky = self._k_cache()
        val = np.zeros(k)
        val[ok] = kx[layer, jy[ok], jx[ok]] * u[0] + ky[layer, jy[ok], jx[ok]] * u[1]
        return float(val.sum() * (2 * span / k))

    def _k_cache(self):
        if not hasattr(self, "_k"):
            self._k = self.sheet_current()
        return self._k


# ------------------------------------------------------------------ AMG preconditioner


class _AggregationAMG:
    """Unsmoothed geometric-aggregation AMG (2x2 cell blocks per level, per layer), used as a
    CG preconditioner. Damped-Jacobi smoothing, over-corrected coarse grid (factor 1.6)."""

    def __init__(self, A: sp.csr_matrix, coords: np.ndarray, coarse_n: int = 4000):
        self.levels = []
        coords = coords.astype(np.int64)
        while A.shape[0] > coarse_n:
            c = coords.copy()
            c[:, 1:] //= 2
            key = (c[:, 0] * (1 << 21) + c[:, 1]) * (1 << 21) + c[:, 2]
            _, idx, agg = np.unique(key, return_index=True, return_inverse=True)
            nc = idx.size
            n = A.shape[0]
            if nc > 0.8 * n:
                break
            T = sp.csr_matrix((np.ones(n), (np.arange(n), agg.ravel())), shape=(n, nc))
            self.levels.append((A, T, 1.0 / A.diagonal()))
            A = (T.T @ A @ T).tocsr()
            coords = c[idx]
        self.coarse = spla.splu(A.tocsc(), permc_spec="MMD_AT_PLUS_A")

    def _cycle(self, b, l=0):
        if l == len(self.levels):
            return self.coarse.solve(b)
        A, T, Dinv = self.levels[l]
        w = 0.6
        x = w * Dinv * b
        x += w * Dinv * (b - A @ x)
        x += 1.6 * (T @ self._cycle(T.T @ (b - A @ x), l + 1))
        x += w * Dinv * (b - A @ x)
        x += w * Dinv * (b - A @ x)
        return x

    def operator(self, n):
        return spla.LinearOperator((n, n), matvec=self._cycle, dtype=float)


def _solve_spd(A: sp.csr_matrix, b: np.ndarray, coords: np.ndarray, method: str,
               rtol: float) -> tuple[np.ndarray, dict]:
    n = A.shape[0]
    if method == "auto":
        method = "direct" if n <= 150_000 else "amg"
    if method == "direct":
        x = spla.splu(A.tocsc(), permc_spec="MMD_AT_PLUS_A").solve(b)
        return x, {"method": "direct (SuperLU)", "iterations": 0}
    M = _AggregationAMG(A, coords).operator(n)
    it = [0]

    def cb(_):
        it[0] += 1
    x, info = spla.cg(A, b, M=M, rtol=rtol, atol=0.0, maxiter=1000, callback=cb)
    if info != 0:  # fall back to direct
        x = spla.splu(A.tocsc(), permc_spec="MMD_AT_PLUS_A").solve(b)
        return x, {"method": "direct (SuperLU, AMG-CG failed)", "iterations": it[0]}
    return x, {"method": "AMG-preconditioned CG", "iterations": it[0]}


# ------------------------------------------------------------------ the solver


def solve_mesh(grid: Grid, cond: np.ndarray, ports: list[Port], links: list[Link] = (),
               method: str = "auto", rtol: float = 1e-10) -> MeshSolution:
    """Solve the DC conduction problem on a layered cell mesh.

    cond: (nl, ny, nx) sheet conductance per cell in S (sigma*t*coverage); 0 = no copper.
    Raises ValueError if two ports with different fixed voltages are merged (short).
    """
    t0 = time.perf_counter()
    cond = np.asarray(cond, dtype=float)
    nl, ny, nx = cond.shape
    ncell = cond.size
    flat = cond.ravel()
    active = flat > 0

    # --- union-find over ports (overlapping cells merge ports)
    np_ = len(ports)
    parent = list(range(np_))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner = np.full(ncell, -1, dtype=np.int64)
    port_cells = []
    for p_i, p in enumerate(ports):
        idx = []
        for (li, iy, ix) in p.cells:
            iy = np.asarray(iy, dtype=np.int64)
            ix = np.asarray(ix, dtype=np.int64)
            if iy.size:
                idx.append(li * ny * nx + iy * nx + ix)
        idx = np.unique(np.concatenate(idx)) if idx else np.zeros(0, np.int64)
        idx = idx[active[idx]]
        port_cells.append(idx)
        prev = np.unique(owner[idx])
        for q in prev[prev >= 0]:
            parent[find(int(q))] = find(p_i)
        owner[idx] = p_i
    name_to_port = {p.name: i for i, p in enumerate(ports)}
    roots = sorted({find(i) for i in range(np_)})

    # --- node numbering: free active cells first, then one node per port root
    is_owned = owner >= 0
    free = active & ~is_owned
    node = np.full(ncell, -1, dtype=np.int64)
    nfree = int(free.sum())
    node[free] = np.arange(nfree)
    root_node = {r: nfree + k for k, r in enumerate(roots)}
    if is_owned.any():
        own_idx = np.nonzero(is_owned)[0]
        root_of = np.array([root_node[find(i)] for i in range(np_)], dtype=np.int64)
        node[own_idx] = root_of[owner[own_idx]]
    nn = nfree + len(roots)

    # node coordinates for AMG aggregation
    coords = np.zeros((nn, 3), dtype=np.int64)
    fl = np.nonzero(free)[0]
    coords[:nfree, 0], rem = np.divmod(fl, ny * nx)
    coords[:nfree, 1], coords[:nfree, 2] = np.divmod(rem, nx)
    for r in roots:
        members = [i for i in range(np_) if find(i) == r]
        loc = None
        for i in members:
            if port_cells[i].size:
                c = int(port_cells[i][0])
                li, rem2 = divmod(c, ny * nx)
                loc = (li, *divmod(rem2, nx))
                break
        if loc is None:
            for i in members:
                if ports[i].loc is not None:
                    loc = ports[i].loc
                    break
        coords[root_node[r]] = loc if loc is not None else (nl + r, 0, 0)

    # --- edges between neighbouring cells
    ea, eb, eg = [], [], []
    face_ids = []  # (axis, a_flat) for current recovery
    for axis in (2, 1):  # x faces then y faces
        a3 = np.arange(ncell).reshape(nl, ny, nx)
        if axis == 2:
            fa, fb = a3[:, :, :-1].ravel(), a3[:, :, 1:].ravel()
        else:
            fa, fb = a3[:, :-1, :].ravel(), a3[:, 1:, :].ravel()
        ok = active[fa] & active[fb]
        fa, fb = fa[ok], fb[ok]
        ga, gb = flat[fa], flat[fb]
        oa, ob = is_owned[fa], is_owned[fb]
        G = np.where(oa & ~ob, 2 * gb, np.where(ob & ~oa, 2 * ga, 2 * ga * gb / (ga + gb)))
        na, nb = node[fa], node[fb]
        keep = na != nb
        ea.append(na[keep]); eb.append(nb[keep]); eg.append(G[keep])
        face_ids.append((axis, fa[keep], fb[keep], G[keep]))
    link_nodes = []
    for lk in links:
        a = root_node[find(name_to_port[lk.a])]
        b = root_node[find(name_to_port[lk.b])]
        link_nodes.append((a, b))
        if a != b:
            ea.append(np.array([a])); eb.append(np.array([b])); eg.append(np.array([lk.g]))
    ea = np.concatenate(ea) if ea else np.zeros(0, np.int64)
    eb = np.concatenate(eb) if eb else np.zeros(0, np.int64)
    eg = np.concatenate(eg) if eg else np.zeros(0)

    W = sp.coo_matrix((eg, (ea, eb)), shape=(nn, nn)).tocsr()
    W = W + W.T
    deg = np.asarray(W.sum(axis=1)).ravel()
    L = (sp.diags(deg) - W).tocsr()

    # --- boundary conditions per root
    vfix = {}
    inj = np.zeros(nn)
    for i, p in enumerate(ports):
        rn = root_node[find(i)]
        inj[rn] += p.current
        if p.voltage is not None:
            if rn in vfix and abs(vfix[rn] - p.voltage) > 1e-12:
                raise ValueError(f"port '{p.name}' is shorted to another port with a different "
                                 f"fixed voltage")
            vfix[rn] = float(p.voltage)
    terminal_nodes = {root_node[find(i)] for i, p in enumerate(ports)
                      if p.voltage is not None or p.current != 0}

    ncomp, label = connected_components(W, directed=False)
    keep_node = np.zeros(nn, dtype=bool)
    imbalance = {}
    pinned = []
    for c in np.unique(label[list(terminal_nodes)]) if terminal_nodes else []:
        members = np.nonzero(label == c)[0]
        keep_node[members] = True
        has_fix = any(m in vfix for m in members if m >= nfree)
        if not has_fix:
            tn = [m for m in members if m in terminal_nodes]
            ref = max(tn, key=lambda m: abs(inj[m]))
            vfix[ref] = 0.0
            pinned.append(int(ref))
            imbalance[int(c)] = float(inj[members].sum())

    fixed = np.array(sorted(m for m in vfix if keep_node[m]), dtype=np.int64)
    unk_mask = keep_node.copy()
    unk_mask[fixed] = False
    unk = np.nonzero(unk_mask)[0]
    V = np.full(nn, np.nan)
    V[fixed] = [vfix[m] for m in fixed]
    info = {"nodes": int(nn), "unknowns": int(unk.size), "components_used": int(len(np.unique(label[keep_node]))) if keep_node.any() else 0,
            "pinned_reference_nodes": len(pinned), "imbalance_a": imbalance}
    t_asm = time.perf_counter()
    if unk.size:
        A = L[unk][:, unk].tocsr()
        b = inj[unk] - L[unk][:, fixed] @ V[fixed]
        x, sinfo = _solve_spd(A, b, coords[unk], method, rtol)
        V[unk] = x
        info.update(sinfo)
    t_sol = time.perf_counter()
    Vz = np.where(np.isnan(V), 0.0, V)
    resid = L @ Vz  # current injected at each node from outside
    # --- recover cell fields
    vcell = np.full(ncell, np.nan)
    has = node >= 0
    vcell[has] = V[node[has]]
    ixf = np.zeros(nl * ny * (nx - 1)) if nx > 1 else np.zeros(0)
    iyf = np.zeros(nl * (ny - 1) * nx) if ny > 1 else np.zeros(0)
    loss = np.zeros(ncell)
    for axis, fa, fb, G in face_ids:
        dv = np.nan_to_num(vcell[fa] - vcell[fb])
        cur = G * dv
        el = G * dv * dv
        loss += np.bincount(fa, el / 2, minlength=ncell) + np.bincount(fb, el / 2, minlength=ncell)
        li, rem = np.divmod(fa, ny * nx)
        iy_, ix_ = np.divmod(rem, nx)
        if axis == 2:
            ixf[(li * ny + iy_) * (nx - 1) + ix_] = cur
        else:
            iyf[(li * (ny - 1) + iy_) * nx + ix_] = cur
    face_loss = float(loss.sum())
    link_i, link_loss = {}, {}
    for k, (lk, (a, b)) in enumerate(zip(links, link_nodes)):
        if np.isnan(V[a]) or np.isnan(V[b]):
            cur = 0.0
        else:
            cur = lk.g * (V[a] - V[b])
        nm = lk.name or f"link{k}"
        link_i[nm] = float(cur)
        link_loss[nm] = float(cur * cur / lk.g) if lk.g > 0 else 0.0
        if lk.deposit is not None:
            li, iy_, ix_ = lk.deposit
            loss[(li * ny + iy_) * nx + ix_] += link_loss[nm]
    port_v, port_i = {}, {}
    for i, p in enumerate(ports):
        rn = root_node[find(i)]
        port_v[p.name] = float(V[rn])
        port_i[p.name] = float(resid[rn]) if rn in vfix else float(p.current)
    info["assemble_s"] = round(t_asm - t0, 4)
    info["solve_s"] = round(t_sol - t_asm, 4)
    return MeshSolution(
        grid=grid, v=vcell.reshape(nl, ny, nx),
        ix=ixf.reshape(nl, ny, max(nx - 1, 0)), iy=iyf.reshape(nl, max(ny - 1, 0), nx),
        loss=loss.reshape(nl, ny, nx), port_v=port_v, port_i=port_i, link_i=link_i,
        link_loss=link_loss, total_loss_w=face_loss + float(sum(link_loss.values())), info=info)
