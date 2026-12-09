# Power budget - notes

Files: `src/boardsim/sims/power.py`, `tests/test_power.py`, `benchmarks/power/`
(`example_board.json`, `example_load.json`, README).

## What it answers
How much power the board draws and where it is lost, at idle and at full load, without SPICE
(milliseconds).  `run(board, load, options)` -> `SimResult(sim="power")` with
`data["dissipation_w"]` (per part; what Heat consumes), `["totals"]`, `["supply_power_w"]`,
`["rail_current_a"]`, `["load_power_w"]`, `["how"]` (the formula and numbers used for every part),
and findings for parts over their limits.

## Method
1. Rails = nets with known voltage (supplies, regulator `vout_v`, ground, `load.net_voltages_v`).
2. Consumers draw current from a rail: LoadCase loads, ICs/MCUs, regulators (their input current),
   LED/diode + resistor branches (Shockley, same model as Circuit).
3. Consumers not directly on a rail are routed to the nearest rail through series parts (resistors,
   fuses, inductors, ON MOSFETs, diodes) by BFS; every part on the route carries the current.
4. Losses: resistor/fuse/inductor I^2 R; MOSFET I^2 Rds(on)(Tj) duty + 1/2 V I (tr+tf) f_sw
   (optional switching term); linear reg (Vin-Vout) Iout + Vin Iq; buck Pout (1/eta - 1) + Vin Iq;
   IC/MCU V I from `current_a` (full) or `quiescent_a` (idle) or fixed `power_w`; LED/diode Vf I.
   Rds(on)(Tj) = rds_on (1 + rds_on_tc (Tj - 25)), default tc +0.5 %/degC, Tj from
   `load.temperatures_c` else ambient - same rule as Circuit.
5. Rails are rolled up from the loads to the supply: regulator input power = Pout/eta + Vin Iq
   (buck) or (Iout + Iq) Vin (linear).
6. `options["mode"]`: `full` (default) or `idle` (loads off, ICs at quiescent, MOSFETs at
   `idle_state`).  Per-MOSFET `duty`, `switching`, `mosfet_states` options.

## Verification
* Hand calculation of the whole example board written independently in `tests/test_power.py`
  (`hand_budget`) - every part within 0.5 %.
* Formula-level tests for each part type (1e-6).
* **Equals Circuit** on the same board and load case: per part within 0.2 %, idle input within
  2 mW (`benchmarks/power/README.md`).

## Decisions
* Power stays SPICE-free and is cross-checked by Circuit instead of sharing code for the numbers;
  only the device-model helpers (`spice/models.py`, `spice/parts.py`) and limit findings are shared,
  so the two cannot drift apart on conventions (Rds(T), regulator topology, LED model).
* Limit findings: over `power_rating_w` -> error; > 80 % -> warning; over `current_rating_a` ->
  error; `Ta + P*thetaJA > tj_max_c` -> warning (rough, Heat does it properly).

## Limitations
* Voltage drops along a rail are neglected except along a consumer's own series route (so e.g. the
  fuse drop is not fed back into the motor-load power; `totals.balance_error_w` shows the residual,
  about 10 mW on the example, 0.04 %).
* Constant-power and resistive loads iterate only along their own route; meshes of parallel paths
  are not solved (use Circuit).
* Switching loss only when `f_sw`/`t_rise`/`t_fall` are provided; no gate-drive, diode reverse
  recovery or inductor core loss.
* Regulator efficiency is one number; real buck efficiency varies with load (a curve would need
  datasheet data).
* Parts whose current cannot be determined are listed in `data["undetermined"]`.
* Uncertainty: +/-10-20 % per part from datasheet-typical parameters; totals +/-5 % when every
  consumer has a current.
