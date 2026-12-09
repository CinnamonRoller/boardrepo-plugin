"""Default SPICE device models and value parsing.

Every default here is deliberately generic and documented, so a result built on it can say
what it assumed. Parts that carry ``params["spice_model"]`` / ``params["spice_subckt"]`` use
their own model instead.

Defaults (all at TNOM = 25 degC):
  * Diode (no vf_v):      1N4148-like small-signal silicon diode
                          IS=2.52n RS=0.568 N=1.752 BV=100 IBV=100u CJO=4p TT=20n
  * Diode with vf_v:      ideal Shockley diode, N=1, RS=0, IS fitted so V(I_test)=vf_v,
                          I_test = params vf_test_a, else current_rating_a, else 10 mA
  * LED (no vf_v):        red LED, Vf=2.0 V at 20 mA, N=2, RS=0  (IS fitted)
  * LED with vf_v:        N=2, RS=0, IS fitted so V(I_test)=vf_v, I_test = vf_test_a or 20 mA
  * MOSFET "switch":      on  -> resistor Rds(on)(Tj) between D and S
                          off -> resistor r_off_ohm (default 1 GOhm)
                          plus body diode (IS=1e-12, N=1, RS=10m) S->D (N-ch) / D->S (P-ch)
  * MOSFET "level1":      LEVEL=1, VTO = vth_v (default 2 V N / -2 V P),
                          KP chosen so that Rds(on) at Vgs = vgs_rated_v (default 10 V) equals
                          rds_on_ohm(Tj)  [KP = 1/(Rds*(Vgs-VTO)), W=L=1], LAMBDA=0
  * BJT:                  2N3904/2N3906-like Gummel-Poon subset
                          NPN IS=6.734f BF=416.4 VAF=74.03 IKF=66.78m
                          PNP IS=1.41f BF=180.7 VAF=18.7 IKF=80m
  * Rds(on) temperature coefficient: rds_on_tc default +0.5 %/degC (0.005 /degC),
    Rds(Tj) = rds_on_ohm * (1 + tc * (Tj - 25)), linear (typical silicon MOSFETs roughly
    double between 25 and 150 degC: 1 + 0.005*125 = 1.63 .. 2.0).
"""
from __future__ import annotations

import math
import re

K_BOLTZ = 1.380649e-23
Q_E = 1.602176634e-19
TNOM_C = 25.0
DEFAULT_RDS_TC = 0.005          # per degC
DEFAULT_R_OFF = 1e9
DEFAULT_FUSE_R = 0.01           # ohm, typical 2-5 A SMD fuse cold resistance

_SUFFIX = {
    "t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "m": 1e-3, "u": 1e-6, "µ": 1e-6, "μ": 1e-6,
    "n": 1e-9, "p": 1e-12, "f": 1e-15, "mil": 25.4e-6,
}


def vt(temp_c: float = TNOM_C) -> float:
    """Thermal voltage kT/q in volts."""
    return K_BOLTZ * (temp_c + 273.15) / Q_E


def parse_value(text, default: float | None = None) -> float | None:
    """Parse SPICE / schematic style values: 10k, 4.7uF, 2k2, 0R1, 1R5, 100n, 1meg, 3.3V.

    Returns `default` when the text has no recognisable number.
    """
    if text is None:
        return default
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).strip().replace(",", ".").replace(" ", "")
    if not s:
        return default
    # RKM code: 2k2, 4R7, 0R1, 1M5 (letter in the middle acts as decimal point)
    m = re.fullmatch(r"(\d+)([RrKkMmUuNnPp])(\d+)([A-Za-zΩ]*)", s)
    if m and m.group(2).lower() in ("r", "k", "m", "u", "n", "p"):
        mult = {"r": 1.0, "k": 1e3, "m": 1e6 if m.group(2) == "M" else 1e-3, "u": 1e-6,
                "n": 1e-9, "p": 1e-12}[m.group(2).lower()]
        if m.group(2) == "m" and m.group(4).lower().startswith(("h", "a", "v", "w")):
            mult = 1e-3
        return float(f"{m.group(1)}.{m.group(3)}") * mult
    m = re.match(r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([A-Za-zµμΩ]*)", s)
    if not m:
        return default
    num = float(m.group(1))
    suf = m.group(2)
    low = suf.lower()
    if low.startswith("meg"):
        return num * 1e6
    if low.startswith("mil"):
        return num * 25.4e-6
    if suf[:1] == "M" and not low.startswith(("meg", "mil")):
        # 'M' alone in schematic values (10M resistor) conventionally means mega
        unit = suf[1:].lower()
        if unit in ("", "ω", "ohm", "r"):
            return num * 1e6
        return num * 1e-3
    if suf and low[0] in _SUFFIX:
        return num * _SUFFIX[low[0]]
    return num


def fit_is(vf: float, i: float, n: float, rs: float = 0.0, temp_c: float = TNOM_C) -> float:
    """Saturation current so that the diode drops `vf` at current `i`."""
    vj = vf - i * rs
    return i / math.expm1(vj / (n * vt(temp_c)))


def shockley_v(i: float, is_: float, n: float, rs: float = 0.0, temp_c: float = TNOM_C) -> float:
    """Forward voltage of a Shockley diode with series resistance at current i (>0)."""
    return n * vt(temp_c) * math.log1p(i / is_) + i * rs


def rds_on_at(params: dict, tj_c: float) -> float:
    r25 = float(params.get("rds_on_ohm", 0.01))
    tc = float(params.get("rds_on_tc", DEFAULT_RDS_TC))
    return max(r25 * (1.0 + tc * (tj_c - TNOM_C)), 1e-9)


def diode_params(params: dict, led: bool) -> dict:
    """Shockley parameters {is, n, rs} used for a diode/LED without its own spice model."""
    if led:
        n = float(params.get("n", 2.0))
        rs = float(params.get("rs_ohm", 0.0))
        vf = float(params.get("vf_v", 2.0))
        it = float(params.get("vf_test_a", 0.02))
        return {"is": fit_is(vf, it, n, rs), "n": n, "rs": rs, "fitted": True,
                "vf": vf, "i_test": it}
    if "vf_v" in params:
        n = float(params.get("n", 1.0))
        rs = float(params.get("rs_ohm", 0.0))
        it = float(params.get("vf_test_a", params.get("current_rating_a", 0.01)))
        return {"is": fit_is(float(params["vf_v"]), it, n, rs), "n": n, "rs": rs,
                "fitted": True, "vf": float(params["vf_v"]), "i_test": it}
    return {"is": 2.52e-9, "n": 1.752, "rs": 0.568, "fitted": False}


def diode_model_card(name: str, params: dict, led: bool) -> str:
    p = diode_params(params, led)
    if p["fitted"]:
        return f".model {name} D(IS={p['is']:.6e} N={p['n']:g} RS={p['rs']:g})"
    return (f".model {name} D(IS=2.52n RS=0.568 N=1.752 BV=100 IBV=100u CJO=4p TT=20n)")


BODY_DIODE_CARD = ".model DBODY_GENERIC D(IS=1e-12 N=1 RS=0.01)"


def mosfet_level1_card(name: str, params: dict, tj_c: float, pchannel: bool) -> str:
    vth = float(params.get("vth_v", -2.0 if pchannel else 2.0))
    vgs = float(params.get("vgs_rated_v", -10.0 if pchannel else 10.0))
    rds = rds_on_at(params, tj_c)
    kp = 1.0 / (rds * max(abs(vgs - vth), 0.1))
    typ = "PMOS" if pchannel else "NMOS"
    return f".model {name} {typ}(LEVEL=1 VTO={vth:g} KP={kp:.6e} LAMBDA=0)"


def bjt_card(name: str, pnp: bool) -> str:
    if pnp:
        return (f".model {name} PNP(IS=1.41f XTI=3 EG=1.11 VAF=18.7 BF=180.7 NE=1.5 ISE=0 "
                f"IKF=80m XTB=1.5 BR=4.977 NC=2 ISC=0 IKR=0 RC=2.5 CJC=9.728p MJC=.5776 "
                f"VJC=.75 FC=.5 CJE=8.063p MJE=.3677 VJE=.75 TR=33.42n TF=179.3p ITF=.4 "
                f"VTF=4 XTF=6)")
    return (f".model {name} NPN(IS=6.734f XTI=3 EG=1.11 VAF=74.03 BF=416.4 NE=1.259 "
            f"ISE=6.734f IKF=66.78m XTB=1.5 BR=.7371 NC=2 ISC=0 IKR=0 RC=1 CJC=3.638p "
            f"MJC=.3085 VJC=.75 FC=.5 CJE=4.493p MJE=.2593 VJE=.75 TR=239.5n TF=301.2p "
            f"ITF=.4 VTF=4 XTF=2)")
