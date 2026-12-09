# Copper module notes

Files: `src/boardsim/sims/copper.py` (run, IPC formulas, findings), `copper_mesh.py` (rasteriser +
solver), `tests/test_copper.py`, `benchmarks/copper/`.

## Method
- Each solved net (those with supply/return/load terminals from the LoadCase) is rasterised on a
  grid per copper layer (supersampled coverage, default 4x4): tracks as capsules, zone polygons
  (even-odd with holes), pads (rect/circle/oval). Cell sheet conductance = sigma(T) * t * coverage;
  neighbouring cells joined by the arithmetic mean of the two sheet conductances (see decisions).
- Vias and plated through-holes: lumped barrel resistances R = rho L/(pi (d+t) t) between layer
  mid-planes (L from stackup), via lands are equipotential ports.
- Endpoints "REF.PIN" become equipotential pad regions (all layers for through-hole pins);
  supplies fix voltage, loads inject/extract current_a (power/resistance loads converted using
  known rail voltages). Sparse SPD system: SuperLU up to 250k nodes, AMG(aggregation)-CG above.
- Temperature: rho(T) = rho20 (1 + 0.00393 (T-20)); T from options `copper_temp_c`,
  `temperature_map`, `load.temperatures_c` (per ref, around its pads) else ambient.
- Outputs (`data`): `nets` (IR drop, loss, current density stats), `vias` (current, resistance,
  rating), `tracks` (current, IPC-2152/2221 rating, rise), `loss_map`
  `{cell_mm, origin, layers: {name: 2D W}}` (sums to total loss), `grid`.
- Findings: current > IPC-2152 rating at `temp_rise_c` (10 degC) warning, at 40 degC error; vias
  the same with the barrel as a conductor; IR drop > 3 % of supply warning; drill < 0.05 mm (or
  missing) -> 0.3 mm assumed + info finding; unknown/unbalanced loads warn.

## Accuracy (details in benchmarks/copper/README.md)
Straight/parallel/via/array cases exact to <=1 %; L-corner 0.575 sq at 0.1 mm (0.559 true);
disc spreading -0.6 % at 0.1 mm; tilted 30 deg trace +2.4 % at 0.1 mm (first-order staircase
error, 1.2 % at 0.05 mm). IPC-2221 reproduces published 11.8/30.7 mil; IPC-2152 fit 513.1 mil^2.

## Performance
100 x 100 mm 4-layer synthetic board, 0.2 mm: 3.5-4 s on one core (OMP_NUM_THREADS=1,
taskset -c 0), ~0.9 M nodes over 2 nets. Stress variant (GND on 4 layers) ~7 s. The real
pic_programmer board at 0.25 mm: ~1.5 s.

## Decisions
- Arithmetic (not harmonic) face-conductance averaging: halves the staircase error on diagonal
  edges (5 % -> 2.4 % at 0.1 mm) with identical results on axis-aligned geometry.
- Direct solver is faster than AMG-CG for real boards (AMG needed >100 iterations on
  fragmented pours), so threshold 250k nodes.
- IPC-2152 uses the generic chart fit for internal and external (no modifiers); `internal` is
  accepted but has no effect. IPC-2221 internal/external k supported.
- No model.py change needed.

## Limitations
- DC only, uniform copper thickness, no thermal feedback loop (temperatures are inputs).
- Zone fills must be present in the Board (filled polygons); unfilled zones are not computed.
- Via ratings use the barrel as a conductor in the IPC-2152 fit; rough (+-30 %).
- Tilted edges have a first-order grid error (~2 % at w = 8 cells); keep cell <= w/8 for
  accuracy on narrow traces.
- Via lands only connect where copper exists; blind/buried spans use layer mid-plane distance.
