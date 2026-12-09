# Heat module notes

Files: `sims/heat.py` (run, Board -> stack, components, report), `heat_grid.py` (rasterisation),
`heat_solver.py` (layered FV solver), `heat_jedec.py` (JEDEC boards, datasheet data), `convection.py`.

## Method
* One 2D grid (default 0.5 mm, auto-coarsened above ~60k cells/layer) per copper layer; a bare "surface" plane
  if the stackup starts/ends with dielectric. Copper coverage per cell by 4x4 supersampling of tracks, zones
  (with holes), pads (any net) and via annuli. In-plane sheet conductance per cell = c*k_cu*t + (1-c)*k_FR4*t
  + half of each adjacent dielectric's k_inplane*t; neighbours joined by harmonic mean.
* Through-plane: dielectrics (k 0.3, in-plane 0.8 FR-4 unless the Layer overrides) + half copper in series,
  vias and plated through-holes as copper barrel shunts (area = annulus of drill and plating thickness).
  Drills < 0.05 mm are treated as missing data and replaced by 0.3 mm.
* Boundary on top, bottom and edges: convection (plate correlations, h from the face-mean temperature,
  Churchill power-sum with forced laminar flat plate when `airflow_m_s > 0`) plus exact secant radiation
  per cell (eps 0.9). Orientation `horizontal` (top face up; bottom uses the facing-down correlation) or `vertical`
  (Churchill-Chu). Fixed-point iteration on h (4-5 iterations); first matrix factorised once (nested-dissection
  ordering SuperLU), later iterations preconditioned CG.
* Components: power from `overrides[ref].power_w` > `load.dissipation_w` > `params.power_w`, spread over pad
  footprint (else body). Junction node linked to board cells by theta_JB (weights by pad area); optional case-top node
  linked by theta_JC to a convecting+radiating body-top area. Only theta_JA known: theta_JB = 0.5*theta_JA, flagged with an
  info finding (+/-50% on the rise). No package data: heat goes straight into the board at the pads.
* `options["loss_map"]` (Copper-module style) resampled conservatively onto the grid; W outside the outline moves to the nearest board cell.
* Outputs: per-component Tj / case / board-under temperature, tj_max margins (findings; default 125 C for
  semiconductors without tj_max, flagged), per-layer max/min/mean, downsampled maps (<=48 cells), heat paths (W),
  h values, energy balance.

## Verification (details: benchmarks/heat/README.md)
Analytic (slab, uniform plate, fin, Bessel point source, disc) to 1e-9 .. 3%; energy balance ~1e-12;
convection correlations vs hand evaluation. JEDEC JESD51-7 theta_JA vs 9 TI datasheet rows (7 distinct parts/packages: LM358B, TLV9062,
SN74HC04, SN74LVC1G04, LM1117, LM317): errors -9.1% .. -16.9%, mean -13.9% (always low = optimistic; was -10.5..-17.6%, mean -14.8% before the 74.2 mm plane fix).
Real boards (tinytapeout 4-layer, pic_programmer 2-layer) with 3 W on three ICs: 7.6 s / 4.7 s, energy balance exact.
100x100 mm 4-layer, 0.5 mm, 400 vias: ~6 s (8 s under CPU contention).

## Decisions
* Datasheet-derived package model used for validation rather than a pad-only model: datasheet theta_JA mixes package and board,
  so theta_JC/theta_JB from the same datasheet are the honest inputs.
* Reported uncertainty: +/-25% on junction rise, +/-20% on board rise.
* `uniform_stack(...)` gz_gaps made optional (single-plane analytic tests).
* No change needed to model.py.

## Limitations
* A -14% bias on JEDEC remains. Investigated (benchmarks/heat/README.md, table): JEDEC planes are 74.2 mm squares, not
  full board (fixed, +0.9 pt); enclosure/h (x0.6 -> +2.4 pt), emissivity, orientation, edges, grid 0.25 mm (+1 pt), trace
  width, package top path (+4.8 pt if removed, but it carries only ~5% of power) are all too weak to explain it. Most
  sensitive and unresolved: FR-4 through-plane k / plane depth (k_z 0.2 gives -9%..+11% depending on package) and the
  two-resistor package model. Not tuned to datasheets on purpose. JESD51-2A/-7 texts were not accessible offline.
* Textbook worked examples not reproduced number-for-number; correlations checked against their printed equations.
* Components do not shade the board surface; no component-to-component radiation/enclosure effects (Case module does the enclosure,
  re-run Heat with raised ambient). Radiation sink = ambient only (`surroundings_c` != ambient raises).
* Isotropic mixing of partial copper coverage (a thin track is not a 1D conductor below cell size); 0.5 mm cells
  smooth sub-cell features. Thermal vias in pad cells are lumped per cell.
* Package theta values are single-point lumped; heat spreading inside the package is not modelled.
* Low-K board predictions unverified against datasheet numbers (none published for these parts).
