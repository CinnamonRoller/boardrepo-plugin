"""KiCad import: .kicad_pcb (+ sibling .kicad_sch) -> boardsim.model.Board.

Public API
    load_pcb(path)            -> Board          board geometry, nets, components, pads
    load_schematic(path)      -> dict[ref, dict] symbol fields of a (hierarchical) schematic
    load_project(pcb_path)    -> Board          load_pcb + merge fields from the sibling schematic
    parse_value(text, kind)   -> float | None   "4k7" -> 4700.0, "100nF" -> 1e-7, ...
    infer_kind(ref, value, footprint, lib_id) -> str   model.Component.params["kind"]

Supported formats: KiCad 6, 7, 8, 9 (and the KiCad 10 net-by-name syntax). Files may be
gzip-compressed (``*.kicad_pcb.gz``) -- that is how the benchmark boards are stored.

Coordinate conventions are KiCad's own (mm, +y down), which is also model.py's convention,
so no axis flips are needed. Rotations in KiCad are counter-clockwise *as seen on screen*
(with +y down); see `_rotate`.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Iterable

from ..model import Board, Component, Layer, Pad, Point, Track, Via, Zone
from .sexpr import Node, QStr, atoms, find, find_all, head, num, parse_file, value

__all__ = ["load_pcb", "load_schematic", "load_project", "parse_value", "infer_kind",
           "map_field", "find_schematic", "load_pcb_outline_holes"]

# Default stackup values when the file has no (stackup ...) section.
DEFAULT_THICKNESS_MM = 1.6
DEFAULT_COPPER_MM = 0.035
# Arc / circle segmentation: max chord deviation (sagitta) and max angle per segment.
ARC_MAX_ERR_MM = 0.01
ARC_MAX_STEP_DEG = 10.0
# Edge.Cuts endpoints closer than this are treated as joined.
OUTLINE_JOIN_TOL_MM = 0.01


# ====================================================================== geometry helpers

def _rotate(x: float, y: float, deg: float) -> Point:
    """Rotate (x, y) by `deg` the way KiCad does: positive = CCW on screen with +y down.

    E.g. a footprint rotated 90 deg moves a local point (1, 0) to (0, -1).
    """
    if not deg:
        return (x, y)
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    return (x * c + y * s, -x * s + y * c)


def _xy(node: Node | None, default: Point = (0.0, 0.0)) -> Point:
    if node is None:
        return default
    return (num(node, 1, 0.0), num(node, 2, 0.0))


def _arc_steps(radius: float, sweep_rad: float) -> int:
    """Number of chords so each chord deviates <= ARC_MAX_ERR_MM and spans <= max step."""
    sweep = abs(sweep_rad)
    n_step = sweep / math.radians(ARC_MAX_STEP_DEG)
    if radius > ARC_MAX_ERR_MM:
        n_err = sweep / (2 * math.acos(1 - ARC_MAX_ERR_MM / radius))
    else:
        n_err = 1
    return max(1, math.ceil(max(n_step, n_err)))


def arc_points_3(start: Point, mid: Point, end: Point) -> list[Point]:
    """Polyline approximating the circular arc through start, mid, end (inclusive)."""
    (x1, y1), (x2, y2), (x3, y3) = start, mid, end
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:                      # collinear: degenerate arc = straight line
        return [start, end]
    ux = ((x1**2 + y1**2) * (y2 - y3) + (x2**2 + y2**2) * (y3 - y1) + (x3**2 + y3**2) * (y1 - y2)) / d
    uy = ((x1**2 + y1**2) * (x3 - x2) + (x2**2 + y2**2) * (x1 - x3) + (x3**2 + y3**2) * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    a1 = math.atan2(y1 - uy, x1 - ux)
    a2 = math.atan2(y2 - uy, x2 - ux)
    a3 = math.atan2(y3 - uy, x3 - ux)
    # choose the sweep direction (+ or -) from a1 to a3 that passes through a2
    sweep = (a3 - a1) % (2 * math.pi)       # CCW-in-math-angle sweep in [0, 2pi)
    if (a2 - a1) % (2 * math.pi) > sweep:   # mid not on that sweep -> go the other way
        sweep -= 2 * math.pi
    if abs(sweep) < 1e-12:                  # start == end: full circle
        sweep = 2 * math.pi
    n = _arc_steps(r, sweep)
    pts = [(ux + r * math.cos(a1 + sweep * i / n), uy + r * math.sin(a1 + sweep * i / n))
           for i in range(n + 1)]
    pts[0], pts[-1] = start, end            # keep exact endpoints for chaining
    return pts


def arc_points_center(center: Point, start: Point, angle_deg: float) -> list[Point]:
    """Arc given as centre + start point + sweep angle (KiCad 5 style gr_arc)."""
    cx, cy = center
    r = math.hypot(start[0] - cx, start[1] - cy)
    a1 = math.atan2(start[1] - cy, start[0] - cx)
    sweep = math.radians(angle_deg)          # KiCad +angle is clockwise on screen = +math angle in y-down coords
    n = _arc_steps(r, sweep)
    return [(cx + r * math.cos(a1 + sweep * i / n), cy + r * math.sin(a1 + sweep * i / n))
            for i in range(n + 1)]


def circle_points(center: Point, radius: float) -> list[Point]:
    """Closed polygon (first point not repeated) approximating a circle."""
    n = max(8, _arc_steps(radius, 2 * math.pi))
    return [(center[0] + radius * math.cos(2 * math.pi * i / n),
             center[1] + radius * math.sin(2 * math.pi * i / n)) for i in range(n)]


def _bezier(p0: Point, p1: Point, p2: Point, p3: Point, n: int = 16) -> list[Point]:
    out = []
    for i in range(n + 1):
        t = i / n
        a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3
        out.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0],
                    a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return out


def polygon_area(poly: list[Point]) -> float:
    """Signed shoelace area (positive = counter-clockwise in math orientation)."""
    s = 0.0
    for i in range(len(poly)):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % len(poly)]
        s += x1 * y2 - x2 * y1
    return s / 2


def point_in_polygon(p: Point, poly: list[Point]) -> bool:
    """Even-odd ray-casting test."""
    x, y = p
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _pts(node: Node | None) -> list[Point]:
    """Points of a (pts (xy ..) (arc (start)(mid)(end)) ...) list; arcs segmented."""
    out: list[Point] = []
    if node is None:
        return out
    for c in node[1:]:
        h = head(c)
        if h == "xy":
            out.append(_xy(c))
        elif h == "arc":
            seg = arc_points_3(_xy(find(c, "start")), _xy(find(c, "mid")), _xy(find(c, "end")))
            if out and _close(out[-1], seg[0]):
                seg = seg[1:]
            out.extend(seg)
    return out


def _close(a: Point, b: Point, tol: float = 1e-6) -> bool:
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


# ====================================================================== layers / stackup

def _copper_sort_key(name: str) -> tuple[int, int]:
    """F.Cu first, In1..InN by number, B.Cu last (independent of KiCad's layer ids,
    which changed numbering in KiCad 10)."""
    if name == "F.Cu":
        return (0, 0)
    if name == "B.Cu":
        return (2, 0)
    m = re.match(r"In(\d+)\.Cu$", name)
    return (1, int(m.group(1)) if m else 999)


def _copper_layers(pcb: Node) -> list[str]:
    """Copper layer names declared in the (layers ...) table, top to bottom."""
    names = []
    for entry in (find(pcb, "layers") or [])[1:]:
        if isinstance(entry, list) and len(entry) >= 3 and str(entry[1]).endswith(".Cu"):
            names.append(str(entry[1]))
    return sorted(set(names), key=_copper_sort_key) or ["F.Cu", "B.Cu"]


def _default_stackup(copper: list[str], total_mm: float) -> list[Layer]:
    """Evenly spaced FR4 between copper layers, copper DEFAULT_COPPER_MM thick."""
    n = len(copper)
    diel = max(total_mm - n * DEFAULT_COPPER_MM, 0.1) / max(n - 1, 1)
    out: list[Layer] = []
    for i, name in enumerate(copper):
        out.append(Layer(name, "copper", DEFAULT_COPPER_MM))
        if i < n - 1:
            out.append(Layer(f"dielectric {i + 1}", "dielectric", round(diel, 6)))
    return out


def _parse_stackup(pcb: Node, copper: list[str]) -> tuple[list[Layer], bool]:
    """Stackup from (setup (stackup ...)); returns (layers, found_in_file).

    Solder mask / silk / paste entries are skipped (not copper or dielectric).
    A dielectric with `addsublayer` atoms lists several sub-layers inline: their
    thicknesses are summed into one boardsim dielectric layer.
    """
    total = num(find(find(pcb, "general") or [], "thickness"), 1, DEFAULT_THICKNESS_MM)
    st = find(find(pcb, "setup") or [], "stackup")
    if st is None:
        return _default_stackup(copper, total or DEFAULT_THICKNESS_MM), False
    layers: list[Layer] = []
    for ly in find_all(st, "layer"):
        name = str(ly[1])
        typ = str(value(ly, "type", "")).lower()
        thicknesses = [num(t, 1) for t in find_all(ly, "thickness")]
        thicknesses = [t for t in thicknesses if t is not None]
        if name.endswith(".Cu") or typ == "copper":
            t = thicknesses[0] if thicknesses and thicknesses[0] > 0 else DEFAULT_COPPER_MM
            layers.append(Layer(name, "copper", t))
        elif typ in ("core", "prepreg") or name.startswith("dielectric"):
            t = sum(thicknesses) if thicknesses else 0.0
            layers.append(Layer(name, "dielectric", t))
    cu = [l for l in layers if l.kind == "copper"]
    if not cu:
        return _default_stackup(copper, total or DEFAULT_THICKNESS_MM), False
    # A dielectric with zero thickness means "unspecified": spread the remaining thickness.
    zero = [l for l in layers if l.kind == "dielectric" and l.thickness_mm <= 0]
    if zero:
        rest = (total or DEFAULT_THICKNESS_MM) - sum(l.thickness_mm for l in layers)
        for l in zero:
            l.thickness_mm = max(rest, 0.1) / len(zero)
    return layers, True


def _expand_layers(names: Iterable[str], copper: list[str]) -> list[str]:
    """Copper layers named by a (layers ...) list, expanding *.Cu / F&B.Cu wildcards."""
    out: list[str] = []
    for n in names:
        n = str(n)
        if n in ("*.Cu", "*.Cu*"):
            out.extend(copper)
        elif n == "F&B.Cu":
            out.extend(["F.Cu", "B.Cu"])
        elif n.endswith(".Cu"):
            out.append(n)
    return sorted(dict.fromkeys(out), key=_copper_sort_key)


# ====================================================================== nets

class _Nets:
    """Resolves (net N) / (net N "name") / (net "name") (KiCad 10) to net names."""

    def __init__(self, pcb: Node):
        self.by_num: dict[str, str] = {}
        for n in find_all(pcb, "net"):
            if len(n) >= 3:
                self.by_num[str(n[1])] = str(n[2])
        self.names: dict[str, None] = {}
        for name in self.by_num.values():
            if name:
                self.names[name] = None

    def name(self, node: Node | None) -> str:
        net = find(node, "net") if node is not None else None
        if net is None or len(net) < 2:
            return ""
        if len(net) >= 3:                     # (net 3 "GND")
            name = str(net[2])
        elif isinstance(net[1], QStr):        # (net "GND")  KiCad 10
            name = str(net[1])
        else:                                 # (net 3)
            name = self.by_num.get(str(net[1]), "")
        if name:
            self.names.setdefault(name, None)
        return name


# ====================================================================== outline

def _shape_paths(shape: Node, xf=None) -> tuple[list[Point], bool] | None:
    """Return (points, closed) for a gr_*/fp_* graphic; `xf` maps local->board coords."""
    h = head(shape) or ""
    kind = h.split("_", 1)[-1]
    tr = xf or (lambda p: p)
    if kind == "line":
        return [tr(_xy(find(shape, "start"))), tr(_xy(find(shape, "end")))], False
    if kind == "arc":
        if find(shape, "mid") is not None:
            pts = arc_points_3(_xy(find(shape, "start")), _xy(find(shape, "mid")), _xy(find(shape, "end")))
        else:   # legacy: start = centre, end = arc start, angle = sweep
            pts = arc_points_center(_xy(find(shape, "start")), _xy(find(shape, "end")),
                                    num(find(shape, "angle"), 1, 0.0))
        return [tr(p) for p in pts], False
    if kind == "rect":
        (x1, y1), (x2, y2) = _xy(find(shape, "start")), _xy(find(shape, "end"))
        return [tr(p) for p in [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]], True
    if kind == "circle":
        c, e = _xy(find(shape, "center")), _xy(find(shape, "end"))
        return [tr(p) for p in circle_points(c, math.hypot(e[0] - c[0], e[1] - c[1]))], True
    if kind in ("poly", "polygon"):
        return [tr(p) for p in _pts(find(shape, "pts"))], True
    if kind == "curve":
        p = _pts(find(shape, "pts"))
        if len(p) == 4:
            return [tr(q) for q in _bezier(*p)], False
    return None


def _chain(paths: list[list[Point]], tol: float) -> list[list[Point]]:
    """Join open polylines end-to-end into closed loops (greedy; reverses as needed)."""
    unused = [list(p) for p in paths if len(p) >= 2]
    loops: list[list[Point]] = []

    def near(a, b):
        return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol

    while unused:
        cur = unused.pop(0)
        progress = True
        while progress and not near(cur[0], cur[-1]):
            progress = False
            for i, p in enumerate(unused):
                if near(cur[-1], p[0]):
                    cur.extend(p[1:])
                elif near(cur[-1], p[-1]):
                    cur.extend(reversed(p[:-1]))
                elif near(cur[0], p[-1]):
                    cur[:0] = p[:-1]
                elif near(cur[0], p[0]):
                    cur[:0] = list(reversed(p[1:]))
                else:
                    continue
                unused.pop(i)
                progress = True
                break
        if near(cur[0], cur[-1]) and len(cur) > 3:
            loops.append(cur[:-1])
        # an unclosed chain is dropped (broken outline); the caller falls back if nothing closes
    return loops


def _outline(pcb: Node, footprints: list[tuple[Node, Any]]) -> tuple[list[Point], list[list[Point]]]:
    """Board outline polygon from Edge.Cuts (+ cut-outs). Returns (outer, holes)."""
    closed: list[list[Point]] = []
    open_paths: list[list[Point]] = []

    def take(shape, xf=None):
        if value(shape, "layer") != "Edge.Cuts":
            return
        r = _shape_paths(shape, xf)
        if r:
            (closed if r[1] else open_paths).append(r[0])

    for c in pcb[1:]:
        if head(c) in ("gr_line", "gr_arc", "gr_rect", "gr_circle", "gr_poly", "gr_curve"):
            take(c)
    for fp, xf in footprints:      # outlines drawn inside footprints (e.g. panel/edge parts)
        for c in fp[1:]:
            if head(c) in ("fp_line", "fp_arc", "fp_rect", "fp_circle", "fp_poly", "fp_curve"):
                take(c, xf)
    loops = closed + _chain(open_paths, OUTLINE_JOIN_TOL_MM)
    if not loops:
        return [], []
    loops.sort(key=lambda l: abs(polygon_area(l)), reverse=True)
    outer = loops[0]
    if polygon_area(outer) < 0:            # normalise to CCW (math orientation of raw coords)
        outer = outer[::-1]
    holes = [l for l in loops[1:] if point_in_polygon(l[0], outer)]
    return outer, holes


# ====================================================================== footprints / pads

def _fp_ref_value(fp: Node) -> tuple[str, str, dict[str, str]]:
    """Reference, value and other properties of a footprint (KiCad 6-9 syntaxes)."""
    ref = val = ""
    props: dict[str, str] = {}
    for t in find_all(fp, "fp_text"):              # KiCad <= 7
        if len(t) >= 3 and t[1] == "reference":
            ref = str(t[2])
        elif len(t) >= 3 and t[1] == "value":
            val = str(t[2])
    for p in find_all(fp, "property"):             # KiCad 6+ (Reference/Value since 8)
        if len(p) >= 3:
            k, v = str(p[1]), str(p[2])
            if k == "Reference":
                ref = v
            elif k == "Value":
                val = v
            else:
                props[k] = v
    return ref, val, props


def _pad_bbox_custom(pad: Node, w: float, h: float) -> tuple[float, float]:
    """Local (unrotated) bbox size of a custom pad: anchor + gr_poly/gr_rect/gr_circle primitives."""
    xs, ys = [-w / 2, w / 2], [-h / 2, h / 2]
    prim = find(pad, "primitives")
    for c in (prim or [])[1:]:
        r = _shape_paths(["fp" + str(head(c))[2:]] + c[1:]) if head(c) else None
        if r:
            wd = num(find(c, "width"), 1, 0.0) or num(find(find(c, "stroke") or [], "width"), 1, 0.0)
            for x, y in r[0]:
                xs += [x - wd / 2, x + wd / 2]
                ys += [y - wd / 2, y + wd / 2]
    return max(xs) - min(xs), max(ys) - min(ys)


def _footprint(fp: Node, nets: _Nets, copper: list[str]) -> tuple[Component, list[Pad], Any]:
    at = find(fp, "at")
    fx, fy = _xy(at)
    frot = num(at, 3, 0.0) or 0.0

    def xf(p: Point) -> Point:
        dx, dy = _rotate(p[0], p[1], frot)
        return (fx + dx, fy + dy)

    ref, val, props = _fp_ref_value(fp)
    layer = str(value(fp, "layer", "F.Cu"))
    comp = Component(ref=ref, value=val, footprint=str(fp[1]) if len(fp) > 1 and not isinstance(fp[1], list) else "",
                     at=(fx, fy), rotation_deg=frot,
                     side="bottom" if layer == "B.Cu" else "top")
    pads: list[Pad] = []
    for pd in find_all(fp, "pad"):
        number, ptype, shape = (str(pd[i]) if len(pd) > i and not isinstance(pd[i], list) else ""
                                for i in (1, 2, 3))
        if ptype == "np_thru_hole":
            continue                                   # bare hole, no copper (not modelled)
        pat = find(pd, "at")
        px, py = _xy(pat)
        # Pad angle in the file is absolute (already includes the footprint rotation).
        prot = num(pat, 3, 0.0) or 0.0
        size = find(pd, "size")
        w, h = num(size, 1, 0.0), num(size, 2, None)
        h = w if h is None else h
        if shape == "custom":
            w, h = _pad_bbox_custom(pd, w, h)
        a = math.radians(prot)
        aw = abs(w * math.cos(a)) + abs(h * math.sin(a))   # axis-aligned bbox after rotation
        ah = abs(w * math.sin(a)) + abs(h * math.cos(a))
        drill = find(pd, "drill")
        drill_mm = None
        if drill is not None and ptype == "thru_hole":
            nums = [float(x) for x in atoms(drill) if _isnum(x)]   # (drill oval 1.0 2.0): use smaller
            drill_mm = min(nums) if nums else None
        lyr = _expand_layers(atoms(find(pd, "layers")), copper)
        if not lyr:
            continue                                   # e.g. paste/mask-only aperture pads
        net = nets.name(pd)
        pads.append(Pad(ref=ref, pin=number, net=net, at=xf((px, py)),
                        size=(round(aw, 6), round(ah, 6)), layers=lyr, drill_mm=drill_mm,
                        shape=shape or "rect"))
        if number and (number not in comp.pins or not comp.pins[number]):
            comp.pins[number] = net
    comp.params = _params_from_fields(props)
    body = _body_size(fp, frot, pads)
    if body:
        comp.params.setdefault("body_size_mm", body)
    return comp, pads, xf


def _isnum(s: Any) -> bool:
    try:
        float(s)
        return True
    except (TypeError, ValueError):
        return False


def _body_size(fp: Node, frot: float, pads: list[Pad]) -> tuple[float, float] | None:
    """Axis-aligned (after rotation) body size from the courtyard, else fab layer, else pads."""
    for suffix in ("CrtYd", "Fab"):
        xs: list[float] = []
        ys: list[float] = []
        for c in fp[1:]:
            if head(c) in ("fp_line", "fp_rect", "fp_poly", "fp_circle", "fp_arc") and \
                    str(value(c, "layer", "")).endswith(suffix):
                r = _shape_paths(c, lambda p: _rotate(p[0], p[1], frot))
                if r:
                    xs += [p[0] for p in r[0]]
                    ys += [p[1] for p in r[0]]
        if xs:
            return (round(max(xs) - min(xs), 4), round(max(ys) - min(ys), 4))
    if pads:
        xs = [p.at[0] + s * p.size[0] / 2 for p in pads for s in (-1, 1)]
        ys = [p.at[1] + s * p.size[1] / 2 for p in pads for s in (-1, 1)]
        return (round(max(xs) - min(xs), 4), round(max(ys) - min(ys), 4))
    return None


# ====================================================================== load_pcb

def load_pcb(path: str | Path) -> Board:
    """Load a .kicad_pcb (KiCad 6-9, optionally .gz) into a Board.

    Components get params from footprint properties (KiCad 8+ copies schematic fields to
    footprints), plus inferred `kind`, `package` and parsed value (resistance_ohm, ...).
    Use `load_project` to additionally merge the schematic's fields.
    """
    return _load_pcb(Path(path))[0]


def _load_pcb(path: Path) -> tuple[Board, dict[str, dict[str, str]]]:
    """load_pcb, also returning each footprint's raw property fields (by reference)."""
    pcb = parse_file(path)
    if head(pcb) != "kicad_pcb":
        raise ValueError(f"{path}: not a kicad_pcb file (top node {head(pcb)!r})")
    copper = _copper_layers(pcb)
    stackup, _ = _parse_stackup(pcb, copper)
    # stackup may name copper layers the (layers) table did not, or vice versa: trust stackup
    copper = [l.name for l in stackup if l.kind == "copper"] or copper
    nets = _Nets(pcb)

    components: list[Component] = []
    pads: list[Pad] = []
    fps: list[tuple[Node, Any]] = []
    fp_fields: dict[str, dict[str, str]] = {}
    for fp in list(find_all(pcb, "footprint")) + list(find_all(pcb, "module")):
        comp, fpads, xf = _footprint(fp, nets, copper)
        fps.append((fp, xf))
        pads.extend(fpads)
        if not comp.ref:
            continue
        fp_fields[comp.ref] = _fp_ref_value(fp)[2]
        _enrich(comp, lib_id="")
        components.append(comp)

    tracks: list[Track] = []
    for s in find_all(pcb, "segment"):
        tracks.append(Track(str(value(s, "layer", "F.Cu")), _xy(find(s, "start")),
                            _xy(find(s, "end")), num(find(s, "width"), 1, 0.0), nets.name(s)))
    for a in find_all(pcb, "arc"):                    # track arcs: segment into chords
        pts = arc_points_3(_xy(find(a, "start")), _xy(find(a, "mid")), _xy(find(a, "end")))
        lyr, w, n = str(value(a, "layer", "F.Cu")), num(find(a, "width"), 1, 0.0), nets.name(a)
        tracks.extend(Track(lyr, pts[i], pts[i + 1], w, n) for i in range(len(pts) - 1))

    vias: list[Via] = []
    for v in find_all(pcb, "via"):
        span = [x for x in atoms(find(v, "layers")) if str(x).endswith(".Cu")]
        span = sorted(span, key=_copper_sort_key) or [copper[0], copper[-1]]
        vias.append(Via(at=_xy(find(v, "at")), drill_mm=num(find(v, "drill"), 1, 0.0),
                        diameter_mm=num(find(v, "size"), 1, 0.0), net=nets.name(v),
                        layers=(str(span[0]), str(span[-1]))))

    zones: list[Zone] = []
    for z in find_all(pcb, "zone"):
        zlayers = atoms(find(z, "layers")) or [value(z, "layer", "")]
        net = str(value(z, "net_name", "")) or nets.name(z)
        for fpoly in find_all(z, "filled_polygon"):
            # KiCad stores fills "fractured": holes are joined to the outer edge by
            # zero-width slits, so each filled_polygon is a single hole-free ring.
            lyr = str(value(fpoly, "layer", zlayers[0] if zlayers else ""))
            pts = _pts(find(fpoly, "pts"))
            if len(pts) >= 3:
                zones.append(Zone(layer=lyr, net=net, outline=pts))

    outline, outline_holes = _outline(pcb, fps)
    if not outline:          # no usable Edge.Cuts: fall back to the bbox of everything
        xs = [p.at[0] for p in pads] + [t.start[0] for t in tracks] + [v.at[0] for v in vias]
        ys = [p.at[1] for p in pads] + [t.start[1] for t in tracks] + [v.at[1] for v in vias]
        if xs:
            x0, x1, y0, y1 = min(xs) - 1, max(xs) + 1, min(ys) - 1, max(ys) + 1
            outline = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]

    net_list = [n for n in nets.names if n]
    name = path.name.split(".kicad_pcb")[0]
    board = Board(name=name, outline=outline, stackup=stackup, components=components,
                  pads=pads, tracks=tracks, vias=vias, zones=zones, nets=net_list,
                  source=str(path), outline_holes=outline_holes)
    return board, fp_fields


def load_pcb_outline_holes(path: str | Path) -> list[list[Point]]:
    """Interior Edge.Cuts cut-outs (also stored in Board.outline_holes by load_pcb)."""
    pcb = parse_file(path)
    nets = _Nets(pcb)
    copper = _copper_layers(pcb)
    fps = [(fp, _footprint(fp, nets, copper)[2])
           for fp in list(find_all(pcb, "footprint")) + list(find_all(pcb, "module"))]
    return _outline(pcb, fps)[1]


# ====================================================================== values & kinds

_SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "k": 1e3,
       "K": 1e3, "M": 1e6, "G": 1e9, "meg": 1e6, "Meg": 1e6, "MEG": 1e6}
# "4k7", "2R2", "R010", "4n7", "1M5"  (multiplier letter used as the decimal point)
_RKM = re.compile(r"^(\d*)(R|r|L|l|F|f|meg|Meg|MEG|[pnuµμmkKMG])(\d+)$")
# "10k", "4.7uF", "100 nF", "0.5Ω", "1.5K", "2,2u", "10kohm"
_PLAIN = re.compile(r"^([+-]?\d+(?:[.,]\d+)?(?:[eE][+-]?\d+)?)\s*(meg|Meg|MEG|[pnuµμmkKMG])?\s*"
                    r"(Ω|ohms?|Ohms?|R|F|H|V|A|W|%|°C/W|C/W|K/W|°C|s|Hz)?$")


def parse_value(text: Any, kind: str | None = None) -> float | None:
    """Parse an engineering value string to a float in base SI units.

    Understands SI prefixes (p n u µ m k K M G meg), RKM notation ("4k7", "2R2", "R010",
    "4n7"), optional unit suffixes, and trailing annotations ("100nF/50V", "10k 1%").
    'm' is milli and 'M' is mega (SPICE-style 'meg' also accepted). Percentages become
    fractions ("92%" -> 0.92).

    For capacitors/inductors a bare number with neither prefix nor unit is ambiguous
    (KiCad users write "100" meaning 100 pF or 100 nF) and returns None.
    """
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).strip()
    if not s:
        return None
    s = s.replace("\u2126", "Ω").replace("Ohm", "Ω").replace("ohm", "Ω")
    s = re.sub(r"(\d)\s+(?=[a-zA-ZµμΩ°%])", r"\1", s)       # "10 kΩ" -> "10kΩ"
    # first token only: "100nF/50V", "10k 1%", "4.7uF_X7R" ("2,2u" keeps its decimal comma)
    s = re.split(r"[\s/_@;]|,(?=\D)", s, maxsplit=1)[0]
    m = _RKM.match(s)
    if m:
        whole, letter, frac = m.groups()
        mult = 1.0 if letter in "RrLlFf" else _SI[letter]
        return _tidy(float(f"{whole or 0}.{frac}") * mult)
    m = _PLAIN.match(s)
    if m:
        numtxt, prefix, unit = m.groups()
        v = float(numtxt.replace(",", "."))
        if prefix:
            v *= _SI[prefix]
        if unit == "%":
            v /= 100.0
        if not prefix and not unit and kind in ("capacitor", "inductor"):
            return None
        return _tidy(v)
    return None


def _tidy(v: float) -> float:
    """Drop binary noise from prefix scaling (4.7 * 1e-6 -> 4.7e-06, not 4.700000000000001e-06)."""
    return float(f"{v:.12g}")


# lib_id library/symbol hints -> kind (schematic lib_id like "Device:R_Small")
_LIB_KIND = [
    (r"^Regulator_Linear:", "regulator_linear"),
    (r"^Regulator_Switching:.*(boost|BOOST|Boost)", "other"),
    (r"^Regulator_Switching:", "regulator_buck"),
    (r"^Transistor_FET:|^Device:Q_[NP]MOS|^Device:Q_.*FET", "mosfet"),
    (r"^Transistor_BJT:|^Device:Q_(NPN|PNP)", "bjt"),
    (r"^MCU_", "mcu"),
    # Device library names are matched exactly-ish: "Device:C" must not catch "Device:Crystal"
    (r"^(Device:LED|LED:)", "led"),
    (r"^Device:D(_|$)|^Diode:", "diode"),
    (r"^Device:R(_|$)|^Device:R_Pack|^Resistor", "resistor"),
    (r"^Device:C(P)?(_|$)|^Capacitor", "capacitor"),
    (r"^Device:L(_|$)|^Device:Ferrite|^Inductor", "inductor"),
    (r"^Device:(Fuse|Polyfuse)|^Fuse", "fuse"),
    (r"^Connector", "connector"),
]
_MCU_RE = re.compile(r"STM32|ATMEGA|ATTINY|ATSAM|SAM[DE]\d|^PIC[_\d]|PIC24|dsPIC|RP2040|RP235|"
                     r"NRF5|nRF5|ESP32|ESP8266|MSP430|EFM32|LPC\d|GD32|CH32|nRF54", re.I)
_LDO_RE = re.compile(r"^(LM?78\d\d|78L?\d\d|79L?\d\d|LM317|LM1117|AMS1117|LD1117|LD39|MCP17\d\d|"
                     r"AP2112|AP7\d{3}|XC62\d\d|TLV7\d\d|TPS7[0-9A]|LP29\d\d|LP59\d\d|NCP1117|"
                     r"MIC5\d{3}|RT9\d{3}|HT7\d{3})|LDO", re.I)
_BUCK_RE = re.compile(r"^(TPS54|TPS62|TPS56|LM259\d|LM2676|LMR\d|MP1584|MP2\d{3}|AP63|"
                      r"LT86|LTC36|RT8\d{3}|SY8\d{3}|XL\d{4})|buck", re.I)
_FET_RE = re.compile(r"MOSFET|FET|^BSS|^IRF|^IRL|^AO\d|^AON|^Si\d|^DMN|^DMP|^DMG|^NTR|^FDN|^FDS|"
                     r"^CSD|^BSC|^IPB|^IPD|^2N7002|^PMV|^NX\d|^SQ\d|^BUK", re.I)
_BJT_RE = re.compile(r"NPN|PNP|^BC\d|^2N\d{4}|^MMBT|^PN2|^BD\d|^TIP\d|^MJ|^PBSS|^BCP|^BCX", re.I)


def infer_kind(ref: str, value: str = "", footprint: str = "", lib_id: str = "") -> str:
    """Guess model.Component.params['kind'] from lib_id, reference prefix, value, footprint."""
    # mechanical parts often reuse connector symbols ("CONN_1" mounting holes): check first
    if re.search(r"MountingHole|Fiducial|TestPoint|StitchingVia|Logo", footprint, re.I) or \
            lib_id.startswith("Mechanical:"):
        return "other"
    for pat, kind in _LIB_KIND:
        if lib_id and re.search(pat, lib_id):
            return kind
    prefix = re.match(r"[A-Za-z_#]*", ref).group(0).upper()
    fpn = footprint.split(":")[-1]
    v = value.strip()
    if prefix in ("R", "RN", "RV", "VR", "RP", "POT") or prefix.startswith("RS"):
        return "resistor"
    if prefix in ("C", "CP", "CE"):
        return "capacitor"
    if prefix in ("L",):
        return "inductor"
    if prefix in ("FB",):
        return "inductor" if "Inductor" in footprint else "other"
    if prefix in ("LED",) or (prefix in ("D", "DS") and re.search(r"LED", v + footprint, re.I)):
        return "led"
    if prefix in ("D", "CR", "ZD", "TVS"):
        return "diode"
    if prefix == "Q" or (prefix == "T" and re.search(r"TO-|SOT", fpn)):   # T: transformer or transistor
        if _FET_RE.search(v) or re.search(r"FET", lib_id, re.I):
            return "mosfet"
        if _BJT_RE.search(v):
            return "bjt"
        return "other"                     # transistor of unknown type: do not guess
    if prefix in ("J", "P", "CN", "CON", "X", "USB", "JP"):
        return "connector"
    if prefix in ("F", "PTC"):
        return "fuse"
    if prefix in ("U", "IC", "VR", "PS"):
        if _MCU_RE.search(v):
            return "mcu"
        if _BUCK_RE.search(v):
            return "regulator_buck"
        if _LDO_RE.search(v):
            return "regulator_linear"
        return "ic"
    return "other"


_VALUE_PARAM = {"resistor": "resistance_ohm", "capacitor": "capacitance_f",
                "inductor": "inductance_h"}


def _enrich(comp: Component, lib_id: str) -> None:
    """Fill kind / package / parsed value params (never overwrites explicit fields)."""
    p = comp.params
    if lib_id:
        p.setdefault("lib_id", lib_id)
    kind = p.get("kind") or infer_kind(comp.ref, comp.value, comp.footprint, p.get("lib_id", ""))
    p["kind"] = kind
    if comp.footprint:
        p.setdefault("package", comp.footprint.split(":")[-1])
    key = _VALUE_PARAM.get(kind)
    if key and key not in p:
        v = parse_value(comp.value, kind)
        if v is not None:
            p[key] = v
    if kind == "mcu" and "mcu_part" not in p and comp.value:
        p["mcu_part"] = comp.value


# ====================================================================== schematic fields

# normalised field name -> (model param key, parse numeric?)
_FIELD_MAP: dict[str, tuple[str, bool]] = {
    "rdson": ("rds_on_ohm", True), "rdsonohm": ("rds_on_ohm", True), "rds": ("rds_on_ohm", True),
    "rdsontc": ("rds_on_tc", True), "rdsontempco": ("rds_on_tc", True),
    "thetaja": ("theta_ja_c_w", True), "θja": ("theta_ja_c_w", True), "rthja": ("theta_ja_c_w", True),
    "rja": ("theta_ja_c_w", True), "thetajac": ("theta_ja_c_w", True),
    "thetajc": ("theta_jc_c_w", True), "θjc": ("theta_jc_c_w", True), "rthjc": ("theta_jc_c_w", True),
    "thetajb": ("theta_jb_c_w", True), "θjb": ("theta_jb_c_w", True), "rthjb": ("theta_jb_c_w", True),
    "tjmax": ("tj_max_c", True), "tj": ("tj_max_c", True), "tjmaxc": ("tj_max_c", True),
    "vf": ("vf_v", True), "forwardvoltage": ("vf_v", True),
    "iq": ("quiescent_a", True), "quiescent": ("quiescent_a", True), "quiescentcurrent": ("quiescent_a", True),
    "efficiency": ("efficiency", True), "eff": ("efficiency", True),
    "power": ("power_w", True), "pd": ("power_w", True), "powerw": ("power_w", True),
    "dissipation": ("power_w", True),
    "current": ("current_rating_a", True), "currentrating": ("current_rating_a", True),
    "irated": ("current_rating_a", True), "imax": ("current_rating_a", True),
    "package": ("package", False), "mcu": ("mcu_part", False), "mcupart": ("mcu_part", False),
    "kind": ("kind", False),
    # SPICE: KiCad 7+ Sim.* fields and KiCad 6 legacy Spice_* fields
    "simlibrary": ("spice_model", False), "spicelibfile": ("spice_model", False),
    "simname": ("spice_subckt", False), "spicemodel": ("spice_subckt", False),
}
# fields that are bookkeeping, not engineering data
_SKIP_FIELDS = {"reference", "value", "footprint", "datasheet", "description", "sheetfile",
                "sheetname", "kifpfilters", "kidescription", "kikeywords", "intersheetrefs"}


def _norm(name: str) -> str:
    n = name.lower()
    n = n.replace("(on)", "on").replace("_", "").replace(".", "").replace("-", "")
    return re.sub(r"[\s()\[\]]", "", n)


def map_field(name: str, val: str) -> tuple[str, Any] | None:
    """Map one symbol/footprint field to (param key, value), or None to skip it.

    Well-known names go to model.py keys with numeric parsing ("12 mΩ" -> 0.012); unknown
    fields are kept under their original name as strings.
    """
    n = _norm(name)
    if n in _SKIP_FIELDS or name.startswith("ki_"):
        return None
    if val is None or str(val).strip() in ("", "~"):
        return None
    if n in _FIELD_MAP:
        key, numeric = _FIELD_MAP[n]
        if numeric:
            v = parse_value(val)
            return (key, v) if v is not None else (name, str(val))
        return key, str(val)
    return name, str(val)


def _params_from_fields(fields: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in fields.items():
        r = map_field(k, v)
        if r:
            out[r[0]] = r[1]
    return out


def _find_sheet_file(name: str, *dirs: Path) -> Path | None:
    for d in dirs:
        for cand in (d / name, d / (name + ".gz")):
            if cand.exists():
                return cand
    return None


def load_schematic(path: str | Path) -> dict[str, dict[str, Any]]:
    """All placed symbols of a schematic hierarchy, keyed by reference.

    Each entry: {"value", "footprint", "lib_id", "fields": {name: str}}. Power symbols
    (#PWR, #FLG) are skipped. Sub-sheets are followed recursively (each file once).
    Multi-instance sheets: every reference listed in the symbol's (instances ...) /
    the root's (symbol_instances ...) gets the entry.
    """
    root = Path(path)
    out: dict[str, dict[str, Any]] = {}
    seen: set[Path] = set()
    # KiCad 6: root (symbol_instances (path "/sheet/.../symuuid" (reference "R1") ...))
    uuid_refs: dict[str, set[str]] = {}

    def visit(p: Path) -> None:
        rp = p.resolve()
        if rp in seen:
            return
        seen.add(rp)
        sch = parse_file(p)
        si = find(sch, "symbol_instances")
        for ip in find_all(si, "path") if si is not None else []:
            r = value(ip, "reference")
            if r:
                uuid_refs.setdefault(str(ip[1]).rsplit("/", 1)[-1], set()).add(str(r))
        for sym in find_all(sch, "symbol"):
            lib_id = str(value(sym, "lib_id", ""))
            fields = {str(pr[1]): str(pr[2]) for pr in find_all(sym, "property") if len(pr) >= 3}
            refs = {fields.get("Reference", "")}
            for inst in _walk_heads(sym, "reference"):   # (instances (project (path (reference ..))))
                if len(inst) >= 2:
                    refs.add(str(inst[1]))
            entry = {"value": fields.get("Value", ""), "footprint": fields.get("Footprint", ""),
                     "lib_id": lib_id, "fields": fields, "_uuid": str(value(sym, "uuid", ""))}
            for r in refs:
                if r and not r.startswith("#") and "?" not in r:
                    out.setdefault(r, entry)
            if entry["_uuid"]:
                out.setdefault("\0uuid:" + entry["_uuid"], entry)
        for sh in find_all(sch, "sheet"):
            props = {str(pr[1]): str(pr[2]) for pr in find_all(sh, "property") if len(pr) >= 3}
            fname = props.get("Sheetfile") or props.get("Sheet file")
            if fname:
                sub = _find_sheet_file(fname, p.parent, root.parent)
                if sub is not None:
                    visit(sub)

    visit(root)
    # resolve KiCad 6 symbol_instances (references of symbols in multi-instance sheets)
    for uid, refs in uuid_refs.items():
        e = out.get("\0uuid:" + uid)
        if e:
            for r in refs:
                if not r.startswith("#"):
                    out.setdefault(r, e)
    return {k: {kk: vv for kk, vv in v.items() if kk != "_uuid"}
            for k, v in out.items() if not k.startswith("\0")}


def _walk_heads(node: Node, name: str):
    for c in node[1:]:
        if isinstance(c, list) and c:
            if c[0] == name:
                yield c
            elif c[0] in ("instances", "project", "path"):
                yield from _walk_heads(c, name)


def find_schematic(pcb_path: str | Path) -> Path | None:
    """Sibling root schematic: same stem, .kicad_sch or .kicad_sch.gz."""
    p = Path(pcb_path)
    stem = p.name.split(".kicad_pcb")[0]
    return _find_sheet_file(stem + ".kicad_sch", p.parent)


def load_project(pcb_path: str | Path) -> Board:
    """load_pcb + merge the sibling schematic's symbol fields into Component.params.

    Schematic fields win over footprint properties for the same key; the PCB's value and
    footprint stay authoritative for Component.value/footprint (they are what is built),
    but empty ones are filled from the schematic. `kind` and parsed values are re-derived
    using the schematic lib_id (e.g. "Regulator_Linear:AMS1117-3.3").
    """
    board, fp_fields = _load_pcb(Path(pcb_path))
    sch_path = find_schematic(pcb_path)
    if sch_path is None:
        return board
    syms = load_schematic(sch_path)
    for comp in board.components:
        s = syms.get(comp.ref)
        if not s:
            continue
        comp.value = comp.value or s["value"]
        comp.footprint = comp.footprint or s["footprint"]
        # rebuild from explicit fields only, so derived keys are recomputed with lib_id
        params = _params_from_fields(fp_fields.get(comp.ref, {}))
        params.update(_params_from_fields(s["fields"]))
        if "body_size_mm" in comp.params:
            params.setdefault("body_size_mm", comp.params["body_size_mm"])
        comp.params = params
        _enrich(comp, lib_id=s["lib_id"])
    board.source = f"{board.source} + {sch_path}"
    return board
