# Case simulation — notes

Files: `src/boardsim/sims/case.py`, `src/boardsim/materials.py`, `tests/test_case.py`,
`benchmarks/case/` (README + `cases.json`).

## What it answers
How hot is the air inside the enclosure (the board's *effective ambient*), how hot do the
walls get, and is the enclosure material within its softening / continuous-use limit.
`data["internal_air_c"]` is what `coupled.py` should feed back into Heat as ambient.

## Method
Steady lumped thermal network, 14 nodes: board surface, well-mixed internal air, inner and
outer surface of each of the six faces. Paths:

* board -> air: natural convection, horizontal plate (hot-up top side, hot-down bottom side,
  L = A/P) or vertical plate (`options["board_orientation"]="vertical"`); never below gap
  conduction 2k/gap.
* board -> each inner face: grey-body radiation, board emissivity 0.9 (solder mask),
  view split: top side -> lid + half the side walls, bottom side -> floor + other half
  (area-weighted inside each hemisphere). Exchange resistance
  (1-e_b)/(e_b A_bf) + 1/A_bf + (1-e_w)/(e_w A_w).
* air -> inner faces: Churchill-Chu on side walls (L = inner height); lid = cold surface
  facing down under warm air (unstable, 0.54/0.15 correlation); floor = stable (0.27 Ra^1/4).
* walls: conduction k*A_mean/t per face; in-plane conduction between adjacent faces
  (k * t/2 * edge / centre-distance, on inner and outer skins) so metal boxes spread heat.
* outside, per face: natural convection (vertical / hot-up / hot-down) mixed with forced
  flat-plate convection for `load.airflow_m_s` (Nu^3 = Nu_N^3 + Nu_F^3, flow along x;
  faces normal to the flow use the flat-plate formula with L = their width - crude),
  plus radiation e_w * sigma * (T^4 - T_amb^4) to surroundings at ambient.
  Bottom face adiabatic by default (`options["bottom"]="on_surface"`, sits on a desk);
  `"free"` for wall/pole-mounted boxes.
* vents: stack-effect flow (ASHRAE Fundamentals 2017 ch. 16):
  `V = Cd A_eff sqrt(2 g H (T_in - T_out)/T_in)`, `1/A_eff^2 = 1/A_lo^2 + 1/A_hi^2`,
  vents_area split half low / half high, Cd 0.6, H = 0.8 x inner height
  (`options["vent_separation_mm"]`); heat removed = rho V cp (T_air - T_amb).
  Wind-driven flow through vents is ignored (conservative).
* h(T) and linearised radiation are re-evaluated each iteration (under-relaxed 0.5) until
  max |dT| < 1e-6 degC; energy balance is checked (residual ~1e-9 W).
* Model-form check: every `run` also solves with the alternative internal model
  (`"cavity"`: board-to-lid via the Hollands horizontal-cavity correlation) and reports the
  spread in `data["alt_model"]` and in `uncertainty`.

Air properties: Sutherland's law (mu, k), ideal gas; k and Pr within 0.7 %, nu within 2 % of Incropera Table A.4 (300-400 K).

## Findings
* polymer enclosure: hotter of (hottest inner wall, internal air) vs `softening_limit_c`
  (HDT@0.45 MPa, else Tg, else HDT@1.8 MPa, else max use): **error** above,
  **warning** within `options["margin_c"]` (default 10 degC); warning above long-term
  continuous-use temperature.
* standoffs: warning if the modelled mean board surface is within the margin of the
  material limit (bosses touch the board).
* internal air: always reported ("board effective ambient raised by X degC"); warning above
  `options["rise_warn_c"]` (default 20 degC).
* fit: error if the board outline does not fit the inner footprint or standoff+board exceed
  the inner height.
* Q = `options["power_w"]`, else sum of `load.dissipation_w`, else component `power_w`
  params/overrides.

## Accuracy achieved (see benchmarks/case/README.md)
* Correlations and network: exact / <1 % vs textbook examples (Incropera Ex. 9.2,
  Cengel Ex. 9-3) and hand calculations.
* Hoffman sealed-enclosure curve (painted steel cabinet 48x36x16 in): -1.4 % at the 300 W
  worked point vs the AutomationDirect fit (-3 % vs the 16.7 degC curve reading), +5 % at
  100 W, -10.5 % at 600 W, with a vertical backplate heat source. A horizontal board instead
  gives +2..+30 %: heat-source placement matters at the 15-30 % level.
* Wall flux at 20 K (ESD textbook): bare metal -8..+19 %, painted 0..+13 %, 3 mm plastic
  -5..+5 %.
* Rule-of-thumb sealed plastic h ~ 5-6 W/m2K: model gives 3.6-6.2 W/m2K for 1-10 W in small
  boxes (h rises with dT; small W in a big box is below the rule).
* Stated uncertainty: max(30 % of the internal rise, model-form spread, 1 degC).

## Decisions
* Own correlations in `case.py` (not `convection.py`, which another agent is writing
  concurrently); public functions (`h_natural`, `nu_*`, `air_props`, `stack_flow_m3_s`)
  have the same textbook forms so they can be unified later.
* Hot-down correlation 0.27 Ra^1/4 (Incropera 6th ed. / Cengel) rather than 7th ed.
  0.52 Ra^1/5: matches the Cengel benchmark; the two agree within ~10 % for 1e5..1e8.
* Uniform wall faces rather than a 2-D wall mesh: keeps it fast and verifiable; hot spots
  above components are a stated limitation.
* Default bottom adiabatic (desk) — the conservative common case for hobby/dev boxes.
* Material DB includes extra entries beyond the brief: `PC-print`, `Al6061-anodized`,
  `steel-painted` (needed for the Hoffman benchmark).
* Bare aluminium (e 0.09) is *not* always better than plastic: walls run cooler but the box
  radiates poorly, so in small boxes internal air can be hotter than in PETG. Anodised or
  painted aluminium is clearly best. Tests assert this rather than the naive ranking.

## Materials database (`materials.py`)
PLA, PETG, ABS, ASA, PC (moulded Makrolon 2405) + PC-print, PA12 SLS (EOS PA 2200),
PA6-GF30 (Ultramid B3EG6), PC-ABS (Bayblend T85), Al 6061-T6 bare/anodised, painted steel,
FR4, LPI solder mask. Each entry: k, emissivity, density, HDT@0.45 / @1.8 MPa, Tg, max
continuous use, melt, UL94, `value_kind` ("product" = named TDS, "typical" = family values)
and `source`. Sources: Prusament PLA/PETG/ASA TDS, NatureWorks Ingeo 4043D, Eastman
Spectar/Eastar, Polymaker PolyLite ABS / PolyMax PC / Fiberon PA6-GF25, Covestro Makrolon
2405 and Bayblend T85, EOS PA 2200, HP 3D HR PA12, BASF Ultramid B3EG6 and Luran S 777K,
MatWeb family data, ASM Handbook Vol. 2, Kaufman (Al alloys), Incropera Tables A.1/A.12
(emissivities), IPC-4101/21, Isola 370HR, Taiyo PSR-4000. **Caveat:** datasheets could not be
re-fetched from the build sandbox; values were compiled from these sources from memory and
are typical to +/-5-10 degC (HDT) / +/-10 % (k). Verify against the grade actually used,
especially printed parts (HDT depends on print orientation and annealing).

## CAD (optional)
`cadquery` 2.8 was pip-installable here (Python 3.13, OCP 7.9). `build_enclosure_cad`
(called by `run` when `options["cad_out_dir"]` is set) writes `enclosure_base.{step,stl}`
and `enclosure_lid.{step,stl}`: open box of the given inner size and wall, board centred,
M3 standoffs (OD 6 mm, 2.5 mm hole) at mounting-hole pads (ref H*/MH*/"mount" with drill)
or 4 corners inset 3.5 mm, rectangular openings for connectors (kind "connector" or ref J*)
within 3 mm of the board edge (pad extents/body size + 1 mm clearance, height from
`params["height_mm"]`, default 8 mm), lid with a 2 mm locating lip. KiCad y is flipped.
CAD failure never fails the thermal result. cadquery is NOT added to pyproject deps
(heavy: VTK, OCP) — suggest an optional extra `cad = ["cadquery>=2.4"]`.

## Limitations
* Single well-mixed air node: stratification puts the top of the box several degC above the
  mean; the lid directly above a hot part can be much hotter than `wall_inner_max_c`.
* No solar load, no transient (thermal mass/warm-up time), no conduction from the board
  into the enclosure through standoffs/screws (small for plastic, can matter for metal).
* Forced convection assumes the box stands alone in a uniform free stream along x.
* Vent model assumes a low/high pair of openings; a single grille on one face gets much less
  flow than `vents_area_mm2` implies (set `vent_separation_mm` small).
* Benchmarks against vendor curves are for large painted-steel cabinets; no measured data
  for small printed boxes yet (wanted: thermocouple test of a PETG box at 2-5 W).

## Needed elsewhere (no model.py changes made)
* `coupled.py`: rerun Heat with `ambient_c = case.data["internal_air_c"]`.
* Possible additive `Enclosure` fields later: `orientation` / `bottom` (desk vs wall),
  `vent_separation_mm`, `finish` (emissivity override for painted/anodised). For now these
  are `options` keys (`bottom`, `vent_separation_mm`, `material_overrides`).
* pyproject optional extra for cadquery (see above).
