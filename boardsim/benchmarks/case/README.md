# Case (enclosure) benchmarks

Data: `cases.json`. Run by `tests/test_case.py` (`pytest tests/test_case.py`).

| # | Benchmark | Tier | Source | Tolerance | Result |
|---|---|---|---|---|---|
| 1 | Air k, nu, Pr at 300/350/400 K | 1 | Incropera 7th ed. Table A.4 | 2 % | k, Pr within 0.7 %; nu -1.3..-1.9 % (table densities are 1-2 % below the ideal-gas value we use) |
| 2 | Churchill-Chu vertical plate: Ra, Nu, h, q | 1 | Incropera 7th ed. Example 9.2 (fire screen: Ra 1.813e9, Nu 147, h 7.0, q 1060 W) | 1 % | <0.3 % |
| 3 | Plate in 3 orientations (vertical / hot-up / hot-down) | 1 | Cengel & Ghajar Example 9-3 (0.6 m plate, 90/30 degC: h 5.30 / 6.42 / 2.97 W/m2K) | 2 % (3 % with our own air props) | <1 % |
| 4 | Forced flat-plate, Hollands cavity, Catton cavity, stack-flow formulas | 1 | hand calculation of the published formulas (Incropera ch. 7, 9; ASHRAE Fundamentals ch. 16) | 1e-12 | exact |
| 5 | Sealed cube with constant h, no radiation: series network | 1 | exact hand calc Q*R | 1e-6 | exact |
| 6 | Thin-wall conduction dT = q t/(k A) per face | 1 | exact | 1e-6 | exact |
| 7 | Hoffman sealed-enclosure curve, 48x36x16 in painted steel | 3 | Hoffman/nVent curve worked example (Elliott Electric & Border States guides: 300 W, 42 ft2, 7.1 W/ft2 -> 16.7 degC); AutomationDirect fit dT[degF] = 4.08 W/ft2 + 1.1 | 20 % (10 % at the 300 W worked point) | vertical backplate heat source: 100 W +5 %, 300 W -1.4 % (vs curve point 16.7: -3 %), 600 W -10.5 %. Horizontal board instead: +30 / +16 / +2 % (not asserted; shows orientation sensitivity) |
| 8 | Heat flux through a sealed box wall for 20 K (wall-to-ambient) | 3 | Electronic Systems Design (TU Dresden IFTE) ch. 5.6: bare metal 100 W/m2, painted 200 W/m2, 3 mm plastic 180 W/m2 at 20 K | 30 % | bare Al -8..+19 %, painted steel 0..+13 %, 3 mm PETG -5..+5 % over boxes 160x100x60 .. 600x400x200 mm |
| 9 | Rule of thumb dT = Q/(h A), h ~ 5-6 W/m2K for sealed plastic boxes | 3 (loose) | eng-tips forum ("VFD enclosure passive cooling"); consistent with item 7 (~4.6 W/m2K) | h within 3.5-7.5 | our h_eff 3.6-6.2 W/m2K for 1-10 W in 100x70x30 .. 220x150x80 mm ABS boxes: rises with power (h ~ dT^1/4 + radiation) |
| 10 | Sanity: anodised Al < plastic; vents and airflow monotonically cool; more W hotter; bigger box cooler | - | physics | ordering | pass. Bare (eps 0.09) aluminium: walls cooler than plastic but internal air *hotter* than anodised Al (and than PETG in small boxes) - a real effect of low emissivity |

## Source notes and honesty

* The vendor pages (Polycase, Elliott Electric, Border States, AutomationDirect, IFTE ESD
  book) could **not** be fetched from the build sandbox (network allow-list); their numbers
  were taken from web-search extracts of those pages. The 48x36x16 in / 300 W / 16.7 degC
  point is reproduced identically by two independent vendor guides and agrees with the
  AutomationDirect linear fit (16.8 degC), which gives confidence it is a genuine curve
  reading. The ESD-book numbers are a single source; the "20 K" was not stated as
  wall-to-ambient or air-to-ambient in the extract. We interpret it as (inner) wall surface
  to ambient because (a) bare vs painted = 1:2 matches radiation (eps 0.1 vs 0.9) only for a
  surface-to-ambient difference, and (b) under the internal-air interpretation all three
  values would be ~2x our model and ~2x the Hoffman curve. Under the air interpretation our
  model gives 53-58 (bare Al), 100-107 (painted), 91-95 (plastic) W/m2.
* Cengel Example 9-3 book answers are quoted from the book as recalled; the test also
  recomputes them from the correlations with the book's property values, which is the
  binding tier-1 check.
* Hoffman's curve is for large floor/wall cabinets (dimension ~1 m). Small (<0.3 m) plastic
  boxes have no published curve we could access; item 8/9 cover that size range only loosely.
* No measured lab data for a sealed 3D-printed box was found (element14 Hammond 1554 + CM4
  project exists but its numbers were not accessible). This is the main gap: a measured
  benchmark (thermocouple in a printed PETG box at 2-5 W) would be the next addition.
