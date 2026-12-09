"""Rasterisation helpers for the Heat solver: board outline mask and copper coverage per cell.

Board coordinates are mm, +y down (model.py). Grid arrays are indexed [iy, ix] with
cell (iy, ix) covering x0 + ix*dx .. x0 + (ix+1)*dx, y0 + iy*dx .. y0 + (iy+1)*dx.
Coverage is computed by supersampling each cell ``ss`` x ``ss`` times.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Grid:
    x0: float           # mm, min x of the grid
    y0: float           # mm, min y
    dx: float           # mm, square cells
    nx: int
    ny: int

    @property
    def shape(self) -> tuple[int, int]:
        return (self.ny, self.nx)

    def centers(self) -> tuple[np.ndarray, np.ndarray]:
        return (self.x0 + (np.arange(self.nx) + 0.5) * self.dx,
                self.y0 + (np.arange(self.ny) + 0.5) * self.dx)

    def cell_of(self, x: float, y: float) -> tuple[int, int]:
        ix = int(np.clip(math.floor((x - self.x0) / self.dx), 0, self.nx - 1))
        iy = int(np.clip(math.floor((y - self.y0) / self.dx), 0, self.ny - 1))
        return iy, ix

    def to_dict(self) -> dict:
        return {"origin_mm": [self.x0, self.y0], "cell_mm": self.dx, "nx": self.nx, "ny": self.ny}


def make_grid(outline: list[tuple[float, float]], cell_mm: float) -> Grid:
    pts = np.asarray(outline, dtype=float)
    xmin, ymin = pts.min(axis=0)
    xmax, ymax = pts.max(axis=0)
    nx = max(1, int(math.ceil((xmax - xmin) / cell_mm - 1e-9)))
    ny = max(1, int(math.ceil((ymax - ymin) / cell_mm - 1e-9)))
    return Grid(float(xmin), float(ymin), float(cell_mm), nx, ny)


# ------------------------------------------------------------------ polygon scanline fill

def fill_polygon(xs: np.ndarray, ys: np.ndarray, poly, out: np.ndarray | None = None,
                 value: bool = True) -> np.ndarray:
    """Even-odd fill of a polygon sampled at points (xs[j], ys[i]) -> bool array [len(ys), len(xs)].

    Scanline algorithm: per row compute edge crossings, fill between pairs. xs, ys sorted
    ascending and uniformly spaced."""
    if out is None:
        out = np.zeros((len(ys), len(xs)), dtype=bool)
    p = np.asarray(poly, dtype=float)
    if len(p) < 3:
        return out
    x1, y1 = p[:, 0], p[:, 1]
    x2, y2 = np.roll(x1, -1), np.roll(y1, -1)
    dxs = xs[1] - xs[0] if len(xs) > 1 else 1.0
    ylo, yhi = p[:, 1].min(), p[:, 1].max()
    rows = np.nonzero((ys >= ylo) & (ys <= yhi))[0]
    if rows.size == 0:
        return out
    yr = ys[rows][:, None]                                   # (R,1)
    cond = (y1[None, :] <= yr) != (y2[None, :] <= yr)        # (R,E)
    with np.errstate(divide="ignore", invalid="ignore"):
        xc = x1[None, :] + (yr - y1[None, :]) * (x2 - x1)[None, :] / (y2 - y1)[None, :]
    xc = np.where(cond, xc, np.inf)
    xc.sort(axis=1)
    ncross = cond.sum(axis=1)
    for r, row in enumerate(rows):
        n = ncross[r]
        c = xc[r, :n]
        for k in range(0, n - 1, 2):
            a = int(math.ceil((c[k] - xs[0]) / dxs - 1e-12))
            b = int(math.floor((c[k + 1] - xs[0]) / dxs + 1e-12))
            a = max(a, 0)
            b = min(b, len(xs) - 1)
            if b >= a:
                out[row, a:b + 1] = value
    return out


def outline_mask(grid: Grid, outline) -> np.ndarray:
    """Cells whose centre is inside the board outline."""
    xc, yc = grid.centers()
    m = fill_polygon(xc, yc, outline)
    if not m.any():                       # degenerate tiny board: at least one cell
        m[grid.ny // 2, grid.nx // 2] = True
    return m


# ------------------------------------------------------------------ supersampled painter

class CoveragePainter:
    """Paints copper shapes on a supersampled raster of one layer, returns per-cell coverage."""

    def __init__(self, grid: Grid, ss: int = 4):
        self.grid = grid
        self.ss = ss
        h = grid.dx / ss
        self.h = h
        self.xs = grid.x0 + (np.arange(grid.nx * ss) + 0.5) * h
        self.ys = grid.y0 + (np.arange(grid.ny * ss) + 0.5) * h
        self.hr = np.zeros((grid.ny * ss, grid.nx * ss), dtype=bool)

    def _window(self, xmin, xmax, ymin, ymax):
        h = self.h
        i0 = max(0, int(math.floor((xmin - self.grid.x0) / h - 0.5)))
        i1 = min(self.hr.shape[1], int(math.ceil((xmax - self.grid.x0) / h + 0.5)))
        j0 = max(0, int(math.floor((ymin - self.grid.y0) / h - 0.5)))
        j1 = min(self.hr.shape[0], int(math.ceil((ymax - self.grid.y0) / h + 0.5)))
        return i0, i1, j0, j1

    def capsule(self, a, b, width, value=True):
        r = 0.5 * width
        (ax, ay), (bx, by) = a, b
        i0, i1, j0, j1 = self._window(min(ax, bx) - r, max(ax, bx) + r,
                                      min(ay, by) - r, max(ay, by) + r)
        if i1 <= i0 or j1 <= j0:
            return
        X = self.xs[i0:i1][None, :]
        Y = self.ys[j0:j1][:, None]
        vx, vy = bx - ax, by - ay
        L2 = vx * vx + vy * vy
        if L2 <= 0:
            d2 = (X - ax) ** 2 + (Y - ay) ** 2
        else:
            t = np.clip(((X - ax) * vx + (Y - ay) * vy) / L2, 0.0, 1.0)
            d2 = (X - ax - t * vx) ** 2 + (Y - ay - t * vy) ** 2
        sub = self.hr[j0:j1, i0:i1]
        if value:
            sub |= d2 <= r * r
        else:
            sub &= ~(d2 <= r * r)

    def rect(self, center, size, value=True):
        cx, cy = center
        w, h = size
        i0, i1, j0, j1 = self._window(cx - w / 2, cx + w / 2, cy - h / 2, cy + h / 2)
        if i1 <= i0 or j1 <= j0:
            return
        X = self.xs[i0:i1][None, :]
        Y = self.ys[j0:j1][:, None]
        m = (np.abs(X - cx) <= w / 2) & (np.abs(Y - cy) <= h / 2)
        sub = self.hr[j0:j1, i0:i1]
        if value:
            sub |= m
        else:
            sub &= ~m

    def circle(self, center, diameter, value=True):
        self.capsule(center, center, diameter, value)

    def pad(self, center, size, shape="rect", value=True):
        w, h = size
        if shape in ("circle",):
            self.circle(center, min(w, h), value)
        elif shape in ("oval",):
            r = min(w, h)
            if w >= h:
                a = (center[0] - (w - h) / 2, center[1])
                b = (center[0] + (w - h) / 2, center[1])
            else:
                a = (center[0], center[1] - (h - w) / 2)
                b = (center[0], center[1] + (h - w) / 2)
            self.capsule(a, b, r, value)
        else:
            self.rect(center, size, value)

    def polygon(self, poly, holes=(), value=True):
        p = np.asarray(poly, dtype=float)
        if len(p) < 3:
            return
        i0, i1, j0, j1 = self._window(p[:, 0].min(), p[:, 0].max(), p[:, 1].min(), p[:, 1].max())
        if i1 <= i0 or j1 <= j0:
            return
        m = fill_polygon(self.xs[i0:i1], self.ys[j0:j1], p)
        for hole in holes:
            fill_polygon(self.xs[i0:i1], self.ys[j0:j1], hole, out=m, value=False)
        sub = self.hr[j0:j1, i0:i1]
        if value:
            sub |= m
        else:
            sub &= ~m

    def coverage(self) -> np.ndarray:
        g = self.grid
        return self.hr.reshape(g.ny, self.ss, g.nx, self.ss).mean(axis=(1, 3))


def shape_weights(grid: Grid, shapes: list[tuple], ss: int = 4) -> np.ndarray:
    """Area (mm^2) of a union of shapes inside each cell. shapes: ("rect", center, size) or
    ("pad", center, size, shape) or ("circle", center, d)."""
    p = CoveragePainter(grid, ss)
    for s in shapes:
        if s[0] == "rect":
            p.rect(s[1], s[2])
        elif s[0] == "pad":
            p.pad(s[1], s[2], s[3])
        elif s[0] == "circle":
            p.circle(s[1], s[2])
    return p.coverage() * grid.dx * grid.dx


def resample_cells(src: np.ndarray, src_origin, src_cell: float, grid: Grid,
                   mask: np.ndarray) -> tuple[np.ndarray, float]:
    """Conservatively resample a per-cell quantity (e.g. W per cell) onto ``grid``.

    Each source cell is split into sub-points (sub-size <= grid.dx/2); each sub-point's share
    goes to the target cell containing it; shares landing outside the board mask go to the
    nearest board cell. Returns (target array, total W moved from outside the mask)."""
    src = np.asarray(src, dtype=float)
    out = np.zeros(grid.shape)
    if src.size == 0:
        return out, 0.0
    k = max(1, int(math.ceil(2.0 * src_cell / grid.dx)))
    k = min(k, 16)
    sy, sx = src.shape
    sub = (np.arange(k) + 0.5) / k * src_cell
    X = src_origin[0] + (np.arange(sx)[:, None] * src_cell + sub[None, :]).ravel()
    Y = src_origin[1] + (np.arange(sy)[:, None] * src_cell + sub[None, :]).ravel()
    w = np.repeat(np.repeat(src, k, axis=0), k, axis=1) / (k * k)
    ix = np.floor((X - grid.x0) / grid.dx).astype(int)
    iy = np.floor((Y - grid.y0) / grid.dx).astype(int)
    IX = np.broadcast_to(ix[None, :], w.shape)
    IY = np.broadcast_to(iy[:, None], w.shape)
    nz = w != 0
    IX, IY, W = IX[nz], IY[nz], w[nz]
    inside_grid = (IX >= 0) & (IX < grid.nx) & (IY >= 0) & (IY < grid.ny)
    from scipy import ndimage
    _, (ny_idx, nx_idx) = ndimage.distance_transform_edt(~mask, return_indices=True)
    moved = 0.0
    IXc = np.clip(IX, 0, grid.nx - 1)
    IYc = np.clip(IY, 0, grid.ny - 1)
    in_mask = inside_grid & mask[IYc, IXc]
    moved = float(W[~in_mask].sum())
    TY = ny_idx[IYc, IXc]
    TX = nx_idx[IYc, IXc]
    np.add.at(out, (TY, TX), W)
    return out, moved
