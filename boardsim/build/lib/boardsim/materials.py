"""Material property database for enclosures and boards.

Every entry carries its source.  ``value_kind`` says whether the numbers are a
*specific product* datasheet (TDS) or *typical* handbook/MatWeb-class values for the
material family.  Polymer properties vary a lot between grades and, for 3D-printed
parts, with print settings (infill, orientation, annealing): treat them as +/-10 %
(k, density) and +/-5..10 degC (HDT/Tg) unless you have your own grade's TDS.

Units: k W/(m*K), density kg/m^3, temperatures degC. Emissivity is total hemispherical,
long-wave IR (~300-400 K surfaces).

HDT = heat deflection temperature, ISO 75 / ASTM D648, at 0.45 MPa (method B) and
1.8 MPa (method A).  For a lightly loaded enclosure wall the 0.45 MPa value is the
practical "starts to soften / creep" limit; ``max_use_c`` is the long-term continuous
use temperature (UL 746B RTI where the source gives one).

NOTE: the values below were compiled from the cited datasheets/handbooks; the
datasheets could not be re-fetched from this build environment (network sandbox), so
numbers marked "typical" should be checked against the grade you actually buy.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any


@dataclass(frozen=True)
class Material:
    key: str
    name: str
    kind: str                         # "polymer" | "metal" | "laminate" | "coating"
    k_w_mk: float                     # thermal conductivity
    emissivity: float                 # long-wave IR, total hemispherical
    density_kg_m3: float
    hdt_045_c: float | None = None    # HDT @ 0.45 MPa (ISO 75-2/B, ASTM D648)
    hdt_18_c: float | None = None     # HDT @ 1.8 MPa (ISO 75-2/A)
    tg_c: float | None = None         # glass transition
    max_use_c: float | None = None    # max continuous use temperature (RTI / vendor)
    melt_c: float | None = None       # melting point (semicrystalline / metals: solidus)
    ul94: str | None = None           # typical flammability rating
    value_kind: str = "typical"       # "product" (specific TDS) or "typical"
    source: str = ""

    def softening_limit_c(self) -> float | None:
        """Temperature above which a lightly loaded wall deforms/creeps.

        HDT @0.45 MPa if known, else Tg, else HDT @1.8 MPa, else max continuous use.
        """
        for v in (self.hdt_045_c, self.tg_c, self.hdt_18_c, self.max_use_c):
            if v is not None:
                return v
        return None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["softening_limit_c"] = self.softening_limit_c()
        return d


_DB: dict[str, Material] = {}


def _add(m: Material, *aliases: str) -> None:
    _DB[m.key.lower()] = m
    for a in aliases:
        _DB[a.lower()] = m


# --- 3D-printing / moulding polymers ---------------------------------------------------
# Emissivity of opaque thermoplastics in the 8-14 um band is 0.90-0.95 (Optris/Omega
# emissivity tables; Modest, "Radiative Heat Transfer", App. B); 0.92 used unless noted.
# Thermal conductivity of unfilled amorphous thermoplastics 0.15-0.25 W/mK (Mark,
# "Physical Properties of Polymers Handbook", 2nd ed., ch. 10); printed parts with 100 %
# infill are ~5-15 % lower, sparse infill much lower (use wall_mm of solid perimeters).

# Prusament PLA TDS (Prusa Polymers, 2021): density 1.24 g/cm3, HDT 0.45 MPa 55 degC.
# Tg ~57-60 degC typical for PLA (NatureWorks Ingeo 4043D TDS: Tg 55-60, HDT 55 degC).
# k 0.13 W/mK: typical (Farah et al., Adv. Drug Deliv. Rev. 2016 review; MatWeb PLA).
_add(Material("PLA", "PLA (polylactic acid)", "polymer", k_w_mk=0.13, emissivity=0.92,
              density_kg_m3=1240, hdt_045_c=55, hdt_18_c=52, tg_c=58, max_use_c=50,
              melt_c=155, ul94="HB", value_kind="product (HDT/density) + typical",
              source="Prusament PLA TDS; NatureWorks Ingeo 4043D TDS; MatWeb PLA family"))

# Prusament PETG TDS: density 1.27 g/cm3, HDT 0.45 MPa 68 degC. Tg ~78-80 degC
# (Eastman Eastar/Spectar copolyester TDS: Tg 80-81 degC, HDT 0.45 MPa 70 degC,
# 1.8 MPa 64 degC). k 0.20: typical (Eastman PETG).
_add(Material("PETG", "PETG (glycol-modified PET)", "polymer", k_w_mk=0.20,
              emissivity=0.92, density_kg_m3=1270, hdt_045_c=68, hdt_18_c=64, tg_c=78,
              max_use_c=60, ul94="HB", value_kind="product (HDT/density) + typical",
              source="Prusament PETG TDS; Eastman Spectar/Eastar copolyester TDS"))

# ABS generic: MatWeb "ABS, extruded/moulded" family averages: HDT 0.45 MPa ~96 degC,
# 1.8 MPa ~87 degC, Tg ~105 degC, density 1.04-1.06, k 0.17. Printed ABS (Polymaker
# PolyLite ABS TDS: HDT 0.45 MPa ~ 99 degC) agrees within a few degC.
_add(Material("ABS", "ABS", "polymer", k_w_mk=0.17, emissivity=0.92, density_kg_m3=1050,
              hdt_045_c=96, hdt_18_c=87, tg_c=105, max_use_c=80, ul94="HB",
              value_kind="typical", source="MatWeb ABS family; Polymaker PolyLite ABS TDS"))

# ASA: Prusament ASA TDS: density 1.07 g/cm3, HDT 0.45 MPa ~93 degC; Tg ~100 degC
# (BASF Luran S 777K TDS: Vicat B50 ~ 103 degC, HDT 1.8 MPa ~ 92 degC annealed / 85 not).
_add(Material("ASA", "ASA (acrylonitrile styrene acrylate)", "polymer", k_w_mk=0.17,
              emissivity=0.92, density_kg_m3=1070, hdt_045_c=93, hdt_18_c=85, tg_c=100,
              max_use_c=80, ul94="HB", value_kind="product (HDT/density) + typical",
              source="Prusament ASA TDS; BASF Luran S 777K TDS"))

# PC: Covestro Makrolon 2405 TDS (ISO 75): HDT 0.45 MPa 138 degC, 1.8 MPa 125 degC,
# density 1.20, Tg ~145-147 degC, RTI (UL 746B) 125 degC; k 0.20 (Covestro).
# Printed PC (Polymaker PolyMax PC TDS) HDT 0.45 MPa ~ 113-120 degC: lower, use the
# 'PC-print' entry for printed parts.
_add(Material("PC", "Polycarbonate (moulded, Makrolon 2405)", "polymer", k_w_mk=0.20,
              emissivity=0.92, density_kg_m3=1200, hdt_045_c=138, hdt_18_c=125, tg_c=145,
              max_use_c=125, ul94="V-2", value_kind="product",
              source="Covestro Makrolon 2405 TDS (ISO 75, UL 94 V-2 @ ~1.5 mm, RTI)"),
     "polycarbonate")
_add(Material("PC-print", "Polycarbonate (FDM printed)", "polymer", k_w_mk=0.19,
              emissivity=0.92, density_kg_m3=1190, hdt_045_c=113, hdt_18_c=100, tg_c=140,
              max_use_c=100, ul94="HB", value_kind="typical",
              source="Polymaker PolyMax PC TDS; Prusament PC Blend TDS (HDT 0.45 MPa 113)"))

# PA12 SLS: EOS PA 2200 TDS (laser sintered, ISO 75): HDT 1.8 MPa 86 degC, 0.45 MPa
# 154 degC, melting 176 degC, density 0.93 g/cm3 (laser sintered).  PA12 Tg ~ 40-50 degC
# but semicrystalline, so HDT/melting govern.  k 0.22 typical PA12 (HP 3D HR PA12
# TDS lists HDT 0.45 MPa 175 degC, 1.82 MPa 95 degC: grade spread ~ 20 degC).
_add(Material("PA12", "PA12 nylon, SLS (EOS PA 2200)", "polymer", k_w_mk=0.22,
              emissivity=0.92, density_kg_m3=930, hdt_045_c=154, hdt_18_c=86, tg_c=None,
              max_use_c=110, melt_c=176, ul94="HB", value_kind="product",
              source="EOS PA 2200 TDS; HP 3D High Reusability PA12 TDS (spread)"),
     "PA12-SLS", "PA12 (SLS)", "nylon12")

# PA6-GF30 (moulded): BASF Ultramid B3EG6 TDS (dry): HDT 1.8 MPa 210 degC, 0.45 MPa
# 220 degC, melting 220-222 degC, density 1.36, k ~0.30 (along flow; glass raises it).
# Printed PA6-GF (e.g. Polymaker Fiberon PA6-GF25) HDT 0.45 MPa ~ 190 degC.
_add(Material("PA6-GF", "PA6 + 30 % glass fibre (Ultramid B3EG6)", "polymer", k_w_mk=0.30,
              emissivity=0.92, density_kg_m3=1360, hdt_045_c=220, hdt_18_c=210, tg_c=60,
              max_use_c=130, melt_c=221, ul94="HB", value_kind="product",
              source="BASF Ultramid B3EG6 TDS; Polymaker Fiberon PA6-GF25 TDS (printed)"),
     "PA6GF", "PA6-GF30")
# PA6 Tg (dry ~60 degC) is listed for information; semicrystalline + glass -> HDT governs,
# so softening_limit_c uses hdt_045_c first.

# PC-ABS: Covestro Bayblend T85 XF TDS: HDT 0.45 MPa ~ 126 degC, 1.8 MPa ~ 112 degC,
# density 1.15, Vicat B120 ~ 125 degC. Tg of PC phase ~ 140, ABS phase ~ 105.
_add(Material("PC-ABS", "PC/ABS blend (Bayblend T85)", "polymer", k_w_mk=0.20,
              emissivity=0.92, density_kg_m3=1150, hdt_045_c=126, hdt_18_c=112, tg_c=120,
              max_use_c=95, ul94="HB", value_kind="product",
              source="Covestro Bayblend T85 XF TDS (flame-retardant grades reach V-0)"),
     "PCABS")

# --- metals ---------------------------------------------------------------------------
# Aluminium 6061-T6: ASM Handbook Vol. 2 / MatWeb 6061-T6: k 167 W/mK, density 2700,
# solidus 582 degC. Emissivity: bare/as-machined 0.05-0.10 (Incropera Table A.12:
# polished Al 0.04-0.06; slightly oxidised ~0.1). Anodised 0.77-0.85 (Incropera A.12,
# anodized 0.82). T6 temper loses strength above ~150 degC (Kaufman, "Properties of
# Aluminum Alloys", 1999) -> max_use 150.
_add(Material("Al6061", "Aluminium 6061-T6, bare", "metal", k_w_mk=167, emissivity=0.09,
              density_kg_m3=2700, max_use_c=150, melt_c=582, ul94=None,
              value_kind="typical", source="ASM Handbook Vol.2; MatWeb 6061-T6; "
              "Incropera 7th ed. Table A.12 (emissivity)"),
     "aluminium", "aluminum", "aluminium 6061", "Al")
_add(Material("Al6061-anodized", "Aluminium 6061-T6, anodised", "metal", k_w_mk=167,
              emissivity=0.82, density_kg_m3=2700, max_use_c=150, melt_c=582, ul94=None,
              value_kind="typical", source="as Al6061; anodised emissivity Incropera "
              "Table A.12"), "aluminium-anodized", "aluminum-anodized")

# Painted mild steel (industrial enclosures; used for the Hoffman-curve benchmark).
# k 50 W/mK (Incropera Table A.1 plain carbon steel ~ 60, AISI 1010 64; 50 conservative),
# paint emissivity 0.9 (Incropera A.12 paints 0.90-0.98).
_add(Material("steel-painted", "Mild steel, painted", "metal", k_w_mk=50, emissivity=0.90,
              density_kg_m3=7850, max_use_c=None, melt_c=1450, ul94=None,
              value_kind="typical", source="Incropera 7th ed. Tables A.1, A.12"),
     "steel")

# --- board materials ------------------------------------------------------------------
# FR4: k through-plane 0.3, in-plane 0.8 (matches model.py constants; IPC-4101/21 typical,
# Isola 370HR TDS 0.4 through-plane). Tg 130-140 (standard), 170-180 (high-Tg);
# max operating temp (UL 796 MOT) 130 degC; UL94 V-0. Emissivity of bare FR4 ~0.9.
_add(Material("FR4", "FR4 laminate (standard Tg)", "laminate", k_w_mk=0.3,
              emissivity=0.90, density_kg_m3=1850, tg_c=135, max_use_c=130, ul94="V-0",
              value_kind="typical", source="IPC-4101/21; Isola 370HR TDS; model.py"))

# LPI solder mask (Taiyo PSR-4000 class): emissivity ~0.9 (green), k ~0.25, density ~1.5;
# Tg ~ 100-125 degC; rated with the laminate (UL 94 V-0 on FR4).
_add(Material("solder-mask", "LPI solder mask (PSR-4000 class)", "coating", k_w_mk=0.25,
              emissivity=0.90, density_kg_m3=1500, tg_c=110, max_use_c=130, ul94="V-0",
              value_kind="typical", source="Taiyo PSR-4000 series TDS; emissivity: "
              "VDI Heat Atlas / IR camera tables for green solder mask 0.88-0.92"),
     "soldermask")


def get_material(name: str) -> Material:
    """Look up a material by key or alias (case-insensitive)."""
    key = name.strip().lower()
    if key in _DB:
        return _DB[key]
    raise KeyError(f"unknown material {name!r}; known: {', '.join(list_materials())}")


def list_materials() -> list[str]:
    return sorted({m.key for m in _DB.values()})


def with_overrides(m: Material, **kw: Any) -> Material:
    return replace(m, **kw)
