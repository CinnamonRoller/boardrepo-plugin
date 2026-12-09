"""Convection and radiation correlations for PCB surfaces (air).

All functions are SI (m, K or degC, W). Geometry is in metres here, unlike the board model.

Correlations (references in docs/notes/heat.md):

* Horizontal plate, hot surface facing up (or cold facing down) -- Lloyd & Moran (1974),
  as given in Incropera et al., *Fundamentals of Heat and Mass Transfer*, 7th ed., eq. 9.30/9.31:
  Nu = 0.54 Ra^(1/4) (1e4 <= Ra <= 1e7, Pr >= 0.7), Nu = 0.15 Ra^(1/3) (1e7..1e11),
  with characteristic length L = A/P.
* Horizontal plate, hot surface facing down -- McAdams (1954) Nu = 0.27 Ra^(1/4)
  (3e5..1e10), the form used by Cengel & Ghajar; Incropera 7th ed. eq. 9.32 gives
  0.52 Ra^(1/5) (Radziemska & Lewandowski) and is available via ``down="radziemska"``.
* Vertical plate -- Churchill & Chu (1975), Incropera eq. 9.26 (all Ra) and 9.27 (laminar).
* Forced laminar flat plate (average) -- Pohlhausen: Nu = 0.664 Re^(1/2) Pr^(1/3)
  (Incropera eq. 7.30); mixed laminar/turbulent (Incropera 7.38) above Re = 5e5.
* Mixed natural + forced -- Churchill's power sum Nu^3 = Nu_F^3 + Nu_N^3 (Incropera 9.64).
* Radiation to large surroundings -- h_r = eps*sigma*(Ts^2+Tsur^2)(Ts+Tsur) (Incropera 1.9).

Below Ra = 1e4 the plate correlations are extrapolated (small PCBs at small dT reach
Ra ~ 1e3); this is a documented limitation, the error there is typically <20% on h.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

SIGMA = 5.670374419e-8      # Stefan-Boltzmann, W/(m^2 K^4)
G = 9.80665                 # m/s^2
K0 = 273.15

# Air at 1 atm: Incropera 7th ed. Table A.4 (T [K], nu [m^2/s], k [W/m K], alpha [m^2/s], Pr)
_AIR_T = np.array([200.0, 250.0, 300.0, 350.0, 400.0, 450.0, 500.0])
_AIR_NU = np.array([7.590e-6, 11.44e-6, 15.89e-6, 20.92e-6, 26.41e-6, 32.39e-6, 38.79e-6])
_AIR_K = np.array([18.1e-3, 22.3e-3, 26.3e-3, 30.0e-3, 33.8e-3, 37.3e-3, 40.7e-3])
_AIR_PR = np.array([0.737, 0.720, 0.707, 0.700, 0.690, 0.686, 0.684])


@dataclass(frozen=True)
class AirProps:
    """Air properties at a film temperature (or user-supplied, e.g. from a textbook)."""
    k: float        # W/(m K)
    nu: float       # m^2/s
    pr: float
    beta: float     # 1/K

    @property
    def alpha(self) -> float:
        return self.nu / self.pr


def air_props(t_film_c: float) -> AirProps:
    """Air properties at film temperature (degC), linear interpolation of Incropera Table A.4.

    beta = 1/T_film (ideal gas)."""
    t = float(np.clip(t_film_c + K0, _AIR_T[0], _AIR_T[-1]))
    return AirProps(k=float(np.interp(t, _AIR_T, _AIR_K)),
                    nu=float(np.interp(t, _AIR_T, _AIR_NU)),
                    pr=float(np.interp(t, _AIR_T, _AIR_PR)),
                    beta=1.0 / (t_film_c + K0))


def rayleigh(dt: float, length_m: float, props: AirProps) -> float:
    """Ra = g beta |dT| L^3 / (nu alpha)."""
    return G * props.beta * abs(dt) * length_m ** 3 / (props.nu * props.alpha)


# ----------------------------------------------------------------- Nusselt correlations

def nu_horizontal_up(ra: float) -> float:
    """Hot surface facing up / cold facing down (Lloyd & Moran; Incropera 9.30, 9.31)."""
    if ra <= 0:
        return 0.0
    if ra <= 1e7:
        return 0.54 * ra ** 0.25
    return 0.15 * ra ** (1.0 / 3.0)


def nu_horizontal_down(ra: float, form: str = "mcadams") -> float:
    """Hot surface facing down / cold facing up.

    form="mcadams": 0.27 Ra^(1/4) (McAdams 1954; Cengel & Ghajar eq. 9-23).
    form="radziemska": 0.52 Ra^(1/5) (Incropera 7th ed. eq. 9.32)."""
    if ra <= 0:
        return 0.0
    if form == "radziemska":
        return 0.52 * ra ** 0.2
    return 0.27 * ra ** 0.25


def nu_vertical(ra: float, pr: float, laminar_form: bool = False) -> float:
    """Churchill & Chu vertical plate (Incropera 9.26; 9.27 if laminar_form and Ra<1e9)."""
    if ra <= 0:
        return 0.0
    if laminar_form and ra <= 1e9:
        return 0.68 + 0.670 * ra ** 0.25 / (1 + (0.492 / pr) ** (9 / 16)) ** (4 / 9)
    return (0.825 + 0.387 * ra ** (1 / 6) / (1 + (0.492 / pr) ** (9 / 16)) ** (8 / 27)) ** 2


def nu_forced_plate(re: float, pr: float) -> float:
    """Average Nu over a flat plate, flow parallel (laminar 0.664 Re^.5 Pr^(1/3); mixed above
    Re_c = 5e5, Incropera 7.38)."""
    if re <= 0:
        return 0.0
    if re <= 5e5:
        return 0.664 * re ** 0.5 * pr ** (1 / 3)
    return (0.037 * re ** 0.8 - 871.0) * pr ** (1 / 3)


# ----------------------------------------------------------------- heat transfer coeffs

def h_radiation(t_surface_c, t_surround_c: float, emissivity: float):
    """Exact secant radiation coefficient: q = h_r (Ts - Tsur) equals eps sigma (Ts^4 - Tsur^4).

    Works on scalars and numpy arrays."""
    ts = np.asarray(t_surface_c, dtype=float) + K0
    tsur = t_surround_c + K0
    return emissivity * SIGMA * (ts * ts + tsur * tsur) * (ts + tsur)


def h_natural_horizontal(t_surface_c: float, t_ambient_c: float, length_m: float,
                         facing: str = "up", props: AirProps | None = None,
                         down_form: str = "mcadams") -> float:
    """Natural-convection h on a horizontal plate face. length_m = A/P of the plate.

    facing="up" for the upper face, "down" for the lower face; the correlation is picked by
    whether the face is hotter or colder than the air."""
    dt = t_surface_c - t_ambient_c
    if dt == 0 or length_m <= 0:
        return 0.0
    p = props or air_props(0.5 * (t_surface_c + t_ambient_c))
    ra = rayleigh(dt, length_m, p)
    buoyant_side = (facing == "up") == (dt > 0)
    nu = nu_horizontal_up(ra) if buoyant_side else nu_horizontal_down(ra, down_form)
    return nu * p.k / length_m


def h_natural_vertical(t_surface_c: float, t_ambient_c: float, height_m: float,
                       props: AirProps | None = None) -> float:
    dt = t_surface_c - t_ambient_c
    if dt == 0 or height_m <= 0:
        return 0.0
    p = props or air_props(0.5 * (t_surface_c + t_ambient_c))
    return nu_vertical(rayleigh(dt, height_m, p), p.pr) * p.k / height_m


def h_forced_plate(velocity_m_s: float, length_m: float, t_film_c: float,
                   props: AirProps | None = None) -> float:
    if velocity_m_s <= 0 or length_m <= 0:
        return 0.0
    p = props or air_props(t_film_c)
    return nu_forced_plate(velocity_m_s * length_m / p.nu, p.pr) * p.k / length_m


def combine_mixed(h_forced: float, h_natural: float) -> float:
    """Churchill power-sum for assisting/transverse mixed convection (exponent 3)."""
    return (h_forced ** 3 + h_natural ** 3) ** (1.0 / 3.0)


def plate_face_h(t_surface_c: float, t_ambient_c: float, *, face: str, orientation: str,
                 char_len_horizontal_m: float, height_m: float, flow_len_m: float,
                 airflow_m_s: float = 0.0) -> float:
    """Convective h for one face of a board.

    face: "top" | "bottom" | "edge"; orientation: "horizontal" | "vertical".
    Natural correlation per orientation, combined with forced flow (if any) by power sum."""
    if orientation == "vertical" or face == "edge":
        if orientation == "vertical":
            hn = h_natural_vertical(t_surface_c, t_ambient_c, height_m)
        else:   # edges of a horizontal board: short vertical surfaces, use the plate's A/P
            hn = h_natural_vertical(t_surface_c, t_ambient_c, max(char_len_horizontal_m, 1e-3))
    else:
        hn = h_natural_horizontal(t_surface_c, t_ambient_c, char_len_horizontal_m,
                                  facing="up" if face == "top" else "down")
    if airflow_m_s > 0:
        hf = h_forced_plate(airflow_m_s, flow_len_m, 0.5 * (t_surface_c + t_ambient_c))
        return combine_mixed(hf, hn)
    return hn


def char_length_a_over_p(area_m2: float, perimeter_m: float) -> float:
    return area_m2 / perimeter_m if perimeter_m > 0 else 0.0


__all__ = [
    "AirProps", "air_props", "rayleigh", "nu_horizontal_up", "nu_horizontal_down",
    "nu_vertical", "nu_forced_plate", "h_radiation", "h_natural_horizontal",
    "h_natural_vertical", "h_forced_plate", "combine_mixed", "plate_face_h",
    "char_length_a_over_p", "SIGMA",
]
