"""Case simulation: lumped thermal network of a PCB inside an enclosure + material limits.

Network (steady state, all temperatures degC)::

    Q -> [board] --conv (h_board, natural)--> [internal air] --conv (h_in per face)--> [wall_in f]
          [board] --radiation (grey, board <-> each inner face)-----------------------> [wall_in f]
          [internal air] --vent air exchange (stack effect, m_dot*cp)--> ambient
          [wall_in f] --conduction k*A/t--> [wall_out f] --conv (natural/forced) + rad--> ambient
          adjacent faces coupled by in-plane wall conduction (matters for metal enclosures)

f runs over the six faces (top, bottom, x-, x+, y-, y+).  All convection coefficients and
linearised radiation conductances depend on the temperatures, so the network is solved
as a linear system and re-linearised until temperatures change < 1e-6 degC.

Correlations (Incropera, DeWitt, Bergman, Lavine, "Fundamentals of Heat and Mass
Transfer", 6th/7th ed., ch. 7 and 9; same forms in Cengel & Ghajar ch. 9):
  vertical plate      Churchill & Chu (1975), full Ra range        (Incropera eq. 9.26)
  hot plate facing up / cold facing down   0.54 Ra^1/4 (Ra<1e7), 0.15 Ra^1/3   (eq. 9.30/31)
  hot plate facing down / cold facing up   0.27 Ra^1/4                         (6th ed. 9.32)
  horizontal cavity heated from below      Hollands et al. (1975)              (eq. 9.49 area)
  vertical rectangular cavity               Catton / MacGregor-Emery           (eq. 9.50-9.53)
  forced flow, flat plate average           0.664 Re^1/2 Pr^1/3 / mixed 0.037Re^0.8-871
  mixed convection                          Nu^3 = Nu_N^3 + Nu_F^3 (Churchill 1977; Incropera 9.9)
Air properties: Sutherland's law for viscosity and conductivity (agree with Incropera
Table A.4 to <1 % between 250 and 400 K), ideal gas density, beta = 1/T_film.

Vents: buoyancy-driven (stack) flow through a low and a high opening (ASHRAE Handbook
Fundamentals 2017, ch. 16 "Ventilation and Infiltration", eq. 38 natural ventilation):
    V_dot = Cd * A_eff * sqrt(2 g H (T_in - T_out) / T_in),   1/A_eff^2 = 1/A_lo^2 + 1/A_hi^2
with Cd = 0.6 (sharp-edged orifice), vents_area split equally between low and high
openings and H = vertical distance between them (default 0.8 x inner height).
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

import numpy as np

from ..materials import Material, get_material
from ..model import Board, Finding, LoadCase, SimResult

SIGMA = 5.670374419e-8
G0 = 9.80665
P_ATM = 101325.0
R_AIR = 287.05
CP_AIR = 1007.0
FACES = ("top", "bottom", "x-", "x+", "y-", "y+")


# ------------------------------------------------------------------ air properties

def air_props(t_c: float) -> dict[str, float]:
    """Dry air at 1 atm. Sutherland's law for mu and k (White, Viscous Fluid Flow, 3rd ed.)."""
    T = t_c + 273.15
    mu = 1.716e-5 * (T / 273.15) ** 1.5 * (273.15 + 110.4) / (T + 110.4)
    k = 0.0241 * (T / 273.15) ** 1.5 * (273.15 + 194.0) / (T + 194.0)
    rho = P_ATM / (R_AIR * T)
    nu = mu / rho
    alpha = k / (rho * CP_AIR)
    return {"T_K": T, "mu": mu, "k": k, "rho": rho, "cp": CP_AIR, "nu": nu,
            "alpha": alpha, "Pr": nu / alpha, "beta": 1.0 / T}


# ------------------------------------------------------------------ correlations

def nu_vertical_plate(ra: float, pr: float) -> float:
    """Churchill & Chu (1975) average Nu, vertical isothermal plate, all Ra."""
    ra = max(ra, 0.0)
    return (0.825 + 0.387 * ra ** (1 / 6) / (1 + (0.492 / pr) ** (9 / 16)) ** (8 / 27)) ** 2


def nu_horizontal_up(ra: float) -> float:
    """Hot surface facing up (or cold facing down); L = A/P. Incropera eq. 9.30/9.31."""
    ra = max(ra, 0.0)
    return 0.54 * ra ** 0.25 if ra <= 1e7 else 0.15 * ra ** (1 / 3)


def nu_horizontal_down(ra: float) -> float:
    """Hot surface facing down (or cold facing up); L = A/P. 0.27 Ra^1/4 (McAdams;
    Incropera 6th ed. eq. 9.32; 7th ed. uses 0.52 Ra^1/5, within ~10 % for 1e5..1e8)."""
    return 0.27 * max(ra, 0.0) ** 0.25


def nu_flat_plate_forced(re: float, pr: float) -> float:
    """Average Nu over a flat plate in parallel flow (laminar, or mixed if Re > 5e5)."""
    if re <= 5e5:
        return 0.664 * re ** 0.5 * pr ** (1 / 3)
    return (0.037 * re ** 0.8 - 871.0) * pr ** (1 / 3)


def nu_horizontal_cavity(ra: float) -> float:
    """Hollands et al. (1975) horizontal air layer heated from below (Ra based on gap)."""
    return 1.0 + 1.44 * max(0.0, 1 - 1708.0 / max(ra, 1e-12)) + \
        max(0.0, (ra / 5830.0) ** (1 / 3) - 1.0)


def nu_vertical_cavity(ra: float, pr: float, aspect_h_over_l: float) -> float:
    """Rectangular vertical cavity, Ra based on gap L (Incropera eqs. 9.50-9.53)."""
    a = aspect_h_over_l
    if ra < 1e3:
        return 1.0
    if a < 2:
        return max(1.0, 0.18 * (pr / (0.2 + pr) * ra) ** 0.29)
    if a <= 10:
        return max(1.0, 0.22 * (pr / (0.2 + pr) * ra) ** 0.28 * a ** -0.25)
    return max(1.0, 0.42 * ra ** 0.25 * pr ** 0.012 * a ** -0.3)


def rayleigh(t_surf_c: float, t_fluid_c: float, length_m: float) -> tuple[float, dict]:
    p = air_props(0.5 * (t_surf_c + t_fluid_c))
    ra = G0 * p["beta"] * abs(t_surf_c - t_fluid_c) * length_m ** 3 / (p["nu"] * p["alpha"])
    return ra, p


def h_natural(kind: str, t_surf_c: float, t_fluid_c: float, length_m: float) -> float:
    """Natural-convection h (W/m2K) for a surface at t_surf in quiescent fluid at t_fluid.

    kind: "vertical" | "up" (horizontal surface whose fluid is above it) |
          "down" (horizontal surface whose fluid is below it).
    Stability (hot-up vs hot-down) is decided from the sign of the temperature difference.
    """
    dT = t_surf_c - t_fluid_c
    if abs(dT) < 1e-3:
        dT = 1e-3 if dT >= 0 else -1e-3
        t_surf_c = t_fluid_c + dT
    ra, p = rayleigh(t_surf_c, t_fluid_c, length_m)
    if kind == "vertical":
        nu = nu_vertical_plate(ra, p["Pr"])
    elif kind == "up":       # fluid above the surface
        nu = nu_horizontal_up(ra) if dT > 0 else nu_horizontal_down(ra)
    elif kind == "down":     # fluid below the surface
        nu = nu_horizontal_down(ra) if dT > 0 else nu_horizontal_up(ra)
    else:
        raise ValueError(kind)
    return nu * p["k"] / length_m


def h_forced_plate(v_m_s: float, length_m: float, t_film_c: float) -> float:
    p = air_props(t_film_c)
    re = v_m_s * length_m / p["nu"]
    return nu_flat_plate_forced(re, p["Pr"]) * p["k"] / length_m


def h_mixed(h_nat: float, h_forced: float) -> float:
    return (h_nat ** 3 + h_forced ** 3) ** (1 / 3)


def h_rad_lin(t1_c: float, t2_c: float) -> float:
    """sigma*(T1^2+T2^2)(T1+T2): multiply by emissivity factor to get W/m2K."""
    a, b = t1_c + 273.15, t2_c + 273.15
    return SIGMA * (a * a + b * b) * (a + b)


def stack_flow_m3_s(vents_area_m2: float, height_m: float, t_in_c: float, t_out_c: float,
                    cd: float = 0.6, low_fraction: float = 0.5) -> float:
    """Buoyancy (stack-effect) volume flow through a low + a high opening (ASHRAE)."""
    if vents_area_m2 <= 0 or height_m <= 0 or t_in_c <= t_out_c:
        return 0.0
    a_lo = vents_area_m2 * low_fraction
    a_hi = vents_area_m2 * (1 - low_fraction)
    if a_lo <= 0 or a_hi <= 0:
        return 0.0
    a_eff = 1.0 / math.sqrt(1 / a_lo ** 2 + 1 / a_hi ** 2)
    return cd * a_eff * math.sqrt(2 * G0 * height_m * (t_in_c - t_out_c) / (t_in_c + 273.15))


# ------------------------------------------------------------------ geometry

def _face_geometry(inner: tuple[float, float, float], wall: float) -> dict[str, dict]:
    X, Y, Z = inner
    Xo, Yo, Zo = X + 2 * wall, Y + 2 * wall, Z + 2 * wall
    g = {
        "top": dict(ai=X * Y, ao=Xo * Yo, orient="h", lin=X * Y / (2 * (X + Y)),
                    lout=Xo * Yo / (2 * (Xo + Yo)), flow_l=Xo),
        "bottom": dict(ai=X * Y, ao=Xo * Yo, orient="h", lin=X * Y / (2 * (X + Y)),
                       lout=Xo * Yo / (2 * (Xo + Yo)), flow_l=Xo),
        "x-": dict(ai=Y * Z, ao=Yo * Zo, orient="v", lin=Z, lout=Zo, flow_l=Yo),
        "x+": dict(ai=Y * Z, ao=Yo * Zo, orient="v", lin=Z, lout=Zo, flow_l=Yo),
        "y-": dict(ai=X * Z, ao=Xo * Zo, orient="v", lin=Z, lout=Zo, flow_l=Xo),
        "y+": dict(ai=X * Z, ao=Xo * Zo, orient="v", lin=Z, lout=Zo, flow_l=Xo),
    }
    return g


def _adjacent_pairs(inner: tuple[float, float, float]) -> list[tuple[str, str, float, float]]:
    """(face1, face2, shared edge length, centre-to-centre path length along the wall)."""
    X, Y, Z = inner
    pairs = []
    for h in ("top", "bottom"):
        pairs += [(h, "x-", Y, X / 2 + Z / 2), (h, "x+", Y, X / 2 + Z / 2),
                  (h, "y-", X, Y / 2 + Z / 2), (h, "y+", X, Y / 2 + Z / 2)]
    for a in ("x-", "x+"):
        for b in ("y-", "y+"):
            pairs.append((a, b, Z, Y / 2 + X / 2))
    return pairs


# ------------------------------------------------------------------ engine

@dataclass
class _Cond:
    i: int
    j: int | None      # None = ambient
    g: float
    path: str


def solve_enclosure(q_w: float,
                    inner_size_mm: tuple[float, float, float],
                    wall_mm: float,
                    material: Material | str,
                    ambient_c: float = 25.0,
                    airflow_m_s: float = 0.0,
                    vents_area_mm2: float = 0.0,
                    board_size_mm: tuple[float, float] | None = None,
                    board_thickness_mm: float = 1.6,
                    standoff_mm: float = 5.0,
                    mounting: str = "standoffs",
                    board_orientation: str = "horizontal",
                    board_emissivity: float = 0.9,
                    bottom: str = "on_surface",
                    internal_model: str = "surfaces",
                    vent_cd: float = 0.6,
                    vent_separation_mm: float | None = None,
                    fixed_h_in: float | None = None,
                    fixed_h_out: float | None = None,
                    radiation: bool = True,
                    lateral_conduction: bool = True,
                    tol_c: float = 1e-6,
                    max_iter: int = 500) -> dict[str, Any]:
    """Solve the steady enclosure network. Returns a JSON-safe dict (see module doc).

    bottom: "on_surface" (enclosure stands on an insulating surface; bottom face adiabatic
            to the outside) or "free" (all six faces exchange heat, e.g. wall/pole mounted).
    internal_model: "surfaces" (board and walls exchange with a well-mixed air node via
            plate correlations) or "cavity" (board-to-lid via Hollands horizontal-cavity
            correlation; walls via plate correlations) - used as model-form sensitivity.
    fixed_h_in / fixed_h_out: force constant convection coefficients (analytic tests).
    """
    mat = get_material(material) if isinstance(material, str) else material
    X, Y, Z = (d / 1000.0 for d in inner_size_mm)
    t = wall_mm / 1000.0
    if min(X, Y, Z) <= 0 or t <= 0:
        raise ValueError("enclosure dimensions and wall thickness must be > 0")
    geo = _face_geometry((X, Y, Z), t)
    if board_size_mm is None:
        board_size_mm = (0.8 * inner_size_mm[0], 0.8 * inner_size_mm[1])
    bx, by = (d / 1000.0 for d in board_size_mm)
    tb = board_thickness_mm / 1000.0
    a_b = bx * by
    flush = mounting == "flush"
    s = 0.0 if flush else standoff_mm / 1000.0
    vertical_board = board_orientation == "vertical"
    if vertical_board and internal_model == "cavity":
        internal_model = "surfaces"
    gap_top = max(Z - s - tb, 1e-4)
    gap_bot = max(s, 1e-4)
    h_sep = (vent_separation_mm / 1000.0) if vent_separation_mm is not None else 0.8 * Z
    k_wall = mat.k_w_mk
    eps_w = mat.emissivity

    # node indices
    NB, NA = 0, 1
    WI = {f: 2 + i for i, f in enumerate(FACES)}
    WO = {f: 8 + i for i, f in enumerate(FACES)}
    n = 14

    # board-side radiative view split: top side sees lid + half of the side walls,
    # bottom side sees floor + other half (uniform irradiation within each hemisphere).
    side_area = sum(geo[f]["ai"] for f in ("x-", "x+", "y-", "y+"))
    if vertical_board:
        total = sum(geo[f]["ai"] for f in FACES)
        view = {f: 2 * a_b * geo[f]["ai"] / total for f in FACES}   # board-area weights
    else:
        up = geo["top"]["ai"] + 0.5 * side_area
        dn = geo["bottom"]["ai"] + 0.5 * side_area
        view = {"top": a_b * geo["top"]["ai"] / up,
                "bottom": 0.0 if flush else a_b * geo["bottom"]["ai"] / dn}
        for f in ("x-", "x+", "y-", "y+"):
            view[f] = a_b * 0.5 * geo[f]["ai"] / up + (0.0 if flush else
                                                       a_b * 0.5 * geo[f]["ai"] / dn)

    exposed = [f for f in FACES if not (f == "bottom" and bottom == "on_surface")]

    T = np.full(n, ambient_c + max(q_w, 0.0) * 0.5 + 0.5)
    hist: dict[str, Any] = {}
    it = 0
    for it in range(1, max_iter + 1):
        conds: list[_Cond] = []
        h_in: dict[str, float] = {}
        h_out_conv: dict[str, float] = {}
        h_out_rad: dict[str, float] = {}
        Ta = T[NA]
        Tb = T[NB]
        p_in = air_props(Ta)

        # ---- board -> internal air
        if fixed_h_in is not None:
            hb_top = hb_bot = fixed_h_in
        elif vertical_board:
            hb_top = hb_bot = h_natural("vertical", Tb, Ta, by)
        elif internal_model == "cavity":
            ra_c = G0 * p_in["beta"] * abs(Tb - T[WI["top"]]) * gap_top ** 3 / \
                (p_in["nu"] * p_in["alpha"])
            hb_top = 2 * nu_horizontal_cavity(ra_c) * p_in["k"] / gap_top
            hb_bot = 2 * p_in["k"] / gap_bot          # stable layer: conduction
        else:
            lb = a_b / (2 * (bx + by))
            hb_top = max(h_natural("up", Tb, Ta, lb), 2 * p_in["k"] / gap_top)
            hb_bot = max(h_natural("down", Tb, Ta, lb), 2 * p_in["k"] / gap_bot)
        if flush:
            hb_bot = 0.0
        conds.append(_Cond(NB, NA, hb_top * a_b, "board_conv_top"))
        if hb_bot > 0:
            conds.append(_Cond(NB, NA, hb_bot * a_b, "board_conv_bottom"))
        if flush:   # board back pressed on the floor through ~0.5 mm air/roughness gap
            g_contact = p_in["k"] / 0.5e-3 * a_b
            conds.append(_Cond(NB, WI["bottom"], g_contact, "board_contact_floor"))

        # ---- board radiation to inner faces
        if radiation:
            for f in FACES:
                ab_f = view[f]
                if ab_f <= 0:
                    continue
                r = (1 - board_emissivity) / (board_emissivity * ab_f) + 1 / ab_f + \
                    (1 - eps_w) / (eps_w * geo[f]["ai"])
                conds.append(_Cond(NB, WI[f], h_rad_lin(Tb, T[WI[f]]) / r, f"board_rad_{f}"))

        # ---- internal air -> inner walls
        for f in FACES:
            tw = T[WI[f]]
            ai = geo[f]["ai"]
            if fixed_h_in is not None:
                h = fixed_h_in
            elif geo[f]["orient"] == "v":
                h = h_natural("vertical", tw, Ta, geo[f]["lin"])
            elif f == "top":
                if internal_model == "cavity" and not vertical_board:
                    h = 2 * nu_horizontal_cavity(
                        G0 * p_in["beta"] * abs(Tb - tw) * gap_top ** 3 /
                        (p_in["nu"] * p_in["alpha"])) * p_in["k"] / gap_top
                    ai_eff = a_b
                    h = h * ai_eff / ai + h_natural("down", tw, Ta, geo[f]["lin"]) * \
                        (ai - ai_eff) / ai
                else:
                    h = h_natural("down", tw, Ta, geo[f]["lin"])   # lid: air is below it
                    if not vertical_board:
                        h = max(h, 2 * p_in["k"] / gap_top * a_b / ai)
            else:
                h = h_natural("up", tw, Ta, geo[f]["lin"])         # floor: air above it
                if not vertical_board and not flush:
                    h = max(h, 2 * p_in["k"] / gap_bot * a_b / ai)
            h_in[f] = h
            conds.append(_Cond(NA, WI[f], h * ai, f"air_conv_{f}"))

        # ---- conduction through the walls
        for f in FACES:
            am = 0.5 * (geo[f]["ai"] + geo[f]["ao"])
            conds.append(_Cond(WI[f], WO[f], k_wall * am / t, f"wall_cond_{f}"))
        if lateral_conduction:
            for a, b, edge, dist in _adjacent_pairs((X, Y, Z)):
                g = k_wall * (t / 2) * edge / dist
                conds.append(_Cond(WI[a], WI[b], g, "lateral"))
                conds.append(_Cond(WO[a], WO[b], g, "lateral"))

        # ---- outside
        for f in exposed:
            to = T[WO[f]]
            ao = geo[f]["ao"]
            if fixed_h_out is not None:
                hc = fixed_h_out
            else:
                if geo[f]["orient"] == "v":
                    hn = h_natural("vertical", to, ambient_c, geo[f]["lout"])
                elif f == "top":
                    hn = h_natural("up", to, ambient_c, geo[f]["lout"])
                else:
                    hn = h_natural("down", to, ambient_c, geo[f]["lout"])
                if airflow_m_s > 0:
                    hf = h_forced_plate(airflow_m_s, geo[f]["flow_l"], 0.5 * (to + ambient_c))
                    hc = h_mixed(hn, hf)
                else:
                    hc = hn
            hr = eps_w * h_rad_lin(to, ambient_c) if radiation else 0.0
            h_out_conv[f] = hc
            h_out_rad[f] = hr
            conds.append(_Cond(WO[f], None, hc * ao, f"out_conv_{f}"))
            if hr > 0:
                conds.append(_Cond(WO[f], None, hr * ao, f"out_rad_{f}"))

        # ---- vents
        vflow = stack_flow_m3_s(vents_area_mm2 * 1e-6, h_sep, Ta, ambient_c, vent_cd)
        rho_amb = air_props(ambient_c)["rho"]
        g_vent = rho_amb * vflow * CP_AIR
        if g_vent > 0:
            conds.append(_Cond(NA, None, g_vent, "vent"))

        # ---- assemble and solve
        K = np.zeros((n, n))
        rhs = np.zeros(n)
        rhs[NB] += q_w
        for c in conds:
            K[c.i, c.i] += c.g
            if c.j is None:
                rhs[c.i] += c.g * ambient_c
            else:
                K[c.j, c.j] += c.g
                K[c.i, c.j] -= c.g
                K[c.j, c.i] -= c.g
        K += np.eye(n) * 1e-12
        T_new = np.linalg.solve(K, rhs)
        delta = float(np.max(np.abs(T_new - T)))
        T = 0.5 * T + 0.5 * T_new if it > 1 else T_new
        hist = dict(conds=conds, h_in=h_in, h_out_conv=h_out_conv, h_out_rad=h_out_rad,
                    vflow=vflow, hb=(hb_top, hb_bot))
        if delta < tol_c:
            T = T_new
            break
    converged = delta < tol_c

    # heat flows on the final linearisation (exact for convection and radiation)
    paths: dict[str, float] = {}
    for c in hist["conds"]:
        tj = ambient_c if c.j is None else T[c.j]
        q = c.g * (T[c.i] - tj)
        key = c.path
        for pre in ("board_rad_", "air_conv_", "wall_cond_", "out_conv_", "out_rad_"):
            if key.startswith(pre):
                paths.setdefault(pre.rstrip("_") + "_total", 0.0)
                paths[pre.rstrip("_") + "_total"] += q
        if key != "lateral":
            paths[key] = paths.get(key, 0.0) + q
    q_out = paths.get("out_conv_total", 0.0) + paths.get("out_rad_total", 0.0) + \
        paths.get("vent", 0.0)
    a_exposed = sum(geo[f]["ao"] for f in exposed)
    rise = float(T[NA] - ambient_c)
    r6 = lambda v: round(float(v), 6)  # noqa: E731
    return {
        "q_w": q_w,
        "ambient_c": ambient_c,
        "internal_air_c": r6(T[NA]),
        "internal_air_rise_c": r6(rise),
        "board_surface_c": r6(T[NB]),
        "wall_inner_c": {f: r6(T[WI[f]]) for f in FACES},
        "wall_outer_c": {f: r6(T[WO[f]]) for f in FACES},
        "wall_inner_max_c": r6(max(T[WI[f]] for f in FACES)),
        "wall_outer_max_c": r6(max(T[WO[f]] for f in FACES)),
        "heat_paths_w": {k: r6(v) for k, v in paths.items()},
        "h_in_w_m2k": {f: r6(v) for f, v in hist["h_in"].items()},
        "h_out_conv_w_m2k": {f: r6(v) for f, v in hist["h_out_conv"].items()},
        "h_out_rad_w_m2k": {f: r6(v) for f, v in hist["h_out_rad"].items()},
        "h_board_w_m2k": [r6(v) for v in hist["hb"]],
        "vent_flow_m3_s": r6(hist["vflow"]),
        "exposed_outer_area_m2": r6(a_exposed),
        "effective_h_w_m2k": r6(q_w / (a_exposed * rise)) if rise > 1e-9 else None,
        "energy_balance_error_w": r6(q_w - q_out),
        "iterations": it,
        "converged": bool(converged),
        "material": mat.key,
        "internal_model": internal_model,
    }


# ------------------------------------------------------------------ material checks

def check_material_limits(material: Material, wall_max_c: float, air_c: float,
                          board_c: float | None = None, margin_c: float = 10.0,
                          where: str = "enclosure") -> list[Finding]:
    """Compare enclosure temperatures with the material's softening / use limits."""
    out: list[Finding] = []
    lim = material.softening_limit_c()
    hot = max(wall_max_c, air_c) if material.kind == "polymer" else wall_max_c
    # for polymers, judge against the hotter of inner wall and internal air: thin bosses,
    # clips and standoffs sit in the internal air and lose stiffness at that temperature.
    label = "HDT@0.45MPa" if material.hdt_045_c is not None else "softening limit"
    if lim is not None:
        if hot > lim:
            out.append(Finding("error", where,
                               f"{material.key} reaches {hot:.1f} degC, above its {label} "
                               f"{lim:.0f} degC: walls/standoffs will soften and creep",
                               value=round(hot, 2), limit=lim, unit="degC"))
        elif hot > lim - margin_c:
            out.append(Finding("warning", where,
                               f"{material.key} reaches {hot:.1f} degC, within {margin_c:.0f} "
                               f"degC of its {label} {lim:.0f} degC",
                               value=round(hot, 2), limit=lim, unit="degC"))
    if material.max_use_c is not None and hot > material.max_use_c and \
            (lim is None or hot <= lim):
        out.append(Finding("warning", where,
                           f"{material.key} at {hot:.1f} degC exceeds its long-term "
                           f"continuous-use temperature {material.max_use_c:.0f} degC "
                           "(ageing, embrittlement, creep over months)",
                           value=round(hot, 2), limit=material.max_use_c, unit="degC"))
    if board_c is not None and lim is not None and material.kind == "polymer" and \
            board_c > lim - margin_c:
        out.append(Finding("warning", "standoffs",
                           f"board surface ~{board_c:.1f} degC where it touches the "
                           f"{material.key} standoffs (limit {lim:.0f} degC): standoffs may "
                           "creep under screw preload; use metal inserts/spacers",
                           value=round(board_c, 2), limit=lim, unit="degC"))
    return out


# ------------------------------------------------------------------ board helpers

def _polygon_area_mm2(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    s = 0.0
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
        s += x1 * y2 - x2 * y1
    return abs(s) / 2


def _bbox(pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _total_power(board: Board, load: LoadCase, options: dict) -> tuple[float, str]:
    if options.get("power_w") is not None:
        return float(options["power_w"]), "options.power_w"
    if load.dissipation_w:
        return float(sum(load.dissipation_w.values())), "load.dissipation_w"
    q = 0.0
    for c in board.components:
        ov = load.overrides.get(c.ref, {})
        p = ov.get("power_w", c.params.get("power_w"))
        if p:
            q += float(p)
    return q, "component power_w params/overrides"


# ------------------------------------------------------------------ CAD (optional)

def build_enclosure_cad(board: Board, enc, out_dir: str, standoff_mm: float = 5.0,
                        edge_tol_mm: float = 3.0, clearance_mm: float = 1.0,
                        default_connector_height_mm: float = 8.0) -> dict[str, Any]:
    """Generate a simple box (base + lid) with standoffs and edge-connector openings.

    Needs `cadquery` (optional). Writes base/lid STEP and STL into out_dir. CAD frame:
    origin at outer corner, +z up, KiCad y is flipped (CAD y = -KiCad y).
    """
    try:
        import cadquery as cq  # type: ignore
    except Exception as e:  # pragma: no cover - depends on environment
        return {"ok": False, "reason": f"cadquery not available: {e}"}
    import os
    os.makedirs(out_dir, exist_ok=True)
    X, Y, Z = enc.inner_size_mm
    t = enc.wall_mm
    Xo, Yo = X + 2 * t, Y + 2 * t
    minx, miny, maxx, maxy = _bbox(board.outline)
    bw, bh = maxx - minx, maxy - miny
    ox = t + (X - bw) / 2
    oy = t + (Y - bh) / 2
    so = 0.0 if enc.mounting == "flush" else standoff_mm
    z_board = t + so
    tb = board.thickness_mm() or 1.6

    def to_cad(px, py):
        return ox + (px - minx), oy + (maxy - py)

    base = cq.Workplane("XY").box(Xo, Yo, Z + t, centered=False)
    cavity = cq.Workplane("XY").box(X, Y, Z + 1, centered=False).translate((t, t, t))
    base = base.cut(cavity)

    # mounting holes: footprint/ref says mounting hole and pad has a drill
    holes = []
    for p in board.pads:
        if p.drill_mm and ("mount" in p.ref.lower() or p.ref.upper().startswith(("H", "MH"))):
            holes.append(p.at)
    seen = set()
    holes = [h for h in holes if not (h in seen or seen.add(h))]
    if not holes and bw > 10 and bh > 10:
        ins = 3.5
        holes = [(minx + ins, miny + ins), (maxx - ins, miny + ins),
                 (minx + ins, maxy - ins), (maxx - ins, maxy - ins)]
    standoffs = []
    if so > 0:
        for hx, hy in holes:
            cx, cy = to_cad(hx, hy)
            post = (cq.Workplane("XY").circle(3.0).circle(1.25).extrude(so)
                    .translate((cx, cy, t)))
            base = base.union(post)
            standoffs.append([round(cx, 3), round(cy, 3)])

    # connector openings at the board edge
    openings = []
    for c in board.components:
        kind = str(c.params.get("kind", "")).lower()
        if kind != "connector" and not c.ref.upper().startswith("J"):
            continue
        pads = [p for p in board.pads if p.ref == c.ref]
        if pads:
            xs = [p.at[0] - p.size[0] / 2 for p in pads] + [p.at[0] + p.size[0] / 2 for p in pads]
            ys = [p.at[1] - p.size[1] / 2 for p in pads] + [p.at[1] + p.size[1] / 2 for p in pads]
            cminx, cmaxx, cminy, cmaxy = min(xs), max(xs), min(ys), max(ys)
        else:
            w, h = c.params.get("body_size_mm", (5.0, 5.0))
            cminx, cmaxx = c.at[0] - w / 2, c.at[0] + w / 2
            cminy, cmaxy = c.at[1] - h / 2, c.at[1] + h / 2
        if "body_size_mm" in c.params:
            w, h = c.params["body_size_mm"]
            cminx, cmaxx = min(cminx, c.at[0] - w / 2), max(cmaxx, c.at[0] + w / 2)
            cminy, cmaxy = min(cminy, c.at[1] - h / 2), max(cmaxy, c.at[1] + h / 2)
        d = {"x-": cminx - minx, "x+": maxx - cmaxx, "y-": cminy - miny, "y+": maxy - cmaxy}
        face, dist = min(d.items(), key=lambda kv: kv[1])
        if dist > edge_tol_mm:
            continue
        hgt = float(c.params.get("height_mm", default_connector_height_mm))
        if c.side == "bottom":
            z0, z1 = z_board - hgt - clearance_mm, z_board + clearance_mm
        else:
            z0, z1 = z_board + tb - clearance_mm, z_board + tb + hgt + clearance_mm
        z0 = max(z0, t + 0.5)
        x0, y0 = to_cad(cminx, cmaxy)
        x1, y1 = to_cad(cmaxx, cminy)
        cl = clearance_mm
        if face in ("x-", "x+"):
            wx = 3 * t
            cx0 = -t if face == "x-" else Xo - 2 * t
            cut = cq.Workplane("XY").box(wx, (y1 - y0) + 2 * cl, z1 - z0, centered=False) \
                .translate((cx0, y0 - cl, z0))
        else:
            # KiCad y- edge is the CAD high-y wall after the flip
            cy0 = Yo - 2 * t if face == "y-" else -t
            cut = cq.Workplane("XY").box((x1 - x0) + 2 * cl, 3 * t, z1 - z0, centered=False) \
                .translate((x0 - cl, cy0, z0))
        base = base.cut(cut)
        openings.append({"ref": c.ref, "face": face, "z_mm": [round(z0, 3), round(z1, 3)]})

    lid = cq.Workplane("XY").box(Xo, Yo, t, centered=False).translate((0, 0, Z + t))
    lip = (cq.Workplane("XY").box(X - 0.4, Y - 0.4, 2.0, centered=False)
           .translate((t + 0.2, t + 0.2, Z + t - 2.0)))
    lip = lip.cut(cq.Workplane("XY").box(X - 0.4 - 2 * t, Y - 0.4 - 2 * t, 2.0,
                                         centered=False).translate((2 * t + 0.2, 2 * t + 0.2,
                                                                    Z + t - 2.0)))
    lid = lid.union(lip)

    files = {}
    for name, obj in (("base", base), ("lid", lid)):
        for ext in ("step", "stl"):
            path = os.path.join(out_dir, f"enclosure_{name}.{ext}")
            cq.exporters.export(obj, path)
            files[f"{name}_{ext}"] = path
    return {"ok": True, "files": files, "standoffs_xy_mm": standoffs,
            "connector_openings": openings, "board_origin_mm": [ox, oy, z_board],
            "cadquery": getattr(cq, "__version__", "?")}


# ------------------------------------------------------------------ run

def run(board: Board, load: LoadCase, options: dict | None = None) -> SimResult:
    t0 = time.time()
    opts = dict(options or {})
    enc = load.enclosure
    engine = {"case": "boardsim lumped enclosure network 0.1", "numpy": np.__version__}
    if enc is None:
        return SimResult(
            sim="case", ok=True,
            summary="No enclosure given: the board sees the room ambient directly.",
            findings=[Finding("info", "enclosure", "no enclosure in load case")],
            data={"internal_air_c": load.ambient_c, "internal_air_rise_c": 0.0},
            assumptions=["no enclosure"], uncertainty="n/a", engine=engine,
            runtime_s=time.time() - t0)
    try:
        mat = get_material(enc.material)
    except KeyError as e:
        return SimResult(sim="case", ok=False, summary=str(e), engine=engine,
                         findings=[Finding("error", "enclosure", str(e))],
                         runtime_s=time.time() - t0)
    if opts.get("material_overrides"):
        from ..materials import with_overrides
        mat = with_overrides(mat, **opts["material_overrides"])

    q, q_src = _total_power(board, load, opts)
    findings: list[Finding] = []
    if board.outline:
        minx, miny, maxx, maxy = _bbox(board.outline)
        bw, bh = maxx - minx, maxy - miny
        a_board = _polygon_area_mm2(list(board.outline))
        # equivalent rectangle with the true area and the bbox aspect ratio
        scale = math.sqrt(a_board / (bw * bh)) if bw * bh > 0 and a_board > 0 else 1.0
        bsize = (bw * scale, bh * scale)
    else:
        bw = bh = 0.0
        bsize = None
    X, Y, Z = enc.inner_size_mm
    if bw and not ((bw <= X and bh <= Y) or (bh <= X and bw <= Y)):
        findings.append(Finding("error", "enclosure",
                                f"board {bw:.1f} x {bh:.1f} mm does not fit inside "
                                f"{X:.1f} x {Y:.1f} mm", unit="mm"))
    tb = board.thickness_mm() or 1.6
    standoff = float(opts.get("standoff_mm", 0.0 if enc.mounting == "flush" else 5.0))
    if standoff + tb >= Z:
        findings.append(Finding("error", "enclosure",
                                f"standoff {standoff} mm + board {tb:.2f} mm exceeds inner "
                                f"height {Z} mm", value=standoff + tb, limit=Z, unit="mm"))

    kw = dict(q_w=q, inner_size_mm=tuple(enc.inner_size_mm), wall_mm=enc.wall_mm,
              material=mat, ambient_c=load.ambient_c, airflow_m_s=load.airflow_m_s,
              vents_area_mm2=enc.vents_area_mm2, board_size_mm=bsize,
              board_thickness_mm=tb, standoff_mm=standoff, mounting=enc.mounting,
              board_orientation=opts.get("board_orientation", "horizontal"),
              board_emissivity=float(opts.get("board_emissivity", 0.9)),
              bottom=opts.get("bottom", "on_surface"),
              internal_model=opts.get("internal_model", "surfaces"),
              vent_cd=float(opts.get("vent_cd", 0.6)),
              vent_separation_mm=opts.get("vent_separation_mm"))
    res = solve_enclosure(**kw)
    alt_model = "cavity" if kw["internal_model"] == "surfaces" else "surfaces"
    alt = solve_enclosure(**{**kw, "internal_model": alt_model})
    spread = abs(alt["internal_air_c"] - res["internal_air_c"])

    rise = res["internal_air_rise_c"]
    margin = float(opts.get("margin_c", 10.0))
    findings += check_material_limits(mat, res["wall_inner_max_c"], res["internal_air_c"],
                                      board_c=res["board_surface_c"], margin_c=margin)
    sev = "warning" if rise > float(opts.get("rise_warn_c", 20.0)) else "info"
    findings.append(Finding(sev, "internal air",
                            f"board effective ambient raised by {rise:.1f} degC to "
                            f"{res['internal_air_c']:.1f} degC inside the {mat.key} enclosure",
                            value=round(rise, 3), unit="degC"))
    if not res["converged"]:
        findings.append(Finding("warning", "case solver", "thermal network did not converge"))

    data = dict(res)
    data.update({
        "power_source": q_src,
        "material_props": mat.to_dict(),
        "softening_limit_c": mat.softening_limit_c(),
        "margin_to_softening_c": (round(mat.softening_limit_c() - max(
            res["wall_inner_max_c"], res["internal_air_c"]), 3)
            if mat.softening_limit_c() is not None else None),
        "alt_model": {"internal_model": alt_model, "internal_air_c": alt["internal_air_c"],
                      "wall_inner_max_c": alt["wall_inner_max_c"]},
        "board_size_mm_equiv": list(bsize) if bsize else None,
    })

    if opts.get("cad_out_dir"):
        try:
            data["cad"] = build_enclosure_cad(board, enc, opts["cad_out_dir"],
                                              standoff_mm=standoff or 5.0)
        except Exception as e:  # CAD is optional: never fail the thermal result on it
            data["cad"] = {"ok": False, "reason": f"CAD generation failed: {e}"}
        if data["cad"].get("ok"):
            engine["cadquery"] = data["cad"].get("cadquery", "?")

    unc_c = max(0.3 * rise, spread, 1.0)
    ok = not any(f.severity == "error" for f in findings)
    summary = (f"{q:.2f} W in a {X:.0f}x{Y:.0f}x{Z:.0f} mm {mat.key} enclosure: internal air "
               f"{res['internal_air_c']:.1f} degC (+{rise:.1f}), hottest inner wall "
               f"{res['wall_inner_max_c']:.1f} degC")
    lim = mat.softening_limit_c()
    if lim is not None:
        summary += f" vs {mat.key} softening {lim:.0f} degC."
    else:
        summary += "."
    assumptions = [
        "steady state; well-mixed internal air node (real air is stratified: top of the box "
        "runs hotter than the mean, bottom cooler)",
        "each wall face isothermal; no local hot spots above components or around "
        "heat-sinking standoffs",
        f"board modelled as a {kw['board_orientation']} plate, emissivity "
        f"{kw['board_emissivity']}, {standoff} mm standoffs; dissipation {q:.3f} W "
        f"from {q_src}",
        f"enclosure bottom: {kw['bottom']} ('on_surface' = adiabatic, sits on a desk)",
        "outside: still-air natural convection + radiation to surroundings at ambient"
        + (f", mixed with {load.airflow_m_s} m/s forced flow along x" if load.airflow_m_s > 0
           else ""),
        "no solar load; walls opaque to IR; no wind-driven flow through vents",
    ]
    if enc.vents_area_mm2 > 0:
        assumptions.append(f"vents: {enc.vents_area_mm2} mm2 split half low / half high, "
                           f"Cd {kw['vent_cd']}, stack height "
                           f"{kw['vent_separation_mm'] or 0.8 * Z:.0f} mm")
    return SimResult(
        sim="case", ok=ok, summary=summary, findings=findings, data=_jsonsafe(data),
        assumptions=assumptions,
        uncertainty=(f"+/-{unc_c:.1f} degC on internal air rise (~30 % lumped-model "
                     f"accuracy vs published enclosure curves; model-form spread "
                     f"{spread:.1f} degC); material limits +/-5-10 degC grade spread"),
        engine=engine, runtime_s=time.time() - t0)


def _jsonsafe(obj):
    if isinstance(obj, dict):
        return {str(k): _jsonsafe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonsafe(v) for v in obj]
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, (np.integer,)):
        return int(obj)
    return obj
